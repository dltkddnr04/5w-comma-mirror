// Persistent, fail-closed MSM VIDC H.264 encoder process.
//
// This is a new implementation against the Linux V4L2 UAPI. It deliberately
// does not copy ZoomPilot's V4LEncoder. The only accepted output is an Annex-B
// H.264 access unit whose SPS proves the minimum supported Constrained
// Baseline level for its exact output mode (3.1, or the pinned 1344x760@20
// road mode at 3.2).
#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <linux/v4l2-controls.h>
#include <linux/videodev2.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/poll.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <unistd.h>
#include <signal.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <limits>
#include <memory>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>
#include <time.h>

#ifndef V4L2_QCOM_BUF_FLAG_CODECCONFIG
#define V4L2_QCOM_BUF_FLAG_CODECCONFIG 0x00020000
#endif
// Qualcomm MSM VIDC private controls are part of the target kernel UAPI. The
// IDs below mirror those names from the pinned V4LEncoder's included UAPI;
// every use is still gated by S_CTRL/G_CTRL on the exact msm_vidc node.
#ifndef V4L2_CID_MPEG_MSM_VIDC_BASE
#define V4L2_CID_MPEG_MSM_VIDC_BASE (V4L2_CTRL_CLASS_MPEG | 0x2000)
#endif
#ifndef V4L2_CID_MPEG_VIDC_VIDEO_NUM_B_FRAMES
#define V4L2_CID_MPEG_VIDC_VIDEO_NUM_B_FRAMES (V4L2_CID_MPEG_MSM_VIDC_BASE + 11)
#endif
#ifndef V4L2_CID_MPEG_VIDC_VIDEO_REQUEST_IFRAME
#define V4L2_CID_MPEG_VIDC_VIDEO_REQUEST_IFRAME (V4L2_CID_MPEG_MSM_VIDC_BASE + 12)
#endif

#ifndef V4L2_CID_MPEG_VIDEO_H264_PROFILE
#error "Linux V4L2 headers must expose H.264 profile controls"
#endif
#ifndef V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE
#error "Linux V4L2 headers must expose H.264 entropy controls"
#endif

namespace {
constexpr uint32_t kMaxDimension = 3840;
constexpr uint32_t kMaxRaw = 8u * 1024u * 1024u;
constexpr uint64_t kMaxSessionMemory = 64u * 1024u * 1024u;
constexpr uint32_t kMaxAu = 1u * 1024u * 1024u;
constexpr uint32_t kMaxConfig = 64u * 1024u;
constexpr uint16_t kMaxEpoch = 128;
// Bound the simultaneous owned input frame, parsed/event AU copies, serialized
// CMRO record, codec configuration and fixed metadata in addition to DMA pools.
constexpr uint64_t kMaxSessionScratch = uint64_t(kMaxRaw) + 3u * kMaxAu +
                                        4u * kMaxConfig + 2u * kMaxEpoch + 512u;
// AGNOS 20.6 MSM VENC initializes host minima to 4 raw-input buffers and 5
// encoded-output buffers. VIDEO_MAX_FRAME is 64 in the pinned UAPI.
constexpr uint32_t kMinInputBuffers = 4;
constexpr uint32_t kMinCaptureBuffers = 5;
constexpr uint32_t kMaxBuffersPerPort = 64;
volatile sig_atomic_t force_idr = 0;
volatile sig_atomic_t stop_requested = 0;

void native_signal_handler(int signal_number) {
  if (signal_number == SIGUSR1) force_idr = 1;
  else stop_requested = 1;
}

// Injectable at compile time for native/tests/fake_driver_test.cc. Production
// builds always use the real Linux ioctl syscall.
using IoctlHook = int (*)(int, unsigned long, void *);
int real_ioctl(int fd, unsigned long request, void *arg) { return ioctl(fd, request, arg); }
IoctlHook ioctl_hook = real_ioctl;
using PollHook = int (*)(pollfd *, nfds_t, int);
int real_poll(pollfd *fds, nfds_t count, int timeout) { return poll(fds,count,timeout); }
PollHook poll_hook = real_poll;

enum class Format : uint8_t { kRgba = 1, kNv12 = 2 };
enum class Profile : uint8_t { kPrimary = 0, kSecondary = 1 };
enum class OutKind : uint8_t { kConfig = 0, kIdr = 1, kP = 2 };

// AGNOS 20.6's pinned MSM VIDC importer requires a DMA-BUF file descriptor in
// plane.reserved[0]. POSIX shm_open() produces an ordinary tmpfs fd and cannot
// pass that import. Use the target's pinned Android ION UAPI to allocate from
// its non-secure system heap and export a DMA-BUF fd with ION_IOC_SHARE.
// ABI definitions below match drivers/staging/android/uapi/ion.h and
// drivers/staging/android/uapi/msm_ion.h at kernel e88ac80c; keeping these
// minimal definitions here avoids depending on an unpinned libion package.
struct IonAllocationData {
  size_t len;
  size_t align;
  uint32_t heap_id_mask;
  uint32_t flags;
  int32_t handle;
};
struct IonFdData { int32_t handle; int32_t fd; };
struct IonHandleData { int32_t handle; };
static_assert(sizeof(void *) == 8 && sizeof(IonAllocationData) == 32 &&
              sizeof(IonFdData) == 8 && sizeof(IonHandleData) == 4,
              "ION ioctl layout must match the pinned 64-bit AGNOS ABI");
constexpr unsigned long kIonIocAlloc = _IOWR('I', 0, IonAllocationData);
constexpr unsigned long kIonIocFree = _IOWR('I', 1, IonHandleData);
constexpr unsigned long kIonIocShare = _IOWR('I', 4, IonFdData);
// MSM's allocation mask is indexed by heap ID, not generic ION heap type.
constexpr uint32_t kIonSystemHeapId = 25;
constexpr uint32_t kIonSystemHeapMask = uint32_t(1) << kIonSystemHeapId;
// The pinned VIDC QBUF/DQBUF path performs the matching ION cache operations.
constexpr uint32_t kIonFlagCached = 1;

struct Args {
  std::string device = "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1";
  std::string feed;
  Format format = Format::kNv12;
  Profile profile = Profile::kPrimary;
  uint32_t width = 0, height = 0, stride = 0, uv_offset = 0;
  uint32_t out_width = 0, out_height = 0, fps = 0, bitrate = 0;
  uint8_t h264_level_idc = 0;
  uint32_t v4l2_h264_level = 0;
};

struct InputFrame {
  uint64_t sequence = 0, captured_ns = 0;
  std::string epoch;
  std::vector<uint8_t> pixels;
};

struct BitrateControl { uint64_t request_id = 0; uint32_t bitrate = 0; };
struct InputCommand {
  enum class Kind { kFrame, kSetBitrate } kind = Kind::kFrame;
  InputFrame frame;
  BitrateControl control;
};

uint16_t be16(const uint8_t *p) { return (uint16_t(p[0]) << 8) | p[1]; }
uint32_t be32(const uint8_t *p) { return (uint32_t(p[0]) << 24) | (uint32_t(p[1]) << 16) | (uint32_t(p[2]) << 8) | p[3]; }
uint64_t be64(const uint8_t *p) { return (uint64_t(be32(p)) << 32) | be32(p + 4); }
void put16(std::vector<uint8_t> &v, uint16_t n) { v.push_back(n >> 8); v.push_back(n); }
void put32(std::vector<uint8_t> &v, uint32_t n) { v.push_back(n >> 24); v.push_back(n >> 16); v.push_back(n >> 8); v.push_back(n); }
void put64(std::vector<uint8_t> &v, uint64_t n) { put32(v, uint32_t(n >> 32)); put32(v, uint32_t(n)); }

bool read_exact(uint8_t *dst, size_t size, bool allow_eof = false) {
  size_t done = 0;
  while (done < size) {
    ssize_t n = read(STDIN_FILENO, dst + done, size - done);
    if (n == 0) {
      if (allow_eof && done == 0) return false;
      throw std::runtime_error("truncated input record");
    }
    if (n < 0 && errno == EINTR) {
      if (stop_requested && done == 0 && allow_eof) return false;
      if (stop_requested) throw std::runtime_error("shutdown during partial input record");
      continue;
    }
    if (n <= 0) throw std::runtime_error("truncated input record");
    done += size_t(n);
  }
  return true;
}

void write_all(int fd, const uint8_t *data, size_t size) {
  size_t done = 0;
  while (done < size) {
    ssize_t n = write(fd, data + done, size - done);
    if (n < 0 && errno == EINTR) {
      if (stop_requested) throw std::runtime_error("shutdown while output was backpressured");
      continue;
    }
    if (n <= 0) throw std::runtime_error("output pipe closed");
    done += size_t(n);
  }
}

bool ioctl_retry(int fd, unsigned long request, void *arg) {
  int rc;
  do { rc = ioctl_hook(fd, request, arg); } while (rc < 0 && errno == EINTR);
  return rc == 0;
}

struct Buffer {
  // fd is the exported DMA-BUF, not the ION client fd or opaque ION handle.
  int fd = -1;
  int ion_client_fd = -1;  // borrowed from Device::ion; Device outlives buffers
  int32_t ion_handle = -1; // owned by this Buffer through ION_IOC_FREE
  uint8_t *map = nullptr;
  size_t size = 0;
  Buffer() = default;
  Buffer(const Buffer &) = delete;
  Buffer &operator=(const Buffer &) = delete;
  Buffer(Buffer &&other) noexcept { *this = std::move(other); }
  Buffer &operator=(Buffer &&other) noexcept {
    if (this != &other) {
      reset();
      fd = other.fd; ion_client_fd = other.ion_client_fd;
      ion_handle = other.ion_handle; map = other.map; size = other.size;
      other.fd = -1; other.ion_client_fd = -1; other.ion_handle = -1;
      other.map = nullptr; other.size = 0;
    }
    return *this;
  }
  ~Buffer() { reset(); }
  void reset() {
    if (map && size) munmap(map, size);
    if (fd >= 0) close(fd);
    fd = -1; map = nullptr; size = 0;
    if (ion_client_fd >= 0 && ion_handle >= 0) {
      IonHandleData data{ion_handle};
      // The exported dma-buf reference was closed above; release the
      // originating client handle after V4L2 streams have been stopped.
      (void)ioctl_retry(ion_client_fd, kIonIocFree, &data);
    }
    ion_client_fd = -1; ion_handle = -1;
  }
};

[[noreturn]] void fail(const std::string &message);

struct IonAllocator {
  int fd = -1;
  IonAllocator() = default;
  IonAllocator(const IonAllocator &) = delete;
  IonAllocator &operator=(const IonAllocator &) = delete;
  ~IonAllocator() { if (fd >= 0) close(fd); }

