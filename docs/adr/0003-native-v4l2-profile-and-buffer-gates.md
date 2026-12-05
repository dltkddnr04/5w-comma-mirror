# ADR 0003: Native MSM VIDC encoder integration gates

Status: **software integration present; target encoder acceptance blocked**  
Date: 2026-12-05

## Decision

The sender now has a persistent native V4L2 helper wired to the real-source
dispatcher path. It is opt-in through the reviewed sender activation marker,
admits at most one native session, and fails closed unless the exact Qualcomm
node, returned formats, controls, buffer limits, frame rate, timestamps, and
emitted SPS/AUs pass runtime checks. This is an implementation candidate, not
evidence that the target driver accepts the helper's buffers or settings.

No production encoder fallback is added. The existing FFmpeg/libx264 path is
only used by explicit synthetic tests. The target's reported FFmpeg build does
not expose the capabilities required by that test backend and must not be
treated as a production path.

## Pinned source findings

At ZoomPilot `62258a0d7ca1cbcf2267013bf2f77319fddb3ba0`:

- [`V4LEncoder` opens and checks a specific MSM VIDC device](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/loggerd/encoder/v4l_encoder.cc). Its path is `/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1`; the owner subsequently confirmed this exact path for the target. The implementation also checks `msm_vidc_driver` and `msm_vidc_venc`. The helper must use only this explicitly configured path and verify the returned identity; it must not scan `/dev/video*` or choose a fallback node.
- [`V4LEncoder::queue_buffer`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/loggerd/encoder/v4l_encoder.cc) submits `V4L2_MEMORY_USERPTR`, the mapped pointer, and the buffer fd in `v4l2_plane.reserved[0]`. [`VisionBuf`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/visionipc/visionbuf.h) carries fd, mapping, stride, UV offset, and plane pointers. The pinned `VisionBuf::allocate` creates a shared `/dev/shm` file and `sync()` is a no-op in [`visionbuf.cc`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/visionipc/visionbuf.cc). The helper now allocates bounded POSIX shared-memory buffers and submits their pointer plus fd. This matches the broad pinned backing-store class but does **not** prove that this exact AGNOS kernel/driver accepts a separately created shared-memory fd or has equivalent cache/synchronization behavior.
- [`VisionIpcClient::recv`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/visionipc/visionipc_client.cc) returns a pointer into its reusable buffer ring. The current Python road adapter copies rows into owned bytes and discards the source fd. A future zero-copy path must retain the VisionIPC mapping until the encoder's input-done notification; a copy path must allocate the exact shared-fd buffer type accepted by this driver.
- The packet callback receives a pointer into the capture buffer, which is requeued immediately after the callback. Any producer must synchronously copy the access unit before returning. The upstream input-done callback is invoked only after the output buffer is dequeued. Output timestamps are copied from `timestamp_eof`; upstream asserts that the encoded timestamp matches the submitted camera timestamp.
- The upstream H.264 configuration explicitly requests **High profile and CABAC**, including for its live encoder. The existing Android/browser offer pins `profile-level-id=42e01f` (Constrained Baseline, level 3.1). Those are incompatible settings. The helper requests Baseline/CAVLC and level 3.1, reads controls back, then inspects SPS profile and coded dimensions. It refuses incompatible bitstreams before publication; it never relabels an SPS.
- Upstream uses Qualcomm `CODECCONFIG`/`EOS` flags and a Qualcomm force-I-frame control. A generic V4L2 keyframe control or `V4L2_BUF_FLAG_KEYFRAME` alone is not evidence of an emitted IDR. The new PLI/FIR bridge deliberately records feed/profile requests only; a target encoder must acknowledge the request and the resulting AU must contain an actual IDR before the broker resumes a decoder chain.
- Upstream sets input/output formats but does not prove the target will accept the requested dimensions, plane count, strides, or secondary downscale. A backend must inspect the returned formats and reject incompatible results; it may not silently crop, stretch, or software-scale.

## Licensing and source reuse

No ZoomPilot implementation code was copied into this repository. At the pinned
revision, [`NOTICE.md`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/NOTICE.md)
states that the repository is governed by a custom license requiring written
permission for commercial, for-profit, or closed-source use and an attribution
notice on redistribution. The encoder file's independent copyright/license
lineage has not been established. Do not vendor or link this implementation
into a distributed binary until the applicable license and notices have been
reviewed.

## Implemented software path and evidence

- Real-source `ui`, `wide`, and `narrow` inputs use one persistent native helper
  per admitted feed/profile. RGBA UI is converted to NV12 in the helper; road
  NV12 preserves source stride and UV offset. Unsupported crop/layout metadata
  is rejected. There is no production software or JPEG fallback.
- Native admission is capped at one session until target capacity is measured.
  Three-process FFmpeg capacity remains synthetic-test-only. Installation is
  inactive by default; a separate digest-approved manual activation action
  starts only this project service and never enables boot startup.
- The helper holds one input at a time, uses bounded shared-memory pools and
  bounded CMRI/CMRO records, validates returned frame rate and NV12/H.264
  layout, and pairs V4L2 timestamps to source capture timestamps. It caches
  SPS/PPS, requires an actual IDR after startup and PLI, drops dependent P
  frames while waiting, and repeats validated config before a recovery IDR.
- Python tests cover the dispatcher contract, profile gate, PLI output-queue
  recovery, one-session admission, and protocol limits. Linux fake-driver tests
  model the UAPI request sequence, USERPTR/fd descriptor shape, equivalent and
  incorrect frame-rate returns, buffer bounds, config/IDR/P/PLI sequencing,
  and repeated `EAGAIN` timeout. They do not model a Qualcomm kernel or prove
  the driver's buffer-import behavior.

- Python and Go inspect the SPS profile bytes before an AU is admitted. Both
  accept the negotiated `42e01f` and the RFC-equivalent constrained-baseline
  `42c01f` without rewriting the stream; High/Main or incompatible constraints
  fail closed.
- PLI/FIR from a public UI/Wide/Narrow track is coalesced by feed/profile and
  returned through the existing loopback-only demand response. Driver requests
  are excluded. Dispatcher demand removal clears queued keyframe requests. An
  encoder without `request_keyframe()` reports the unsupported state rather
  than pretending that the request was fulfilled.
- Synthetic Go and Python tests exercise these guards. They do not open V4L2,
  use comma four images, prove the source clock, or establish encoding
  performance.

## Required parked-target gates before native backend work can be accepted

1. Confirm the canonical node path and `VIDIOC_QUERYCAP` driver/card under the
   existing service identity without changing services or camera state.
2. Record the exact kernel/UAPI headers and test the NV12 multi-plane
   USERPTR-plus-fd import path using non-camera synthetic frames. Check
   returned plane count, stride, sizeimage, colorspace, and crop behavior.
3. Verify buffer cache/lifetime behavior and clean stop on the target; do not
   rely on the upstream implementation's silent poll timeout loop or
   unbounded EOS join.
4. Request Baseline/CAVLC, decode the actual emitted SPS/AUs, verify an actual
   IDR after startup and PLI, and test one persistent session at a time before
   considering additional sessions. Existing recording must remain unaffected.
5. On a parked target, run exactly one session with a non-camera synthetic
   pattern under the existing service identity. Verify USERPTR plus shared-fd
   import, input completion/lifetime, color conversion, Baseline/CAVLC SPS,
   actual IDR after startup/PLI, 20/5 FPS behavior, bounded stop, and no
   interference with the stock recorder. Until then, service activation and
   all hardware/performance claims remain blocked.

The user-reported AGNOS build, architecture, UID/GID, and device node are
inputs for future validation, not independently observed device evidence.
