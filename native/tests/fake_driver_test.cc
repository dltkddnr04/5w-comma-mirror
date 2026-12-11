#define NATIVE_V4L2_NO_MAIN
#include "../v4l2_encoder_helper.cc"

#include <cassert>
#include <map>
#include <unistd.h>

namespace {
std::vector<unsigned long> seen;
std::map<uint32_t, int32_t> controls;
std::map<uint32_t, int32_t> override_control_readback;
uint32_t fail_control_readback=0;
std::map<int32_t, size_t> ion_allocations;
std::map<int32_t, int> ion_shared_fds;
std::vector<int> exported_dma_buf_fds;
int32_t next_ion_handle=1;
unsigned int poll_calls=0, capture_eagain=0;
uint32_t fake_query_capabilities=V4L2_CAP_DEVICE_CAPS;
uint32_t fake_query_device_caps=0x04203000; // pinned QUERYCAP observed MSM mask
std::string fake_query_driver="msm_vidc_driver", fake_query_card="msm_vidc_venc";
uint32_t fake_rate_num=2, fake_rate_den=40;
uint32_t fake_input_buffer_count=kMinInputBuffers;
uint32_t fake_capture_buffer_count=kMinCaptureBuffers;
uint32_t fail_reqbufs_type=0;
unsigned int ion_alloc_calls=0, fail_ion_alloc_on_call=0;
std::vector<std::pair<uint32_t,uint32_t>> reqbuf_requests;
std::vector<uint32_t> reqbuf_releases;
bool clamp_bitrate_control=false;
bool fail_ion_alloc=false, fail_ion_share=false;
uint32_t reject_bitrate_value=0, clamp_runtime_bitrate_value=0, fail_bitrate_value=0;
unsigned int iframe_control_writes=0, bitrate_control_writes=0;
std::array<unsigned long,kMaxBuffersPerPort> capture_userptrs{};
std::vector<uint8_t> recovery_config, recovery_idr;
bool emit_recovery_idr=false;
unsigned int recovery_output_index=0;
uint32_t format_width=640, format_height=360;
bool bad_nv12_readback=false;
uint32_t align_up(uint32_t value, uint32_t alignment) {
  return (value + alignment - 1) / alignment * alignment;
}
uint32_t fake_venus_nv12_size(uint32_t width, uint32_t height) {
  const uint32_t stride=align_up(width,128);
  const uint32_t y_scanlines=align_up(height,32);
  const uint32_t uv_scanlines=align_up(height/2,16);
  uint32_t size=stride*y_scanlines + stride*uv_scanlines + 4096 +
                std::max(16u*1024u,8*stride);
  size=align_up(size,4096);
  size+=align_up(width,512)*512;
  return align_up(size,4096);
}
int fake_ioctl(int, unsigned long req, void *arg) {
  seen.push_back(req);
  if (req == kIonIocAlloc) {
    ++ion_alloc_calls;
    auto *a=static_cast<IonAllocationData *>(arg);
    assert(a->len && a->len <= kMaxSessionMemory);
    assert(a->align == 4096);
    assert(a->heap_id_mask == kIonSystemHeapMask);
    assert(a->flags == kIonFlagCached);
    if (fail_ion_alloc || ion_alloc_calls==fail_ion_alloc_on_call) { errno=ENODEV; return -1; }
    a->handle=next_ion_handle++;
    ion_allocations[a->handle]=a->len;
  } else if (req == kIonIocShare) {
    auto *s=static_cast<IonFdData *>(arg);
    auto allocation=ion_allocations.find(s->handle);
    assert(allocation!=ion_allocations.end());
    if (fail_ion_share) { errno=ENOTTY; return -1; }
    char path[]="/tmp/cmirror-fake-ion-XXXXXX";
    int shared_fd=mkstemp(path);
    assert(shared_fd>=0);
    assert(unlink(path)==0);
    assert(ftruncate(shared_fd,off_t(allocation->second))==0);
    s->fd=shared_fd;
    ion_shared_fds[s->handle]=shared_fd;
    exported_dma_buf_fds.push_back(shared_fd);
  } else if (req == kIonIocFree) {
    auto *h=static_cast<IonHandleData *>(arg);
    auto allocation=ion_allocations.find(h->handle);
    assert(allocation!=ion_allocations.end());
    auto shared=ion_shared_fds.find(h->handle);
    if (shared!=ion_shared_fds.end()) {
      errno=0;
      assert(fcntl(shared->second,F_GETFD)==-1 && errno==EBADF);
      ion_shared_fds.erase(shared);
    }
    ion_allocations.erase(allocation);
  } else if (req == VIDIOC_QUERYCAP) {
    auto *c = static_cast<v4l2_capability *>(arg);
    strcpy(reinterpret_cast<char *>(c->driver), fake_query_driver.c_str());
    strcpy(reinterpret_cast<char *>(c->card), fake_query_card.c_str());
    c->capabilities = fake_query_capabilities;
    c->device_caps = fake_query_device_caps;
  } else if (req == VIDIOC_S_FMT) {
    auto *f = static_cast<v4l2_format *>(arg);
    assert(f->fmt.pix_mp.num_planes == 1);
    assert(f->fmt.pix_mp.pixelformat == V4L2_PIX_FMT_NV12 || f->fmt.pix_mp.pixelformat == V4L2_PIX_FMT_H264);
    assert(f->fmt.pix_mp.width == format_width && f->fmt.pix_mp.height == format_height);
    // Accept only exact source/coded dimensions. Deliberately no mock scaling.
    if (f->fmt.pix_mp.pixelformat == V4L2_PIX_FMT_NV12) {
      // Pinned msm_venc_s_fmt returns VENUS_BUFFER_SIZE but leaves stride and
      // scanlines for the subsequent VIDIOC_G_FMT readback.
      f->fmt.pix_mp.plane_fmt[0].sizeimage = fake_venus_nv12_size(format_width,format_height);
    } else {
      f->fmt.pix_mp.plane_fmt[0].sizeimage = 1024*1024;
    }
  } else if (req == VIDIOC_G_FMT) {
    auto *f=static_cast<v4l2_format *>(arg);
    assert(f->type==V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE);
    f->fmt.pix_mp.width=format_width;
    f->fmt.pix_mp.height=format_height;
    f->fmt.pix_mp.pixelformat=V4L2_PIX_FMT_NV12;
    f->fmt.pix_mp.num_planes=1;
    f->fmt.pix_mp.plane_fmt[0].bytesperline=align_up(format_width,128);
    f->fmt.pix_mp.plane_fmt[0].reserved[0]=bad_nv12_readback?format_height-1:align_up(format_height,32);
    f->fmt.pix_mp.plane_fmt[0].sizeimage=fake_venus_nv12_size(format_width,format_height);
  } else if (req == VIDIOC_S_PARM) {
    auto *p = static_cast<v4l2_streamparm *>(arg);
    assert(p->type == V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE);
    assert(p->parm.output.timeperframe.numerator == 1);
    assert(p->parm.output.timeperframe.denominator == 20);
    p->parm.output.timeperframe.numerator = fake_rate_num;
    p->parm.output.timeperframe.denominator = fake_rate_den;
  } else if (req == VIDIOC_S_CTRL) {
    auto *c = static_cast<v4l2_control *>(arg);
    if (c->id == V4L2_CID_MPEG_VIDEO_BITRATE) {
      ++bitrate_control_writes;
      if (uint32_t(c->value)==reject_bitrate_value || uint32_t(c->value)==fail_bitrate_value) {
        errno=ERANGE; return -1;
      }
      controls[c->id] = clamp_bitrate_control ? c->value - 1 : c->value;
      if (uint32_t(c->value)==clamp_runtime_bitrate_value) controls[c->id]=c->value-1;
    } else {
      if (c->id == V4L2_CID_MPEG_VIDC_VIDEO_REQUEST_IFRAME) ++iframe_control_writes;
      controls[c->id] = c->value;
    }
  } else if (req == VIDIOC_G_CTRL) {
    auto *c = static_cast<v4l2_control *>(arg);
    if (c->id==fail_control_readback) { errno=EINVAL; return -1; }
    auto it=override_control_readback.find(c->id);
    c->value=it==override_control_readback.end()?controls[c->id]:it->second;
  } else if (req == VIDIOC_REQBUFS) {
    auto *r = static_cast<v4l2_requestbuffers *>(arg);
    assert(r->memory == V4L2_MEMORY_USERPTR);
    if (!r->count) {
      reqbuf_releases.push_back(r->type);
    } else {
      reqbuf_requests.emplace_back(r->type,r->count);
      if (fail_reqbufs_type==r->type) { fail_reqbufs_type=0; errno=ENODEV; return -1; }
      if (r->type==V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE) r->count=fake_input_buffer_count;
      else if (r->type==V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE) r->count=fake_capture_buffer_count;
      else assert(false);
    }
  } else if (req == VIDIOC_QBUF) {
    auto *b = static_cast<v4l2_buffer *>(arg);
    assert(b->memory == V4L2_MEMORY_USERPTR);
    assert(b->length == 1);
    assert(b->m.planes[0].m.userptr != 0);
    assert(b->m.planes[0].reserved[0] > 0);
    assert(std::find(exported_dma_buf_fds.begin(),exported_dma_buf_fds.end(),
                     int(b->m.planes[0].reserved[0]))!=exported_dma_buf_fds.end());
    if (b->type == V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE) {
      assert(b->index < capture_userptrs.size());
      capture_userptrs[b->index]=b->m.planes[0].m.userptr;
    } else if (b->type == V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE) {
      assert(b->m.planes[0].bytesused == b->m.planes[0].length); // contiguous NV12 Y+UV
    }
  } else if (req == VIDIOC_STREAMON) {
    auto *type = static_cast<v4l2_buf_type *>(arg);
    assert(*type == V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE || *type == V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE);
  } else if (req == VIDIOC_STREAMOFF) {
    auto *type = static_cast<v4l2_buf_type *>(arg);
    assert(*type == V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE || *type == V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE);
  } else if (req == VIDIOC_DQBUF) {
    auto *b = static_cast<v4l2_buffer *>(arg);
    if (b->type == V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE) {
      if (emit_recovery_idr && recovery_output_index < 2) {
        const bool config_event=recovery_output_index==0;
        const auto &bytes=config_event ? recovery_config : recovery_idr;
        assert(!bytes.empty() && capture_userptrs[0]!=0);
        memcpy(reinterpret_cast<void *>(capture_userptrs[0]),bytes.data(),bytes.size());
        b->index=0;
        b->m.planes[0].data_offset=0;
        b->m.planes[0].bytesused=uint32_t(bytes.size());
        b->flags=config_event ? V4L2_QCOM_BUF_FLAG_CODECCONFIG : 0;
        b->timestamp.tv_sec=9;
        b->timestamp.tv_usec=0;
        ++recovery_output_index;
        return 0;
      }
      ++capture_eagain; errno=EAGAIN; return -1;
    }
    assert(b->type == V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE);
    b->index=0;
    return 0;
  } else {
    assert(false && "unexpected ioctl in fake driver");
  }
  return 0;
}
int fake_poll(pollfd *fds, nfds_t count, int) {
  assert(count==1 && (fds[0].events&POLLIN)); ++poll_calls; fds[0].revents=POLLIN; return 1;
}
}

