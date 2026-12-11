# Native MSM VIDC helper

`v4l2_encoder_helper.cc` is a new Linux V4L2 UAPI implementation. It does not
reuse ZoomPilot source. It opens only the reported path
`/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1`, requires exact
`msm_vidc_driver` / `msm_vidc_venc` identity and streaming multi-planar encoder
capability (either the combined M2M bit or both direction queue bits), and
fails closed unless the driver accepts single-plane contiguous
NV12 input, H.264 output at exact requested dimensions, Constrained
Baseline/CAVLC with a level selected from the output mode (Level 3.1 within its
limits, or Level 3.2 only for 1344×760 at 20 FPS), zero MSM VIDC B frames,
USERPTR buffers, separate codec config, explicit
bitrate, and the MSM VIDC I-frame request control. The emitted SPS is parsed;
only constrained baseline with the exact selected level and coded dimensions
equal to the negotiated output format is forwarded. These checks do not prove
the target driver supports them.

For generic Linux build headers that omit Qualcomm private control names, the
helper supplies the pinned UAPI's base `(V4L2_CTRL_CLASS_MPEG | 0x2000)` and
offsets for `NUM_B_FRAMES` and `REQUEST_IFRAME`. It still requires the exact
MSM VIDC device identity and successful control set/readback at runtime.

Build on the intended Linux sysroot with `native/build_v4l2_encoder.sh`. The
source uses system Linux UAPI headers; C++ runtimes are linked statically and
remaining ELF dependencies are checked and printed. A Linux fake-driver test is
`native/run_fake_driver_test.sh`; it injects ioctl results, checks the ioctl
order, models ION allocate/share/free ownership, and checks USERPTR plus
`plane.reserved[0]` carries the exported descriptor. It does not model the
Qualcomm kernel or act as a DMA-BUF exporter and is not hardware acceptance.

## Process protocol

One persistent process owns one feed/profile encoder. The parent owns demand,
process admission, capture and CMIP publishing. No socket or network listener
is opened by this helper. One input is in flight; the helper does not discard
dependent H.264 pictures. Signal `SIGUSR1` coalesces a keyframe request and
issues `V4L2_CID_MPEG_VIDC_VIDEO_REQUEST_IFRAME` at the next input boundary.
`SIGTERM`, `SIGINT`, or stdin EOF stop streams and release the V4L2 fd and
exported DMA-BUF fds, ION handles, and the ION client fd.

Invocation:

```text
msm-v4l2-encoder-helper \
  --device /dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1 \
  --feed ui|wide|narrow --profile primary|secondary --fps 20|5 \
  --format rgba|nv12 --width W --height H --stride S --uv-offset N \
  --output-width W --output-height H --bitrate BITS_PER_SECOND
```

Input is repeated CMRI records. Its fixed header is the 46-byte network-order
layout `!4sBBBBIIIIQQHI`: magic `CMRI`, version 1, format (1 RGBA / 2 NV12),
profile (0 primary / 1 secondary), reserved zero, source width, source height,
source stride, source UV offset, source sequence, capture time in ns, epoch
length, raw payload length. Printable ASCII epoch (1–128 bytes) and exact raw
pixels follow. Payloads are bounded at 8 MiB; DMA pools plus bounded input, AU,
codec-config, and serialized-record scratch are capped at 64 MiB per helper
process, excluding runtime/library overhead. UI RGBA is R,G,B,A
and is converted to NV12 with the BT.601 limited-range integer transform off
the renderer thread.
Road NV12 must already be packed to the visible crop with exact visible width
and height. The helper reads the MSM VIDC NV12 `bytesperline` and Y scanline
count back with `VIDIOC_G_FMT`; it places UV after the reported Y scanlines and
copies visible rows honoring source stride and UV offset. The driver-reported
`sizeimage` is the padded allocation size, not `stride * visible_height * 3/2`.
Other crop/layout forms are rejected by the parent before CMRI submission.
The helper requests the pinned AGNOS MSM VENC host minima (4 raw OUTPUT and 5
encoded CAPTURE buffers), allocates the counts returned by V4L2, bounds each
port by `VIDEO_MAX_FRAME` (64), and accounts for the pool and worst-case bounded
media scratch within the existing 64 MiB session limit. The kernel source logs
undersized host requests and passes the actual count to firmware; this minimum
does not establish a measured hardware session or throughput result.

Stdout is a sequence of 4-byte big-endian length-prefixed CMRO bodies. Each
fixed body is `!4sBBBBIIQQHII` (42 bytes): magic `CMRO`, version 1, kind (0
config / 1 IDR / 2 P), two reserved zero bytes, coded width, coded height,
source sequence, exact source capture time in ns, epoch length, config length,
and AU length, followed by UTF-8 epoch, Annex-B SPS/PPS, and AU bytes. A config
record identifies the source frame which caused the configuration output; the
following IDR repeats the metadata. The parent verifies and attaches the
cached config to CMIP. Config is capped at 64 KiB and each AU at 1 MiB.

The helper compares V4L2's microsecond `timeval` echo with the input capture
time (delta under 1 microsecond) and emits the original nanosecond timestamp,
not a reconstructed timestamp. This follows the pinned caller's
`timestamp_eof/1000` input and echo assertion. The Qualcomm `reserved[0]`
fd-import convention and one-plane USERPTR lifetime were checked against
AGNOS 20.6 kernel commit
[`e88ac80cc893f8d1808be58affdfc8c638e6b898`](https://github.com/commaai/agnos-kernel-sdm845/tree/e88ac80cc893f8d1808be58affdfc8c638e6b898).
The pinned VIDC importer requires a DMA-BUF fd, so POSIX `shm_open` is not a
compatible backing fd. The helper uses the kernel's ION allocation/share UAPI
on non-secure system heap ID 25. This is source-backed, not live target
validation: `/dev/ion` node presence/permissions, actual allocation success,
supported formats, downscaling, controls, profile, keyframe response,
multi-session limits, and recorder coexistence still require a parked test on
the target AGNOS/kernel. AGNOS 20.6's pinned boot setup assigns `/dev/ion` to
`gpu:0660`, and its `comma` account is configured in the `gpu` supplementary
group. The explicit one-session encoder-proof command checks that expected node
metadata and the current `comma` process's O_RDWR permission before V4L2
session setup; it does not change permissions or allocate through the preflight.
The subsequent synthetic helper run remains the only check of actual ION
allocation and VIDC import. The existing fake-driver test models ION
allocate/share/free and fd lifetime; it is not a DMA-BUF exporter or Qualcomm
driver emulator.

This helper is used only by the WebRTC sender package. The helper itself does
not install or activate a service. No Driver feed or remote input is supported.