  void open_if_needed() {
    if (fd >= 0) return;
    fd = open("/dev/ion", O_RDWR | O_CLOEXEC);
    if (fd < 0) fail("cannot open the pinned MSM ION allocator");
  }

  Buffer allocate(size_t size) {
    if (!size || size > kMaxSessionMemory) fail("invalid ION buffer size");
    open_if_needed();
    Buffer b;
    b.ion_client_fd = fd;
    IonAllocationData allocation{};
    allocation.len = size;
    allocation.align = 4096;
    allocation.heap_id_mask = kIonSystemHeapMask;
    allocation.flags = kIonFlagCached;
    allocation.handle = -1;
    if (!ioctl_retry(fd, kIonIocAlloc, &allocation) || allocation.handle < 0)
      fail("ION system-heap allocation failed");
    b.ion_handle = allocation.handle;

    IonFdData share{allocation.handle, -1};
    if (!ioctl_retry(fd, kIonIocShare, &share) || share.fd < 0)
      fail("ION DMA-BUF export failed");
    b.fd = share.fd;

    void *p = mmap(nullptr, size, PROT_READ | PROT_WRITE, MAP_SHARED, b.fd, 0);
    if (p == MAP_FAILED) fail("cannot map the exported ION DMA-BUF");
    b.map = static_cast<uint8_t *>(p);
    b.size = size;
    return b;
  }
};

[[noreturn]] void fail(const std::string &message) { throw std::runtime_error(message); }

uint32_t parse_u32(const std::string &s) {
  size_t used=0;
  unsigned long long value=std::stoull(s,&used,10);
  if (used!=s.size() || value>std::numeric_limits<uint32_t>::max()) fail("invalid integer option");
  return uint32_t(value);
}

struct H264Level {
  uint8_t idc;
  uint32_t v4l2;
};

H264Level h264_level_for_output(uint32_t width, uint32_t height, uint32_t fps) {
  if (!width || !height || !fps || width > kMaxDimension || height > kMaxDimension || fps > 20 ||
      (width & 1) || (height & 1)) fail("invalid H.264 output mode");
  const uint64_t mb_per_frame = uint64_t((width + 15) / 16) * ((height + 15) / 16);
  const uint64_t mb_per_second = mb_per_frame * fps;
  if (mb_per_frame <= 3600 && mb_per_second <= 108000)
    return {0x1f, V4L2_MPEG_VIDEO_H264_LEVEL_3_1};
  if (width == 1344 && height == 760 && fps == 20 &&
      mb_per_frame <= 5120 && mb_per_second <= 216000)
    return {0x20, V4L2_MPEG_VIDEO_H264_LEVEL_3_2};
  fail("H.264 output mode exceeds the verified Level 3.1/3.2 product modes");
}

Args parse_args(int argc, char **argv) {
  Args a;
  auto value = [&](int &i) -> std::string { if (++i >= argc) fail("missing option value"); return argv[i]; };
  for (int i = 1; i < argc; ++i) {
    std::string key = argv[i];
    if (key == "--device") a.device = value(i);
    else if (key == "--feed") a.feed = value(i);
    else if (key == "--format") {
      auto v = value(i); if (v == "rgba") a.format = Format::kRgba; else if (v == "nv12") a.format = Format::kNv12; else fail("unsupported input format");
    } else if (key == "--profile") {
      auto v = value(i); if (v == "primary") a.profile = Profile::kPrimary; else if (v == "secondary") a.profile = Profile::kSecondary; else fail("invalid profile");
    } else if (key == "--width") a.width = parse_u32(value(i));
    else if (key == "--height") a.height = parse_u32(value(i));
    else if (key == "--stride") a.stride = parse_u32(value(i));
    else if (key == "--uv-offset") a.uv_offset = parse_u32(value(i));
    else if (key == "--output-width") a.out_width = parse_u32(value(i));
    else if (key == "--output-height") a.out_height = parse_u32(value(i));
    else if (key == "--fps") a.fps = parse_u32(value(i));
    else if (key == "--bitrate") a.bitrate = parse_u32(value(i));
    else fail("unknown option");
  }
  if (a.feed != "ui" && a.feed != "wide" && a.feed != "narrow") fail("feed is not publicly supported");
  if (a.device != "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1") fail("only the enrolled MSM VIDC node is allowed");
  if ((a.feed == "ui") != (a.format == Format::kRgba)) fail("UI requires RGBA; road feeds require NV12");
  if (!a.width || !a.height || !a.out_width || !a.out_height || a.width > kMaxDimension || a.height > kMaxDimension || a.out_width > kMaxDimension || a.out_height > kMaxDimension) fail("invalid dimensions");
  if ((a.width | a.height | a.out_width | a.out_height) & 1) fail("NV12 dimensions must be even");
  if (!a.fps || a.fps > 20 || (a.profile == Profile::kPrimary && a.fps != 20) || (a.profile == Profile::kSecondary && a.fps != 5)) fail("profile FPS mismatch");
  if (a.bitrate < 96000 || a.bitrate > 20000000) fail("bitrate must be explicitly between 96 kbps and 20 Mbps");
  const H264Level level = h264_level_for_output(a.out_width, a.out_height, a.fps);
  a.h264_level_idc = level.idc;
  a.v4l2_h264_level = level.v4l2;
  const uint32_t minimum = a.format == Format::kRgba ? a.width * 4 : a.width;
  if (a.stride < minimum || (a.format == Format::kNv12 && (a.stride & 1))) fail("invalid input stride");
  if (a.stride > kMaxRaw) fail("input stride exceeds bound");
  if (a.format == Format::kRgba && a.uv_offset != 0) fail("RGBA must not have UV offset");
  if (a.format == Format::kNv12 && (uint64_t(a.uv_offset) < uint64_t(a.stride) * a.height || a.uv_offset > kMaxRaw)) fail("invalid NV12 UV offset");
  return a;
}

InputFrame parse_frame_header(const Args &a, std::array<uint8_t,46> &h) {
  if (memcmp(h.data(), "CMRI", 4) || h[4] != 1 || h[5] != uint8_t(a.format) || h[6] != uint8_t(a.profile) || h[7] != 0) fail("invalid CMRI header");
  uint32_t width = be32(&h[8]), height = be32(&h[12]), stride = be32(&h[16]), uv = be32(&h[20]);
  uint64_t seq = be64(&h[24]), capture = be64(&h[32]);
  uint16_t epoch_len = be16(&h[40]);
  uint32_t payload_len = be32(&h[42]);
  if (width != a.width || height != a.height || stride != a.stride || uv != a.uv_offset || !capture ||
      capture>uint64_t(std::numeric_limits<int64_t>::max()) || !epoch_len || epoch_len > kMaxEpoch || payload_len > kMaxRaw) fail("input metadata does not match negotiated session");
  size_t minimum = a.format == Format::kRgba ? size_t(stride) * height : std::max<size_t>(uv + size_t(stride) * (height / 2), size_t(stride) * height * 3 / 2);
  if (payload_len != minimum) fail("raw frame length mismatch");
  InputFrame f; f.sequence = seq; f.captured_ns = capture;
  f.epoch.resize(epoch_len); read_exact(reinterpret_cast<uint8_t *>(f.epoch.data()), epoch_len);
  f.pixels.resize(payload_len); read_exact(f.pixels.data(), payload_len);
  if (f.epoch.find('\0') != std::string::npos || !std::all_of(f.epoch.begin(),f.epoch.end(),[](unsigned char c){return c>=0x21&&c<=0x7e;})) fail("invalid epoch");
  return f;
}

InputCommand read_command(const Args &a, bool &eof) {
  uint8_t magic[4]{};
  if (!read_exact(magic,sizeof(magic),true)) { eof=true; return {}; }
  eof=false;
  if (memcmp(magic,"CMRI",4)==0) {
    std::array<uint8_t,46> header{}; memcpy(header.data(),magic,4);
    read_exact(header.data()+4,header.size()-4);
    InputCommand command; command.kind=InputCommand::Kind::kFrame;
    command.frame=parse_frame_header(a,header); return command;
  }
  if (memcmp(magic,"CMRC",4)==0) {
    std::array<uint8_t,20> record{}; memcpy(record.data(),magic,4);
    read_exact(record.data()+4,record.size()-4);
    if(record[4]!=1 || record[5]!=1 || record[6]!=0 || record[7]!=0)
      fail("invalid native control record");
    BitrateControl control{be64(&record[8]),be32(&record[16])};
    if(!control.request_id || control.bitrate<96000 || control.bitrate>20000000)
      fail("native bitrate control is outside its bound");
    InputCommand command; command.kind=InputCommand::Kind::kSetBitrate;
    command.control=control; return command;
  }
  fail("unknown native input record magic");
}

struct Device {
  int fd = -1;
  // Declared before the pools so exported fds/ION handles are released before
  // the client fd closes during Device destruction.
  IonAllocator ion;
  uint32_t in_stride = 0, in_scanlines = 0, in_uv = 0;
  size_t in_bytes = 0, out_bytes = 0, cap_bytes = 0;
  std::vector<Buffer> inputs, outputs;
  bool input_reqbufs_owned = false, capture_reqbufs_owned = false;
  bool streaming = false;
  uint32_t bitrate = 0;
  std::chrono::milliseconds capture_timeout{3000};
  ~Device() {
    if (streaming || input_reqbufs_owned || capture_reqbufs_owned) stop();
    if (fd >= 0) close(fd);
  }
  void check_driver() {
    v4l2_capability cap{};
    if (!ioctl_retry(fd, VIDIOC_QUERYCAP, &cap)) fail("VIDIOC_QUERYCAP failed");
    std::string driver(reinterpret_cast<char *>(cap.driver),strnlen(reinterpret_cast<char *>(cap.driver),sizeof(cap.driver)));
    std::string card(reinterpret_cast<char *>(cap.card),strnlen(reinterpret_cast<char *>(cap.card),sizeof(cap.card)));
    if (driver != "msm_vidc_driver" || card != "msm_vidc_venc") fail("unexpected MSM VIDC node identity");
    uint32_t c = cap.capabilities & V4L2_CAP_DEVICE_CAPS ? cap.device_caps : cap.capabilities;
    const uint32_t queues = V4L2_CAP_VIDEO_OUTPUT_MPLANE | V4L2_CAP_VIDEO_CAPTURE_MPLANE;
    const bool mplane_encoder = (c & V4L2_CAP_VIDEO_M2M_MPLANE) != 0 || (c & queues) == queues;
    if (!(c & V4L2_CAP_STREAMING) || !mplane_encoder)
      fail("MSM VIDC streaming multi-planar encoder capability unavailable");
  }
  void format(uint32_t type, uint32_t pix, uint32_t w, uint32_t h, uint32_t planes,
              std::vector<v4l2_plane_pix_format> &pf, uint32_t colorspace=V4L2_COLORSPACE_DEFAULT) {
    v4l2_format f{}; f.type = type;
    auto &m = f.fmt.pix_mp; m.width = w; m.height = h; m.pixelformat = pix;
    m.field = V4L2_FIELD_ANY; m.num_planes = planes; m.colorspace=colorspace;
    if (pix==V4L2_PIX_FMT_NV12) {
      m.ycbcr_enc=V4L2_YCBCR_ENC_601;
      m.quantization=V4L2_QUANTIZATION_LIM_RANGE;
      m.xfer_func=V4L2_XFER_FUNC_709;
    }
    for (uint32_t i = 0; i < planes; ++i) m.plane_fmt[i] = pf[i];
    if (!ioctl_retry(fd, VIDIOC_S_FMT, &f)) fail("VIDIOC_S_FMT failed");
    if (m.width != w || m.height != h || m.pixelformat != pix || m.num_planes != planes) fail("driver changed requested V4L2 format/dimensions");
    for (uint32_t i = 0; i < planes; ++i) pf[i] = m.plane_fmt[i];
  }
  void get_format(uint32_t type, uint32_t pix, uint32_t w, uint32_t h, uint32_t planes,
                  std::vector<v4l2_plane_pix_format> &pf) {
    v4l2_format f{}; f.type = type;
    if (!ioctl_retry(fd, VIDIOC_G_FMT, &f)) fail("VIDIOC_G_FMT failed after format negotiation");
    auto &m = f.fmt.pix_mp;
    if (m.width != w || m.height != h || m.pixelformat != pix || m.num_planes != planes)
      fail("driver changed readback V4L2 format/dimensions");
    for (uint32_t i = 0; i < planes; ++i) pf[i] = m.plane_fmt[i];
  }
  void configure(const Args &a) {
    // Match the pinned MSM VIDC call order: coded CAPTURE format, frame rate,
    // then single-plane contiguous NV12 OUTPUT format.
    std::vector<v4l2_plane_pix_format> out_pf(1), in_pf(1);
    out_pf[0].sizeimage = kMaxAu;
    format(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, V4L2_PIX_FMT_H264, a.out_width, a.out_height, 1, out_pf);
    v4l2_streamparm sp{}; sp.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
    sp.parm.output.timeperframe.numerator = 1; sp.parm.output.timeperframe.denominator = a.fps;
    if (!ioctl_retry(fd, VIDIOC_S_PARM, &sp) || !sp.parm.output.timeperframe.numerator ||
        uint64_t(sp.parm.output.timeperframe.denominator) != uint64_t(a.fps) * sp.parm.output.timeperframe.numerator) {
      fail("encoder cannot honor the requested frame rate");
    }
    in_pf[0].bytesperline = a.width; in_pf[0].sizeimage = a.width * a.height * 3 / 2;
    format(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, V4L2_PIX_FMT_NV12, a.width, a.height, 1, in_pf,
           V4L2_COLORSPACE_470_SYSTEM_BG);
    // MSM VIDC's S_FMT returns the full padded allocation size, but does not
    // populate bytesperline/Y scanlines. Its G_FMT readback does both. For
    // NV12, UV begins after the driver-reported Y scanlines, not visible height.
    get_format(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, V4L2_PIX_FMT_NV12,
               a.width, a.height, 1, in_pf);
    in_stride = in_pf[0].bytesperline;
    in_scanlines = in_pf[0].reserved[0];
    const uint64_t y_bytes = uint64_t(in_stride) * in_scanlines;
    const uint64_t min_uv_bytes = uint64_t(in_stride) * (a.height / 2);
    if (in_stride < a.width || (in_stride & 1) || in_stride > a.width + 4096 ||
        in_scanlines < a.height || in_scanlines > a.height + 4096 ||
        y_bytes > kMaxRaw || y_bytes > UINT32_MAX || y_bytes + min_uv_bytes > in_pf[0].sizeimage)
      fail("driver negotiated unsupported NV12 stride/scanlines/sizeimage layout");
    in_uv = uint32_t(y_bytes);
    in_bytes = in_pf[0].sizeimage;
    cap_bytes = out_pf[0].sizeimage;
    if (!in_bytes || in_bytes > kMaxRaw || !cap_bytes || cap_bytes > kMaxAu) fail("driver requested unsupported raw/encoded buffer size");
    v4l2_control controls[5]{};
    controls[0].id = V4L2_CID_MPEG_VIDEO_H264_PROFILE; controls[0].value = V4L2_MPEG_VIDEO_H264_PROFILE_CONSTRAINED_BASELINE;
    controls[1].id = V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE; controls[1].value = V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CAVLC;
    controls[2].id = V4L2_CID_MPEG_VIDEO_H264_LEVEL;
    controls[2].value = h264_level_for_output(a.out_width,a.out_height,a.fps).v4l2;
    controls[3].id = V4L2_CID_MPEG_VIDC_VIDEO_NUM_B_FRAMES; controls[3].value = 0;
    controls[4].id = V4L2_CID_MPEG_VIDEO_BITRATE; controls[4].value = a.bitrate;
    for (auto &control : controls) if (!ioctl_retry(fd, VIDIOC_S_CTRL, &control)) fail("required baseline/CAVLC/level control unsupported");
    v4l2_control header{}; header.id = V4L2_CID_MPEG_VIDEO_HEADER_MODE; header.value = V4L2_MPEG_VIDEO_HEADER_MODE_SEPARATE;
    if (!ioctl_retry(fd, VIDIOC_S_CTRL, &header)) fail("separate codec configuration output unsupported");
    // On the enrolled MSM VIDC encoder, successful G_CTRL can return a
    // negative sentinel for the AVC profile and level. The first output SPS
    // must still prove the exact Constrained Baseline profile and level;
    // never extend this exception to failed ioctls or other controls.
    for (auto expected : controls) {
      v4l2_control actual{}; actual.id = expected.id;
      if (!ioctl_retry(fd, VIDIOC_G_CTRL, &actual)) fail("driver could not read back H.264 controls");
      const bool profile_or_level = expected.id == V4L2_CID_MPEG_VIDEO_H264_PROFILE ||
                                    expected.id == V4L2_CID_MPEG_VIDEO_H264_LEVEL;
      if (actual.value != expected.value && !(profile_or_level && actual.value == -EINVAL)) {
        fail("driver did not retain H.264 controls");
      }
    }
    bitrate=a.bitrate;
    v4l2_control actual_header{}; actual_header.id=header.id;
    if (!ioctl_retry(fd,VIDIOC_G_CTRL,&actual_header) || actual_header.value!=header.value) fail("driver did not retain separate codec configuration mode");
    // Match the pinned ZoomPilot port order: encoded CAPTURE first, then raw
    // OUTPUT. Request the AGNOS host minima, but honor the driver's returned
    // counts only within its UAPI bound and our independent session budget.
    const uint32_t capture_count = request_buffers(
        V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, kMinCaptureBuffers,
        kMinCaptureBuffers, capture_reqbufs_owned);
    const uint32_t input_count = request_buffers(
        V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, kMinInputBuffers,
        kMinInputBuffers, input_reqbufs_owned);
    const uint64_t pool_bytes = uint64_t(input_count) * in_bytes +
                                uint64_t(capture_count) * cap_bytes;
    if (pool_bytes > kMaxSessionMemory - kMaxSessionScratch)
      fail("negotiated encoder buffers and bounded media scratch exceed per-session memory limit");

    allocate(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE, cap_bytes, outputs, 1, capture_count);
    allocate(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, in_bytes, inputs, 1, input_count);
  }
  uint32_t request_buffers(uint32_t type, uint32_t requested, uint32_t minimum,
                           bool &queue_owned) {
    v4l2_requestbuffers req{};
    req.type = type; req.memory = V4L2_MEMORY_USERPTR; req.count = requested;
    // Mark ownership before ioctl so even an error after partial kernel setup
    // gets a matching REQBUFS(0) attempt during teardown.
    queue_owned = true;
    if (!ioctl_retry(fd, VIDIOC_REQBUFS, &req)) fail("VIDIOC_REQBUFS failed");
    if (req.count < minimum || req.count > kMaxBuffersPerPort)
      fail("VIDIOC_REQBUFS returned a count outside the supported port bounds");
    return req.count;
  }
  void allocate(uint32_t type, size_t size, std::vector<Buffer> &buffers,
                uint32_t planes, uint32_t count) {
    if (count < 1 || count > kMaxBuffersPerPort)
      fail("USERPTR buffer count exceeds bounded session pool");
    for (uint32_t i = 0; i < count; ++i) buffers.push_back(ion.allocate(size));
    if (type == V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE) {
      for (uint32_t i = 0; i < count; ++i) queue(type, buffers[i], i, planes, size, 0, 0, false);
    }
  }
  void queue(uint32_t type, Buffer &b, uint32_t index, uint32_t planes, size_t len,
             uint64_t timestamp_ns, uint64_t sequence, bool input) {
    v4l2_buffer vb{}; std::array<v4l2_plane, VIDEO_MAX_PLANES> p{};
    vb.type = type; vb.memory = V4L2_MEMORY_USERPTR; vb.index = index; vb.length = planes; vb.m.planes = p.data();
    p[0].m.userptr = reinterpret_cast<unsigned long>(b.map); p[0].reserved[0] = uint32_t(b.fd);
    p[0].length = len;
    p[0].bytesused = input ? len : 0;
    if (input) {
      vb.flags |= V4L2_BUF_FLAG_TIMESTAMP_COPY;
      vb.timestamp.tv_sec = timestamp_ns / 1000000000ULL;
      vb.timestamp.tv_usec = (timestamp_ns % 1000000000ULL) / 1000ULL;
      vb.sequence = uint32_t(sequence);
    }
    if (!ioctl_retry(fd, VIDIOC_QBUF, &vb)) fail("V4L2 QBUF failed");
  }
  void start() {
    v4l2_buf_type out = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, cap = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
    if (!ioctl_retry(fd, VIDIOC_STREAMON, &cap)) fail("V4L2 capture STREAMON failed");
    streaming = true;
    if (!ioctl_retry(fd, VIDIOC_STREAMON, &out)) fail("V4L2 input STREAMON failed");
  }
  void stop() {
    v4l2_buf_type out = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE, cap = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
    ioctl_retry(fd, VIDIOC_STREAMOFF, &out); ioctl_retry(fd, VIDIOC_STREAMOFF, &cap);
    if (input_reqbufs_owned) {
      v4l2_requestbuffers release_out{}; release_out.type=out; release_out.memory=V4L2_MEMORY_USERPTR;
      ioctl_retry(fd,VIDIOC_REQBUFS,&release_out); input_reqbufs_owned=false;
    }
    if (capture_reqbufs_owned) {
      v4l2_requestbuffers release_cap{}; release_cap.type=cap; release_cap.memory=V4L2_MEMORY_USERPTR;
      ioctl_retry(fd,VIDIOC_REQBUFS,&release_cap); capture_reqbufs_owned=false;
    }
    streaming = false;
  }
  void request_keyframe() {
    v4l2_control key{}; key.id=V4L2_CID_MPEG_VIDC_VIDEO_REQUEST_IFRAME; key.value=1;
    if (!ioctl_retry(fd,VIDIOC_S_CTRL,&key)) fail("hardware I-frame request control unsupported");
  }
  bool set_bitrate(uint32_t requested, uint32_t &actual) {
    if(requested<96000 || requested>20000000 || !bitrate) fail("native bitrate control is outside its bound");
    v4l2_control target{}; target.id=V4L2_CID_MPEG_VIDEO_BITRATE; target.value=int32_t(requested);
    const bool set_ok=ioctl_retry(fd,VIDIOC_S_CTRL,&target);
    v4l2_control readback{}; readback.id=V4L2_CID_MPEG_VIDEO_BITRATE;
    const bool read_ok=ioctl_retry(fd,VIDIOC_G_CTRL,&readback);
    if(set_ok && read_ok && readback.value==int32_t(requested)) {
      bitrate=requested; actual=requested; return true;
    }
    // Even a failed S_CTRL may have partially changed hardware. Restore the
    // last exact-readback rate and prove it before acknowledging rejection.
    v4l2_control restore{}; restore.id=V4L2_CID_MPEG_VIDEO_BITRATE;
    restore.value=int32_t(bitrate);
    const bool restored=ioctl_retry(fd,VIDIOC_S_CTRL,&restore);
    v4l2_control verify{}; verify.id=V4L2_CID_MPEG_VIDEO_BITRATE;
    if(!restored || !ioctl_retry(fd,VIDIOC_G_CTRL,&verify) || verify.value!=int32_t(bitrate))
      fail("bitrate update failed and prior rate restoration could not be verified");
    actual=bitrate;
    return false;
  }
};

void rgba_to_nv12(const InputFrame &f, uint32_t width, uint32_t height, uint32_t stride, uint32_t uv,
                  uint32_t rgba_stride, uint8_t *dst) {
  memset(dst, 16, uv); memset(dst + uv, 128, size_t(stride) * height / 2);
  // BT.601 limited-range integer transform, RGBA byte order. 2x2 chroma average.
  for (uint32_t y = 0; y < height; ++y) for (uint32_t x = 0; x < width; ++x) {
    const uint8_t *px = f.pixels.data() + size_t(y) * rgba_stride + size_t(x) * 4;
    int r = px[0], g = px[1], b = px[2];
    dst[size_t(y) * stride + x] = uint8_t(std::clamp(((66*r + 129*g + 25*b + 128) >> 8) + 16, 16, 235));
  }
  for (uint32_t y = 0; y < height; y += 2) for (uint32_t x = 0; x < width; x += 2) {
    int us = 0, vs = 0;
    for (uint32_t dy = 0; dy < 2; ++dy) for (uint32_t dx = 0; dx < 2; ++dx) {
      const uint8_t *px = f.pixels.data() + size_t(y + dy) * rgba_stride + size_t(x + dx) * 4;
      int r=px[0], g=px[1], b=px[2]; us += ((-38*r - 74*g + 112*b + 128) >> 8) + 128; vs += ((112*r - 94*g - 18*b + 128) >> 8) + 128;
    }
    size_t pos = uv + size_t(y / 2) * stride + x;
    dst[pos] = uint8_t(std::clamp(us / 4, 16, 240)); dst[pos + 1] = uint8_t(std::clamp(vs / 4, 16, 240));
  }
}

void pack_input(const Device &d, const Args &a, const InputFrame &f, uint8_t *dst) {
  if (!dst || d.in_bytes < d.in_uv || f.pixels.empty()) fail("invalid native input buffer");
  // Reused ION allocations may contain an older frame in padding; initialize
  // the entire driver-sized buffer before writing visible pixels.
  memset(dst, 0, d.in_bytes);
  if (a.format == Format::kRgba) {
    rgba_to_nv12(f, a.width, a.height, d.in_stride, d.in_uv, a.stride, dst);
    return;
  }
  if (a.format != Format::kNv12) fail("unsupported native input format");
  memset(dst, 16, d.in_uv);
  const size_t visible_uv_bytes = size_t(d.in_stride) * (a.height / 2);
  if (d.in_uv + visible_uv_bytes > d.in_bytes) fail("negotiated NV12 buffer is shorter than visible planes");
  memset(dst + d.in_uv, 128, visible_uv_bytes);
  for (uint32_t y = 0; y < a.height; ++y)
    memcpy(dst + size_t(y) * d.in_stride, f.pixels.data() + size_t(y) * a.stride, a.width);
  for (uint32_t y = 0; y < a.height / 2; ++y)
    memcpy(dst + d.in_uv + size_t(y) * d.in_stride,
           f.pixels.data() + a.uv_offset + size_t(y) * a.stride, a.width);
}

bool parse_annexb(const uint8_t *data, size_t size, bool &idr, bool &pframe,
                  std::vector<uint8_t> &config, uint8_t expected_level_idc) {
  idr = pframe = false; bool sps=false, pps=false, seen=false;
  size_t i=0;
  while (i + 3 < size) {
    size_t start=i, prefix=0;
    if (data[i]==0 && data[i+1]==0 && data[i+2]==1) prefix=3;
    else if (i+4<=size && data[i]==0 && data[i+1]==0 && data[i+2]==0 && data[i+3]==1) prefix=4;
    if (!prefix) { ++i; continue; }
    seen = true;
    size_t end=start+prefix;
    while (end<size) {
      bool three = end+2<size && data[end]==0 && data[end+1]==0 && data[end+2]==1;
      bool four = end+3<size && data[end]==0 && data[end+1]==0 && data[end+2]==0 && data[end+3]==1;
      if (three || four) break;
      ++end;
    }
    if (end==start+prefix) return false;
    uint8_t type=data[start+prefix]&0x1f;
    if (data[start+prefix]&0x80) return false;
    if (type==7) {
      if (end-start-prefix<4) return false;
      uint8_t profile=data[start+prefix+1], constraints=data[start+prefix+2], level=data[start+prefix+3];
      if (profile!=0x42 || (constraints&0x4f)!=0x40 || level!=expected_level_idc) return false;
      config.insert(config.end(), data+start, data+end); sps=true;
    } else if (type==8) { config.insert(config.end(), data+start, data+end); pps=true; }
    else if (type==5) idr=true; else if (type==1) pframe=true;
    i=end;
  }
  if (sps != pps || config.size()>kMaxConfig) return false;
  return seen;
}

class BitReader {
 public:
  explicit BitReader(const std::vector<uint8_t> &bytes) : bytes_(bytes) {}
  uint32_t bits(unsigned count) {
    if (count>32 || bit_+count>bytes_.size()*8) fail("truncated SPS bitstream");
    uint32_t result=0;
    for(unsigned i=0;i<count;++i) result=(result<<1)|bit();
    return result;
  }
  uint32_t ue() {
    unsigned zeros=0;
    while (bit()==0) { if (++zeros>30) fail("oversized SPS Exp-Golomb value"); }
    if (!zeros) return 0;
    uint32_t suffix=bits(zeros);
    uint64_t value=((uint64_t(1)<<zeros)-1)+suffix;
    if(value>1000000) fail("SPS Exp-Golomb value exceeds bound");
    return uint32_t(value);
  }
  int32_t se() {
    uint32_t code=ue();
    int64_t value=(code&1)?int64_t(code+1)/2:-int64_t(code)/2;
    if(value<INT32_MIN||value>INT32_MAX) fail("SPS signed value exceeds bound");
    return int32_t(value);
  }
 private:
  uint32_t bit() {
    if(bit_>=bytes_.size()*8) fail("truncated SPS bitstream");
    uint32_t value=(bytes_[bit_/8]>>(7-(bit_%8)))&1; ++bit_; return value;
  }
  const std::vector<uint8_t> &bytes_;
  size_t bit_=0;
};

std::pair<uint32_t,uint32_t> sps_dimensions(const std::vector<uint8_t> &nal,
                                            uint8_t expected_level_idc) {
  if(nal.size()<5 || (nal[0]&0x1f)!=7 || nal[1]!=0x42 ||
     (nal[2]&0x4f)!=0x40 || nal[3]!=expected_level_idc)
    fail("SPS profile/level does not match the negotiated constrained-baseline output mode");
  std::vector<uint8_t> rbsp; rbsp.reserve(nal.size()-1);
  unsigned zeros=0;
  for(size_t i=1;i<nal.size();++i) {
    uint8_t byte=nal[i];
    if(zeros>=2 && byte==3) { zeros=0; continue; }
    rbsp.push_back(byte); zeros=byte==0?zeros+1:0;
  }
  BitReader r(rbsp);
  r.bits(24); // profile_idc, constraint flags, level_idc
  r.ue(); // seq_parameter_set_id
  r.ue(); // log2_max_frame_num_minus4
  uint32_t poc=r.ue();
  if(poc==0) r.ue();
  else if(poc==1) {
    r.bits(1); r.se(); r.se(); uint32_t cycle=r.ue();
    if(cycle>255) fail("SPS POC cycle exceeds bound");
    for(uint32_t i=0;i<cycle;++i) r.se();
  } else if(poc!=2) fail("unsupported SPS picture order mode");
  r.ue(); // max_num_ref_frames
  r.bits(1); // gaps_in_frame_num_value_allowed_flag
  uint64_t width_mbs=uint64_t(r.ue())+1;
  uint64_t height_map_units=uint64_t(r.ue())+1;
  bool frame_only=r.bits(1)!=0;
  if(!frame_only) r.bits(1); // mb_adaptive_frame_field_flag
  r.bits(1); // direct_8x8_inference_flag
  uint64_t crop_left=0,crop_right=0,crop_top=0,crop_bottom=0;
  if(r.bits(1)) { crop_left=r.ue(); crop_right=r.ue(); crop_top=r.ue(); crop_bottom=r.ue(); }
  uint64_t width=width_mbs*16;
  uint64_t height=height_map_units*16*(frame_only?1:2);
  uint64_t crop_x=(crop_left+crop_right)*2;
  uint64_t crop_y=(crop_top+crop_bottom)*2*(frame_only?1:2);
  if(crop_x>=width || crop_y>=height) fail("invalid SPS crop rectangle");
  width-=crop_x; height-=crop_y;
  if(width>kMaxDimension || height>kMaxDimension) fail("SPS dimensions exceed bound");
  return {uint32_t(width),uint32_t(height)};
}

std::pair<uint32_t,uint32_t> config_dimensions(const std::vector<uint8_t> &config,
                                               uint8_t expected_level_idc) {
  std::pair<uint32_t,uint32_t> dimensions{};
  size_t i=0;
  while(i+3<config.size()) {
    size_t start=i,prefix=0;
    if(config[i]==0&&config[i+1]==0&&config[i+2]==1) prefix=3;
    else if(i+4<=config.size()&&config[i]==0&&config[i+1]==0&&config[i+2]==0&&config[i+3]==1) prefix=4;
    if(!prefix){++i;continue;}
    size_t end=start+prefix;
    while(end<config.size()) {
      bool three=end+2<config.size()&&config[end]==0&&config[end+1]==0&&config[end+2]==1;
      bool four=end+3<config.size()&&config[end]==0&&config[end+1]==0&&config[end+2]==0&&config[end+3]==1;
      if (three || four) break;
      ++end;
    }
    if(end>start+prefix && (config[start+prefix]&0x1f)==7) {
      const auto current=sps_dimensions(std::vector<uint8_t>(config.begin()+start+prefix,config.begin()+end),
                                        expected_level_idc);
      if(dimensions.first && current!=dimensions) fail("H.264 SPS dimensions disagree within codec config");
      dimensions=current;
    }
    i=end;
  }
  if(!dimensions.first) fail("verified configuration lacks SPS dimensions");
  return dimensions;
}

struct OutputEvent {
  OutKind kind;
  std::vector<uint8_t> config;
  std::vector<uint8_t> payload;
};

class OutputValidator {
 public:
  OutputValidator(uint32_t width,uint32_t height,uint8_t level_idc)
      :expected_width_(width),expected_height_(height),expected_level_idc_(level_idc) {}
  void require_idr() {
    waiting_for_idr_ = true;
    reemit_config_ = !cached_config_.empty();
  }
  std::vector<OutputEvent> accept(bool config_flag, const uint8_t *bytes, size_t count) {
    if (!bytes || !count || count > kMaxAu) fail("empty or over-limit MSM VIDC output");
    bool idr=false,pframe=false;
    std::vector<uint8_t> found_config;
    if (!parse_annexb(bytes,count,idr,pframe,found_config,expected_level_idc_)) fail("invalid H.264 NAL framing or SPS");
    if (idr && pframe) fail("mixed IDR and P access units are unsupported");
    std::vector<OutputEvent> events;
    if (config_flag || (!idr && !pframe && !found_config.empty())) {
      if (idr || pframe || found_config.empty()) fail("invalid H.264 codec configuration packet");
      check_dimensions(found_config);
      if (cached_config_ != found_config) waiting_for_idr_ = true;
      cached_config_=std::move(found_config);
      events.push_back(OutputEvent{OutKind::kConfig,cached_config_,{}});
      reemit_config_ = false;
      return events;
    }
    if (!(idr || pframe)) fail("unsupported H.264 output packet");
    if (pframe && !idr && !found_config.empty()) fail("codec config changed on a non-IDR frame");
    if (idr && !found_config.empty() && (found_config!=cached_config_ || waiting_for_idr_)) {
      check_dimensions(found_config);
      cached_config_=found_config;
      waiting_for_idr_ = true;
      events.push_back(OutputEvent{OutKind::kConfig,cached_config_,{}});
      reemit_config_ = false;
    }
    if (cached_config_.empty()) fail("video access unit before verified SPS/PPS");
    if (pframe && waiting_for_idr_) return {};
    if (idr && waiting_for_idr_ && reemit_config_) {
      // A decoder may have lost reference state when it requested PLI. Repeat
      // the validated parameter sets immediately before the recovery IDR.
      events.push_back(OutputEvent{OutKind::kConfig,cached_config_,{}});
      reemit_config_ = false;
    }
    if (idr) waiting_for_idr_ = false;
    events.push_back(OutputEvent{idr?OutKind::kIdr:OutKind::kP,{},std::vector<uint8_t>(bytes,bytes+count)});
    return events;
  }
  const std::vector<uint8_t> &config() const { return cached_config_; }
 private:
  void check_dimensions(const std::vector<uint8_t> &config) const {
    auto dims=config_dimensions(config,expected_level_idc_);
    if(dims.first!=expected_width_||dims.second!=expected_height_) fail("H.264 SPS dimensions disagree with coded format");
  }
  uint32_t expected_width_,expected_height_;
  uint8_t expected_level_idc_;
  std::vector<uint8_t> cached_config_;
  bool waiting_for_idr_ = true;
  bool reemit_config_ = false;
};

void emit(OutKind kind, const InputFrame &f, uint32_t width, uint32_t height,
          const std::vector<uint8_t> &config, const uint8_t *payload, size_t payload_len) {
  if (config.size()>kMaxConfig || payload_len>kMaxAu || f.epoch.size()>kMaxEpoch) fail("output exceeds protocol bounds");
  std::vector<uint8_t> out; out.reserve(38+f.epoch.size()+config.size()+payload_len);
  out.insert(out.end(), {'C','M','R','O'}); out.push_back(1); out.push_back(uint8_t(kind)); out.push_back(0); out.push_back(0);
  put32(out,width); put32(out,height); put64(out,f.sequence); put64(out,f.captured_ns); put16(out,uint16_t(f.epoch.size())); put32(out,uint32_t(config.size())); put32(out,uint32_t(payload_len));
  out.insert(out.end(),f.epoch.begin(),f.epoch.end()); out.insert(out.end(),config.begin(),config.end());
  if (payload_len) out.insert(out.end(),payload,payload+payload_len);
  std::array<uint8_t,4> length{}; uint32_t n=uint32_t(out.size()); length[0]=n>>24;length[1]=n>>16;length[2]=n>>8;length[3]=n;
  write_all(STDOUT_FILENO,length.data(),length.size()); write_all(STDOUT_FILENO,out.data(),out.size());
}

void emit_bitrate_ack(const BitrateControl &request, bool accepted, uint32_t actual) {
  std::vector<uint8_t> out; out.reserve(24);
  out.insert(out.end(),{'C','M','R','A'}); out.push_back(1); out.push_back(accepted?1:0);
  out.push_back(0); out.push_back(0); put64(out,request.request_id);
  put32(out,request.bitrate); put32(out,actual);
  std::array<uint8_t,4> length{}; uint32_t n=uint32_t(out.size());
  length[0]=n>>24; length[1]=n>>16; length[2]=n>>8; length[3]=n;
  write_all(STDOUT_FILENO,length.data(),length.size());
  write_all(STDOUT_FILENO,out.data(),out.size());
}

bool capture_one(Device &d, const Args &a, Buffer &in, uint32_t in_index,
                 const InputFrame &f, OutputValidator &validator) {
  if (force_idr) {
    force_idr=0;
    validator.require_idr();
    v4l2_control ctrl{}; ctrl.id=V4L2_CID_MPEG_VIDC_VIDEO_REQUEST_IFRAME; ctrl.value=1;
    if (!ioctl_retry(d.fd,VIDIOC_S_CTRL,&ctrl)) fail("hardware keyframe request failed");
  }
  pack_input(d,a,f,in.map);
  d.queue(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,in,in_index,1,d.in_bytes,f.captured_ns,f.sequence,true);
  bool got_frame=false;
  auto deadline=std::chrono::steady_clock::now()+d.capture_timeout;
  while (!got_frame) {
    auto now=std::chrono::steady_clock::now();
    if (now>=deadline) fail("MSM VIDC capture dequeue timed out");
    auto remain=std::chrono::duration_cast<std::chrono::milliseconds>(deadline-now).count();
    pollfd pfd{d.fd,POLLIN,0}; int pr;
    do { pr=poll_hook(&pfd,1,int(std::max<int64_t>(1,remain))); } while(pr<0&&errno==EINTR&&!stop_requested);
    if (stop_requested) return false;
    if(pr==0) fail("MSM VIDC capture dequeue timed out");
    if(pr<0 || (pfd.revents&(POLLERR|POLLHUP|POLLNVAL))) fail("MSM VIDC output poll error");
    v4l2_buffer cap{}; std::array<v4l2_plane,VIDEO_MAX_PLANES> planes{};
    cap.type=V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE; cap.memory=V4L2_MEMORY_USERPTR; cap.length=1; cap.m.planes=planes.data();
    if(!ioctl_retry(d.fd,VIDIOC_DQBUF,&cap)) {
      if(errno==EAGAIN) { timespec pause{0,1000000}; nanosleep(&pause,nullptr); continue; }
      fail("V4L2 capture dequeue failed");
    }
    if(cap.index>=d.outputs.size()) fail("driver returned invalid capture index");
    Buffer &out=d.outputs[cap.index]; size_t used=planes[0].bytesused; size_t offset=planes[0].data_offset;
    if(offset>used || used-offset>kMaxAu || used>out.size) fail("invalid H.264 buffer bounds");
    const uint8_t *bytes=out.map+offset; size_t count=used-offset;
    bool config_flag=(cap.flags & V4L2_QCOM_BUF_FLAG_CODECCONFIG)!=0;
    auto events=validator.accept(config_flag,bytes,count);
    bool has_frame=std::any_of(events.begin(),events.end(),[](const OutputEvent &event) {
      return event.kind==OutKind::kIdr || event.kind==OutKind::kP;
    });
    if (has_frame) {
      if(cap.timestamp.tv_sec<0 || cap.timestamp.tv_usec<0 || cap.timestamp.tv_usec>=1000000) fail("invalid V4L2 timestamp");
      uint64_t ts=uint64_t(cap.timestamp.tv_sec)*1000000000ULL+uint64_t(cap.timestamp.tv_usec)*1000ULL;
      uint64_t delta=ts>f.captured_ns?ts-f.captured_ns:f.captured_ns-ts;
      if(!ts || delta>=1000) fail("encoder timestamp does not match capture timestamp");
    }
    for (const auto &event : events) {
      emit(event.kind,f,a.out_width,a.out_height,event.config,
           event.payload.empty()?nullptr:event.payload.data(),event.payload.size());
      if (event.kind==OutKind::kIdr || event.kind==OutKind::kP) got_frame=true;
    }
    // A P picture emitted before the requested recovery IDR is deliberately
    // dropped. It completes this one input slot so the next source frame can
    // reach hardware; no dependent output has yet been published.
    d.queue(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE,out,cap.index,1,out.size,0,0,false);
    if (events.empty()) break;
  }
  v4l2_buffer done{}; std::array<v4l2_plane,VIDEO_MAX_PLANES> p{};
  done.type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE; done.memory=V4L2_MEMORY_USERPTR; done.length=1; done.m.planes=p.data();
  auto input_deadline=std::chrono::steady_clock::now()+std::chrono::seconds(3);
  while (!ioctl_retry(d.fd,VIDIOC_DQBUF,&done)) {
    if (errno!=EAGAIN && errno!=EINTR) fail("input completion dequeue failed");
    if (stop_requested) return false;
    if (std::chrono::steady_clock::now()>=input_deadline) fail("input completion timed out");
    timespec pause{0,1000000}; nanosleep(&pause,nullptr);
  }
  if(done.index!=in_index) fail("input completion index mismatch");
  return true;
}

[[maybe_unused]] int run(int argc,char **argv) {
  Args a=parse_args(argc,argv);
  struct sigaction sa{}; sa.sa_handler=native_signal_handler; sigemptyset(&sa.sa_mask);
  if (sigaction(SIGUSR1,&sa,nullptr) || sigaction(SIGTERM,&sa,nullptr) || sigaction(SIGINT,&sa,nullptr)) fail("could not install bounded signal handlers");
  struct sigaction pipe_sa{}; pipe_sa.sa_handler=SIG_IGN; sigemptyset(&pipe_sa.sa_mask);
  if (sigaction(SIGPIPE,&pipe_sa,nullptr)) fail("could not ignore closed output pipe");
  Device d; d.fd=open(a.device.c_str(),O_RDWR|O_CLOEXEC|O_NONBLOCK);
  if(d.fd<0) fail("cannot open configured V4L2 encoder");
  d.check_driver(); d.configure(a); d.start(); d.request_keyframe();
  // One input in flight; bounded latency and no dependent access units dropped.
  uint32_t next=0; bool eof=false;
  OutputValidator validator(a.out_width,a.out_height,a.h264_level_idc);
  validator.require_idr();
  std::string source_epoch;
  uint64_t last_sequence=0,last_capture=0;
  while(true) {
    if (stop_requested) break;
    InputCommand command=read_command(a,eof); if(eof) break;
    if(command.kind==InputCommand::Kind::kSetBitrate) {
      uint32_t actual=0;
      bool accepted=d.set_bitrate(command.control.bitrate,actual);
      emit_bitrate_ack(command.control,accepted,actual);
      continue;
    }
    InputFrame f=std::move(command.frame);
    if (source_epoch.empty()) source_epoch=f.epoch;
    if (f.epoch!=source_epoch || (last_sequence && f.sequence<=last_sequence) ||
        (last_capture && f.captured_ns<=last_capture)) fail("source epoch/sequence/timestamp discontinuity requires encoder restart");
    last_sequence=f.sequence; last_capture=f.captured_ns;
    if(d.inputs.empty()) fail("no input USERPTR buffers");
    Buffer &in=d.inputs[next%d.inputs.size()];
    if (!capture_one(d,a,in,next%d.inputs.size(),f,validator)) break;
    ++next;
  }
  d.stop(); return 0;
}
}  // namespace

#ifndef NATIVE_V4L2_NO_MAIN
int main(int argc,char **argv) {
  try { return run(argc,argv); }
  catch (const std::exception &e) { std::cerr << "native_v4l2_error=" << e.what() << "\n"; return 2; }
}
#endif