int main() {
  ioctl_hook = fake_ioctl;
  // The pinned Qualcomm encoder reports the two MPLANE queue interfaces
  // separately, under DEVICE_CAPS: effective device_caps is exactly 0x04203000.
  auto querycap_accepts = [] {
    Device probe; probe.fd=-1;
    try { probe.check_driver(); return true; }
    catch (const std::runtime_error &) { return false; }
  };
  assert(fake_query_device_caps==0x04203000 && querycap_accepts());
  fake_query_capabilities=V4L2_CAP_STREAMING | V4L2_CAP_VIDEO_M2M_MPLANE;
  assert(querycap_accepts()); // combined M2M MPLANE remains supported
  fake_query_capabilities=V4L2_CAP_DEVICE_CAPS;
  const H264Level mode31 = h264_level_for_output(536,240,20);
  const H264Level road32 = h264_level_for_output(1344,760,20);
  const H264Level secondary31 = h264_level_for_output(448,254,5);
  assert(mode31.idc==0x1f && mode31.v4l2==V4L2_MPEG_VIDEO_H264_LEVEL_3_1);
  assert(secondary31.idc==0x1f && secondary31.v4l2==V4L2_MPEG_VIDEO_H264_LEVEL_3_1);
  assert(road32.idc==0x20 && road32.v4l2==V4L2_MPEG_VIDEO_H264_LEVEL_3_2);
  bool unsupported_level=false;
  try { (void)h264_level_for_output(1920,720,20); } catch(const std::runtime_error &) { unsupported_level=true; }
  assert(unsupported_level);
  fake_query_device_caps=V4L2_CAP_STREAMING | V4L2_CAP_VIDEO_OUTPUT_MPLANE;
  assert(!querycap_accepts()); // one direction cannot identify an encoder
  fake_query_device_caps=V4L2_CAP_VIDEO_OUTPUT_MPLANE | V4L2_CAP_VIDEO_CAPTURE_MPLANE;
  assert(!querycap_accepts()); // both queues without streaming are insufficient
  fake_query_device_caps=0x04203000;
  fake_query_driver="other_driver";
  assert(!querycap_accepts());
  fake_query_driver="msm_vidc_driver"; fake_query_card="other_card";
  assert(!querycap_accepts());
  fake_query_card="msm_vidc_venc";
  fake_query_capabilities=V4L2_CAP_DEVICE_CAPS;
  Args a; a.feed="wide"; a.format=Format::kNv12; a.profile=Profile::kPrimary;
  a.width=640; a.height=360; a.stride=640; a.uv_offset=640*360;
  a.out_width=640; a.out_height=360; a.fps=20; a.bitrate=1000000;
  a.h264_level_idc=0x1f; a.v4l2_h264_level=V4L2_MPEG_VIDEO_H264_LEVEL_3_1;
  Device d; d.fd=9;
  d.ion.fd=99; // injected ION client descriptor; no target /dev/ion access
  d.check_driver();
  d.configure(a);
  d.start();
  assert(seen.front() == VIDIOC_QUERYCAP);
  assert(std::count(seen.begin(), seen.end(), VIDIOC_S_FMT) == 2);
  assert(std::count(seen.begin(), seen.end(), VIDIOC_G_FMT) == 1);
  assert(std::count(seen.begin(), seen.end(), VIDIOC_REQBUFS) == 2);
  assert(reqbuf_requests.size()==2);
  assert(reqbuf_requests[0]==std::make_pair(uint32_t(V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE),kMinCaptureBuffers));
  assert(reqbuf_requests[1]==std::make_pair(uint32_t(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE),kMinInputBuffers));
  assert(d.inputs.size()==kMinInputBuffers && d.outputs.size()==kMinCaptureBuffers);
  assert(std::count(seen.begin(), seen.end(), VIDIOC_QBUF) == kMinCaptureBuffers); // capture buffers prequeued
  assert(std::count(seen.begin(), seen.end(), kIonIocAlloc) == kMinInputBuffers+kMinCaptureBuffers);
  assert(std::count(seen.begin(), seen.end(), kIonIocShare) == kMinInputBuffers+kMinCaptureBuffers);
  assert(std::count(seen.begin(), seen.end(), VIDIOC_STREAMON) == 2);
  assert(controls[V4L2_CID_MPEG_VIDEO_H264_PROFILE] == V4L2_MPEG_VIDEO_H264_PROFILE_CONSTRAINED_BASELINE);
  assert(controls[V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE] == V4L2_MPEG_VIDEO_H264_ENTROPY_MODE_CAVLC);
  assert(controls[V4L2_CID_MPEG_VIDC_VIDEO_NUM_B_FRAMES] == 0);
  assert(controls[V4L2_CID_MPEG_VIDEO_BITRATE] == 1000000);
  assert(bitrate_control_writes == 1); // one explicit requested rate, then G_CTRL readback
  uint32_t observed_rate=0;
  assert(d.set_bitrate(2000000,observed_rate) && observed_rate==2000000);
  assert(d.bitrate==2000000 && controls[V4L2_CID_MPEG_VIDEO_BITRATE]==2000000);
  reject_bitrate_value=3000000;
  assert(!d.set_bitrate(3000000,observed_rate) && observed_rate==2000000);
  assert(d.bitrate==2000000 && controls[V4L2_CID_MPEG_VIDEO_BITRATE]==2000000);
  reject_bitrate_value=0;
  // A successful S_CTRL with a clamped G_CTRL is also rejected, but the
  // previous exact-readback value remains active when restoration succeeds.
  clamp_runtime_bitrate_value=2500000;
  assert(!d.set_bitrate(2500000,observed_rate) && observed_rate==2000000);
  assert(d.bitrate==2000000 && controls[V4L2_CID_MPEG_VIDEO_BITRATE]==2000000);
  clamp_runtime_bitrate_value=0;
  d.request_keyframe();
  assert(controls[V4L2_CID_MPEG_VIDC_VIDEO_REQUEST_IFRAME] == 1);
  const std::vector<uint8_t> sps_pps={0,0,1,0x67,0x42,0xc0,0x1f,0xdc,0x0a,0x02,0xff,0x97,
    0x01,0x10,0,0,0x03,0,0x10,0,0,0x03,0x02,0x80,0xf1,0x83,0x38,
    0,0,1,0x68,0xce,0x0f,0x2c,0x80};
  const uint8_t idr_bytes[]={0,0,1,0x65,0x80};
  // The first source input carries a single contiguous USERPTR+reserved-fd
  // descriptor as in the pinned V4LEncoder contract.
  d.queue(V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,d.inputs[0],0,1,d.in_bytes,123456789000ULL,1,true);
  assert(std::count(seen.begin(), seen.end(), VIDIOC_QBUF) == kMinCaptureBuffers + 1);
  auto capture_sfmt=std::find(seen.begin(),seen.end(),VIDIOC_S_FMT);
  assert(capture_sfmt!=seen.end() && std::distance(capture_sfmt,std::find(capture_sfmt,seen.end(),VIDIOC_S_PARM))==1);
  auto rate=std::find(seen.begin(),seen.end(),VIDIOC_S_PARM);
  assert(rate!=seen.end() && std::distance(rate,std::find(rate,seen.end(),VIDIOC_S_FMT))==1);
  d.stop(); d.fd=-1;
  d.inputs.clear(); d.outputs.clear();
  assert(ion_allocations.empty() && ion_shared_fds.empty());
  d.ion.fd=-1; // do not close the synthetic descriptor

  auto accepts_control_readback = [&] {
    Device probe; probe.fd=-1; probe.ion.fd=99;
    bool accepted=false;
    try { probe.check_driver(); probe.configure(a); accepted=true; }
    catch (const std::runtime_error &) {}
    probe.inputs.clear(); probe.outputs.clear();
    assert(ion_allocations.empty() && ion_shared_fds.empty());
    probe.ion.fd=-1;
    return accepted;
  };
  override_control_readback={{V4L2_CID_MPEG_VIDEO_H264_PROFILE,-EINVAL},
                             {V4L2_CID_MPEG_VIDEO_H264_LEVEL,-EINVAL}};
  assert(accepts_control_readback());
  override_control_readback[V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE]=-EINVAL;
  assert(!accepts_control_readback());
  override_control_readback.erase(V4L2_CID_MPEG_VIDEO_H264_ENTROPY_MODE);
  override_control_readback[V4L2_CID_MPEG_VIDEO_H264_PROFILE]=V4L2_MPEG_VIDEO_H264_PROFILE_BASELINE;
  assert(!accepts_control_readback());
  override_control_readback.clear();
  fail_control_readback=V4L2_CID_MPEG_VIDEO_H264_PROFILE;
  assert(!accepts_control_readback());
  fail_control_readback=0;
  // Plain Baseline output must not pass SPS validation even if the driver
  // claimed to apply the Constrained Baseline request.
  auto plain_baseline=sps_pps;
  plain_baseline[5]=0x80;
  bool saw_idr=false,saw_pframe=false;
  std::vector<uint8_t> parsed_config;
  assert(!parse_annexb(plain_baseline.data(),plain_baseline.size(),saw_idr,saw_pframe,parsed_config,0x1f));

  // The output-mode selector accepts only the measured road-primary exception
  // at Level 3.2; all smaller modes remain at the existing Level 3.1.
  // Three-byte Annex B start code, NAL header, profile, constraints, level.
  auto sps_level32=sps_pps; sps_level32[6]=0x20;
  OutputValidator level32_validator(640,360,0x20);
  auto level32_events=level32_validator.accept(true,sps_level32.data(),sps_level32.size());
  assert(level32_events.size()==1 && level32_events[0].kind==OutKind::kConfig);
  OutputValidator level31_validator(640,360,0x1f);
  bool wrong_level_rejected=false;
  try { level31_validator.accept(true,sps_level32.data(),sps_level32.size()); }
  catch(const std::runtime_error &) { wrong_level_rejected=true; }
  assert(wrong_level_rejected);

  // Exercise the actual product encoder control path at 1344x760@20. A fake
  // driver is used; this proves selection/control wiring, not hardware output.
  format_width=1344; format_height=760;
  Args road_args=a; road_args.width=1344; road_args.height=760; road_args.stride=1344;
  road_args.uv_offset=1344*760; road_args.out_width=1344; road_args.out_height=760;
  road_args.h264_level_idc=0x20; road_args.v4l2_h264_level=V4L2_MPEG_VIDEO_H264_LEVEL_3_2;
  Device road_device; road_device.fd=-1; road_device.ion.fd=99;
  road_device.check_driver(); road_device.configure(road_args);
  assert(controls[V4L2_CID_MPEG_VIDEO_H264_LEVEL]==V4L2_MPEG_VIDEO_H264_LEVEL_3_2);
  road_device.inputs.clear(); road_device.outputs.clear();
  assert(ion_allocations.empty() && ion_shared_fds.empty());
  road_device.ion.fd=-1;
  format_width=640; format_height=360;

  // Exercise the actual UI geometry: MSM VIDC returns stride and Y scanlines
  // only through G_FMT, while sizeimage includes its padded Venus allocation.
  // The former tight `stride * visible_height` assumption rejected this S_FMT.
  format_width=536; format_height=240; seen.clear(); bad_nv12_readback=false;
  Args ui_args=a; ui_args.feed="ui"; ui_args.format=Format::kRgba;
  ui_args.width=format_width; ui_args.height=format_height; ui_args.stride=format_width*4;
  ui_args.uv_offset=0; ui_args.out_width=format_width; ui_args.out_height=format_height;
  ui_args.h264_level_idc=0x1f; ui_args.v4l2_h264_level=V4L2_MPEG_VIDEO_H264_LEVEL_3_1;
  Device ui_device; ui_device.fd=-1; ui_device.ion.fd=99;
  ui_device.check_driver(); ui_device.configure(ui_args);
  assert(ui_device.in_stride==640 && ui_device.in_scanlines==256);
  assert(ui_device.in_uv==640u*256u);
  assert(ui_device.in_bytes==fake_venus_nv12_size(536,240));
  assert(ui_device.in_bytes>ui_device.in_uv+640u*120u);
  assert(std::count(seen.begin(),seen.end(),VIDIOC_G_FMT)==1);
  InputFrame ui_frame; ui_frame.pixels.resize(size_t(536)*240*4);
  for(size_t i=0;i<ui_frame.pixels.size();i+=4) {
    ui_frame.pixels[i]=255; ui_frame.pixels[i+1]=0; ui_frame.pixels[i+2]=0; ui_frame.pixels[i+3]=255;
  }
  Buffer &ui_input=ui_device.inputs[0];
  memset(ui_input.map,0xee,ui_device.in_bytes);
  pack_input(ui_device,ui_args,ui_frame,ui_input.map);
  assert(ui_input.map[0]!=16 && ui_input.map[536]==16);
  assert(ui_input.map[ui_device.in_uv-1]==16);
  assert(ui_input.map[ui_device.in_uv]!=0xee && ui_input.map[ui_device.in_uv+640-1]==128);
  assert(ui_input.map[ui_device.in_bytes-1]==0);
  ui_device.inputs.clear(); ui_device.outputs.clear();
  assert(ion_allocations.empty() && ion_shared_fds.empty());
  ui_device.ion.fd=-1;
  bad_nv12_readback=true;
  Device bad_ui; bad_ui.fd=-1; bad_ui.ion.fd=-1;
  bool rejected_bad_readback=false;
  try { bad_ui.check_driver(); bad_ui.configure(ui_args); }
  catch(const std::runtime_error &) { rejected_bad_readback=true; }
  assert(rejected_bad_readback);
  assert(ion_allocations.empty() && ion_shared_fds.empty());
  bad_nv12_readback=false; format_width=640; format_height=360;
  // A silent hardware clamp followed by a failed restore is not acknowledged:
  // the caller observes helper termination and retires only this encoder.
  Device unrestoreable; unrestoreable.fd=15; unrestoreable.ion.fd=98; unrestoreable.check_driver(); unrestoreable.configure(a);
  clamp_runtime_bitrate_value=2500000; fail_bitrate_value=a.bitrate;
  bool restore_rejected=false;
  try { unrestoreable.set_bitrate(2500000,observed_rate); } catch (const std::runtime_error &) { restore_rejected=true; }
  assert(restore_rejected && unrestoreable.bitrate==a.bitrate);
  clamp_runtime_bitrate_value=0; fail_bitrate_value=0; unrestoreable.fd=-1;
  unrestoreable.inputs.clear(); unrestoreable.outputs.clear();
  assert(ion_allocations.empty() && ion_shared_fds.empty());
  unrestoreable.ion.fd=-1;

  // The existing fake driver verifies the real helper's ION request/ownership
  // path and that failed DMA-BUF export releases the originating ION handle.
  IonAllocator failed_allocation; failed_allocation.fd=97;
  fail_ion_alloc=true;
  bool allocation_rejected=false;
  try { (void)failed_allocation.allocate(4096); } catch (const std::runtime_error &) { allocation_rejected=true; }
  fail_ion_alloc=false;
  assert(allocation_rejected && ion_allocations.empty());
  fail_ion_share=true;
  bool export_rejected=false;
  try { (void)failed_allocation.allocate(4096); } catch (const std::runtime_error &) { export_rejected=true; }
  fail_ion_share=false;
  assert(export_rejected && ion_allocations.empty() && ion_shared_fds.empty());
  failed_allocation.fd=-1;
  InputFrame black; black.pixels.assign(16, 0);
  uint8_t yuv[6]{}; rgba_to_nv12(black,2,2,2,4,8,yuv);
  assert(yuv[0]==16 && yuv[1]==16 && yuv[2]==16 && yuv[3]==16 && yuv[4]==128 && yuv[5]==128);
  InputFrame white; white.pixels.assign(16,255);
  rgba_to_nv12(white,2,2,2,4,8,yuv);
  assert(yuv[0]==235 && yuv[4]==128 && yuv[5]==128);
  const uint8_t au[] = {0,0,0,1,0x67,0x42,0xe0,0x1f,0x80,0,0,1,0x68,0x80,0,0,1,0x65,0x80};
  bool idr=false,p=false; std::vector<uint8_t> config;
  assert(parse_annexb(au,sizeof(au),idr,p,config,0x1f));
  assert(idr && !p && !config.empty());
  const uint8_t final_sps[] = {0,0,1,0x67,0x42,0xe0,0x1f,0x80};
  idr=false;p=false;config.clear();
  assert(!parse_annexb(final_sps,sizeof(final_sps),idr,p,config,0x1f)); // PPS absent
  assert(config.size()==sizeof(final_sps) && config.back()==0x80); // final NAL not truncated
  const uint8_t p_au[] = {0,0,1,0x41,0x80}; idr=false;p=false;config.clear();
  assert(parse_annexb(p_au,sizeof(p_au),idr,p,config,0x1f));
  assert(!idr && p && config.empty());
  OutputValidator validator(640,360,0x1f);
  auto events=validator.accept(true,sps_pps.data(),sps_pps.size()); // separate CODECCONFIG output
  assert(events.size()==1 && events[0].kind==OutKind::kConfig);
  assert(validator.accept(false,p_au,sizeof(p_au)).empty()); // no P before initial IDR
  bool rejected=false;
  OutputValidator wrong_dimensions(320,180,0x1f);
  try { wrong_dimensions.accept(false,sps_pps.data(),sps_pps.size()); } catch (const std::runtime_error &) { rejected=true; }
  assert(rejected);
  auto mixed_sps=sps_pps;
  const uint8_t other_size_sps[]={0,0,1,0x67,0x42,0xc0,0x1f,0x56,0x40,0x50,0x67,0xe7,0xc0,0x44,0x0,0x0,0x3,0x0,0x4,0x0,0x0,0x3,0x0,0xc8,0x3c,0x60,0xc9,0x20};
  mixed_sps.insert(mixed_sps.end(),std::begin(other_size_sps),std::end(other_size_sps));
  rejected=false;
  try { validator.accept(true,mixed_sps.data(),mixed_sps.size()); } catch (const std::runtime_error &) { rejected=true; }
  assert(rejected && validator.config()==sps_pps);
  events=validator.accept(false,idr_bytes,sizeof(idr_bytes));
  assert(events.size()==1 && events[0].kind==OutKind::kIdr && events[0].config.empty());
  events=validator.accept(false,p_au,sizeof(p_au));
  assert(events.size()==1 && events[0].kind==OutKind::kP);
  events=validator.accept(false,p_au,sizeof(p_au)); // verified config persists across frames
  assert(events.size()==1 && events[0].kind==OutKind::kP);
  validator.require_idr(); // PLI/FIR recovery gate
  assert(validator.accept(false,p_au,sizeof(p_au)).empty());
  // The cached SPS/PPS must be repeated before a config-free recovery IDR.
  events=validator.accept(false,idr_bytes,sizeof(idr_bytes));
  assert(events.size()==2 && events[0].kind==OutKind::kConfig &&
         events[0].config==sps_pps && events[1].kind==OutKind::kIdr);
  assert(events[1].config.empty());
  validator.require_idr();
  events=validator.accept(true,sps_pps.data(),sps_pps.size()); // a new CODECCONFIG event
  assert(events.size()==1 && events[0].kind==OutKind::kConfig);
  events=validator.accept(false,idr_bytes,sizeof(idr_bytes));
  assert(events.size()==1 && events[0].kind==OutKind::kIdr); // no redundant duplicate
  const uint8_t partial[]={0,0,1,0x67,0x42}; rejected=false;
  try { validator.accept(false,partial,sizeof(partial)); } catch (const std::runtime_error &) { rejected=true; }
  assert(rejected);
  OutputValidator no_config_validator(640,360,0x1f); rejected=false;
  try { no_config_validator.accept(false,p_au,sizeof(p_au)); } catch (const std::runtime_error &) { rejected=true; }
  assert(rejected);

  // A pending or slow V4L2 dequeue may not spin forever on EAGAIN.
  poll_hook=fake_poll;
  Device timeout_device; timeout_device.fd=10;
  timeout_device.ion.fd=open("/dev/null",O_RDWR|O_CLOEXEC);
  assert(timeout_device.ion.fd>=0);
  timeout_device.check_driver(); timeout_device.configure(a);
  timeout_device.capture_timeout=std::chrono::milliseconds(3); timeout_device.start();
  InputFrame timeout_frame; timeout_frame.sequence=8; timeout_frame.captured_ns=9000000000ULL;
  timeout_frame.epoch="epoch"; timeout_frame.pixels.assign(640*360*3/2,128);
  OutputValidator timeout_validator(640,360,0x1f);
  events=timeout_validator.accept(true,sps_pps.data(),sps_pps.size());
  assert(events.size()==1 && events[0].kind==OutKind::kConfig);
  events=timeout_validator.accept(false,idr_bytes,sizeof(idr_bytes));
  assert(events.size()==1 && events[0].kind==OutKind::kIdr);
  assert(timeout_validator.accept(false,p_au,sizeof(p_au)).size()==1);
  // This is the same handler registered by run(). Its next capture consumes
  // the signal, requests a V4L2 I-frame, and accepts only the synthetic
  // CODECCONFIG -> IDR response before reopening the output P-frame gate.
  unsigned int iframe_before_signal=iframe_control_writes;
  struct sigaction test_pli_action{};
  test_pli_action.sa_handler=native_signal_handler;
  sigemptyset(&test_pli_action.sa_mask);
  assert(sigaction(SIGUSR1,&test_pli_action,nullptr)==0);
  assert(raise(SIGUSR1)==0);
  assert(force_idr==1);
  recovery_config=sps_pps;
  recovery_idr.assign(idr_bytes,idr_bytes+sizeof(idr_bytes));
  recovery_output_index=0;
  emit_recovery_idr=true;
  const int saved_stdout=dup(STDOUT_FILENO); assert(saved_stdout>=0);
  const int null_stdout=open("/dev/null",O_WRONLY|O_CLOEXEC); assert(null_stdout>=0);
  assert(dup2(null_stdout,STDOUT_FILENO)>=0); close(null_stdout);
  const bool recovered=capture_one(timeout_device,a,timeout_device.inputs[0],0,timeout_frame,timeout_validator);
  assert(dup2(saved_stdout,STDOUT_FILENO)>=0); close(saved_stdout);
  emit_recovery_idr=false;
  assert(recovered && recovery_output_index==2);
  assert(force_idr==0 && iframe_control_writes==iframe_before_signal+1);
  assert(controls[V4L2_CID_MPEG_VIDC_VIDEO_REQUEST_IFRAME]==1);
  assert(timeout_validator.accept(false,p_au,sizeof(p_au)).size()==1);
  // A later blocked dequeue still times out rather than spinning forever.
  rejected=false;
  try { capture_one(timeout_device,a,timeout_device.inputs[0],0,timeout_frame,timeout_validator); } catch (const std::runtime_error &) { rejected=true; }
  assert(rejected && poll_calls>0 && capture_eagain>0);
  timeout_device.stop(); timeout_device.fd=-1; poll_hook=real_poll;
  timeout_device.inputs.clear(); timeout_device.outputs.clear();
  assert(ion_allocations.empty() && ion_shared_fds.empty());
  close(timeout_device.ion.fd); timeout_device.ion.fd=-1;

  // The driver may return an equivalent exact rate as 2/40; any mismatch is
  // refused before buffer allocation rather than rounded/assumed.
  fake_rate_num=2; fake_rate_den=40;
  Device equivalent_rate; equivalent_rate.fd=11;
  equivalent_rate.ion.fd=open("/dev/null",O_RDWR|O_CLOEXEC);
  assert(equivalent_rate.ion.fd>=0);
  equivalent_rate.check_driver(); equivalent_rate.configure(a);
  equivalent_rate.stop(); equivalent_rate.fd=-1;
  equivalent_rate.inputs.clear(); equivalent_rate.outputs.clear();
  assert(ion_allocations.empty() && ion_shared_fds.empty());
  close(equivalent_rate.ion.fd); equivalent_rate.ion.fd=-1;
  fake_rate_den=39;
  Device wrong_rate; wrong_rate.fd=12; wrong_rate.check_driver(); rejected=false;
  try { wrong_rate.configure(a); } catch (const std::runtime_error &) { rejected=true; }
  assert(rejected);
  wrong_rate.fd=-1; fake_rate_num=2; fake_rate_den=40;

  // A driver which silently clamps the requested bitrate is not accepted as
  // the configured profile: the mandatory readback fails before allocation.
  const auto request_buffers_before_bad_bitrate =
      std::count(seen.begin(), seen.end(), VIDIOC_REQBUFS);
  clamp_bitrate_control=true;
  Device bad_bitrate; bad_bitrate.fd=14; bad_bitrate.check_driver(); rejected=false;
  try { bad_bitrate.configure(a); } catch (const std::runtime_error &) { rejected=true; }
  assert(rejected);
  assert(std::count(seen.begin(), seen.end(), VIDIOC_REQBUFS)==request_buffers_before_bad_bitrate);
  bad_bitrate.fd=-1; clamp_bitrate_control=false;

  // A valid VIDC may increase the requested counts; allocate exactly the
  // returned per-port counts while remaining below the session memory budget.
  fake_input_buffer_count=6; fake_capture_buffer_count=7;
  {
    Device adjusted_counts; adjusted_counts.fd=-1; adjusted_counts.ion.fd=99;
    adjusted_counts.check_driver(); adjusted_counts.configure(a);
    assert(adjusted_counts.inputs.size()==6 && adjusted_counts.outputs.size()==7);
    assert(ion_allocations.size()==13 && ion_shared_fds.size()==13);
    adjusted_counts.stop();
    adjusted_counts.inputs.clear(); adjusted_counts.outputs.clear();
    assert(ion_allocations.empty() && ion_shared_fds.empty());
    adjusted_counts.ion.fd=-1;
  }

  // A returned count below the pinned host minimum fails closed and releases
  // both queues before any ION buffer is allocated.
  reqbuf_releases.clear();
  fake_input_buffer_count=3; fake_capture_buffer_count=kMinCaptureBuffers;
  {
    Device below_minimum; below_minimum.fd=-1; below_minimum.ion.fd=99; rejected=false;
    try { below_minimum.check_driver(); below_minimum.configure(a); }
    catch (const std::runtime_error &) { rejected=true; }
    assert(rejected && ion_allocations.empty() && ion_shared_fds.empty());
    below_minimum.ion.fd=-1;
  }
  assert((reqbuf_releases==std::vector<uint32_t>{
      V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE}));

  // A failure requesting the second queue also retires the first reservation.
  reqbuf_releases.clear(); fail_reqbufs_type=V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
  {
    Device request_failure; request_failure.fd=-1; request_failure.ion.fd=99; rejected=false;
    try { request_failure.check_driver(); request_failure.configure(a); }
    catch (const std::runtime_error &) { rejected=true; }
    assert(rejected && ion_allocations.empty() && ion_shared_fds.empty());
    request_failure.ion.fd=-1;
  }
  assert((reqbuf_releases==std::vector<uint32_t>{
      V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE}));

  // A partial DMA-BUF allocation failure after capture buffers were queued
  // releases those buffers and both V4L2 reservations during stack teardown.
  reqbuf_releases.clear();
  fail_ion_alloc_on_call=ion_alloc_calls+7;
  {
    Device partial_pool; partial_pool.fd=-1; partial_pool.ion.fd=99; rejected=false;
    try { partial_pool.check_driver(); partial_pool.configure(a); }
    catch (const std::runtime_error &) { rejected=true; }
    assert(rejected);
    partial_pool.ion.fd=-1;
  }
  fail_ion_alloc_on_call=0;
  assert(ion_allocations.empty() && ion_shared_fds.empty());
  assert((reqbuf_releases==std::vector<uint32_t>{
      V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE}));

  // A kernel response above the pinned VIDEO_MAX_FRAME bound is rejected.
  reqbuf_releases.clear();
  fake_input_buffer_count=kMinInputBuffers; fake_capture_buffer_count=kMaxBuffersPerPort+1;
  {
    Device excessive_count; excessive_count.fd=-1; excessive_count.ion.fd=99; rejected=false;
    try { excessive_count.check_driver(); excessive_count.configure(a); }
    catch (const std::runtime_error &) { rejected=true; }
    assert(rejected && ion_allocations.empty() && ion_shared_fds.empty());
    excessive_count.ion.fd=-1;
  }
  assert((reqbuf_releases==std::vector<uint32_t>{V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE}));

  // Even source-valid maximum counts cannot exceed the strict aggregate memory cap.
  reqbuf_releases.clear();
  fake_input_buffer_count=kMaxBuffersPerPort; fake_capture_buffer_count=kMaxBuffersPerPort;
  {
    Device over_budget; over_budget.fd=-1; over_budget.ion.fd=99; rejected=false;
    try { over_budget.check_driver(); over_budget.configure(a); }
    catch (const std::runtime_error &) { rejected=true; }
    assert(rejected && ion_allocations.empty() && ion_shared_fds.empty());
    over_budget.ion.fd=-1;
  }
  assert((reqbuf_releases==std::vector<uint32_t>{
      V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE,V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE}));
  fake_input_buffer_count=kMinInputBuffers; fake_capture_buffer_count=kMinCaptureBuffers;

  // Round-trip the CMRI fixed header through the same bounded reader used by
  // the executable (2x2 contiguous NV12 test bytes only).
  Args input_args; input_args.feed="wide"; input_args.format=Format::kNv12; input_args.profile=Profile::kPrimary;
  input_args.width=2; input_args.height=2; input_args.stride=2; input_args.uv_offset=4;
  std::vector<uint8_t> input={'C','M','R','I',1,2,0,0};
  put32(input,2); put32(input,2); put32(input,2); put32(input,4); put64(input,7); put64(input,9000000001ULL); put16(input,3); put32(input,6);
  input.insert(input.end(),{'e','p','1'}); input.insert(input.end(),{16,16,16,16,128,128});
  int fds[2]; int saved_stdin=dup(STDIN_FILENO); assert(saved_stdin>=0);
  // Interleave CMRI, CMRC and CMRI in one pipe: each whole record retains its
  // exact frame/control boundary and order.
  std::vector<uint8_t> control={'C','M','R','C',1,1,0,0};
  put64(control,44); put32(control,1750000);
  std::vector<uint8_t> input2=input; input2[31]=8; // second frame sequence 8
  std::vector<uint8_t> combined=input; combined.insert(combined.end(),control.begin(),control.end());
  combined.insert(combined.end(),input2.begin(),input2.end());
  assert(pipe(fds)==0); write_all(fds[1],combined.data(),combined.size()); close(fds[1]);
  assert(dup2(fds[0],STDIN_FILENO)>=0); close(fds[0]);
  bool eof=false; InputCommand first=read_command(input_args,eof);
  assert(!eof && first.kind==InputCommand::Kind::kFrame && first.frame.sequence==7);
  InputCommand middle=read_command(input_args,eof);
  assert(!eof && middle.kind==InputCommand::Kind::kSetBitrate && middle.control.request_id==44 && middle.control.bitrate==1750000);
  InputCommand last=read_command(input_args,eof);
  assert(!eof && last.kind==InputCommand::Kind::kFrame && last.frame.sequence==8);
  assert(dup2(saved_stdin,STDIN_FILENO)>=0); close(saved_stdin);

  // Verify the byte-for-byte CMRO event contract with a config record followed
  // by a video record; no network, V4L2 device or synthetic decoder is involved.
  int old_stdout=dup(STDOUT_FILENO); assert(old_stdout>=0); assert(pipe(fds)==0);
  assert(dup2(fds[1],STDOUT_FILENO)>=0); close(fds[1]);
  InputFrame meta; meta.sequence=9; meta.captured_ns=123456789000ULL; meta.epoch="epoch";
  emit(OutKind::kConfig,meta,640,360,sps_pps,nullptr,0);
  std::vector<uint8_t> no_config;
  emit(OutKind::kIdr,meta,640,360,no_config,idr_bytes,sizeof(idr_bytes));
  assert(dup2(old_stdout,STDOUT_FILENO)>=0); close(old_stdout);
  uint8_t records[512]{}; ssize_t n=read(fds[0],records,sizeof(records)); close(fds[0]); assert(n>4);
  uint32_t body_len=be32(records); assert(body_len==42+5+sps_pps.size());
  const uint8_t *body=records+4;
  assert(memcmp(body,"CMRO",4)==0 && body[4]==1 && body[5]==0 && body[6]==0 && body[7]==0);
  assert(be32(body+8)==640 && be32(body+12)==360 && be64(body+16)==9 && be64(body+24)==meta.captured_ns);
  assert(be16(body+32)==5 && be32(body+34)==sps_pps.size() && be32(body+38)==0);
  assert(memcmp(body+42,"epoch",5)==0 && memcmp(body+47,sps_pps.data(),sps_pps.size())==0);
  uint32_t second_len=be32(records+4+body_len); const uint8_t *second=records+8+body_len;
  assert(second_len==42+5+sizeof(idr_bytes) && second[5]==1 && be32(second+34)==0 && be32(second+38)==sizeof(idr_bytes));
  old_stdout=dup(STDOUT_FILENO); assert(old_stdout>=0); assert(pipe(fds)==0);
  assert(dup2(fds[1],STDOUT_FILENO)>=0); close(fds[1]);
  BitrateControl ack_request{44,1750000}; emit_bitrate_ack(ack_request,false,2000000);
  assert(dup2(old_stdout,STDOUT_FILENO)>=0); close(old_stdout);
  uint8_t ack_bytes[64]{}; n=read(fds[0],ack_bytes,sizeof(ack_bytes)); close(fds[0]);
  assert(n==28 && be32(ack_bytes)==24 && memcmp(ack_bytes+4,"CMRA",4)==0);
  assert(ack_bytes[8]==1 && ack_bytes[9]==0 && be64(ack_bytes+12)==44);
  assert(be32(ack_bytes+20)==1750000 && be32(ack_bytes+24)==2000000);
  std::puts("FAKE_V4L2_USERPTR_RESERVED_FD_SEQUENCE_PASS");
}
