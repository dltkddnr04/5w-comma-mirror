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
- The exact target source pin is AGNOS builder [`5b865b6cff9499fdf71ab6492de26ad0bd3ca536`](https://github.com/commaai/agnos-builder/tree/5b865b6cff9499fdf71ab6492de26ad0bd3ca536), whose kernel submodule is [`agnos-kernel-sdm845@e88ac80cc893f8d1808be58affdfc8c638e6b898`](https://github.com/commaai/agnos-kernel-sdm845/tree/e88ac80cc893f8d1808be58affdfc8c638e6b898). In this kernel, [`msm_vidc_qbuf`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/media/platform/msm/vidc/msm_vidc.c#L493-L530) copies `reserved[0]` into `m.fd`; [`msm_comm_get_vidc_buffer`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/media/platform/msm/vidc/msm_vidc_common.c#L6521-L6608) imports that fd as a DMA-BUF and registers/maps it, while [`msm_smem_get_dma_buf`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/media/platform/msm/vidc/msm_smem.c#L205-L222) calls `dma_buf_get`. [`dma_buf_get`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/dma-buf/dma-buf.c#L442-L456) rejects file descriptors that are not DMA-BUF files. This makes the helper's prior POSIX `shm_open` fd categorically incompatible with this pinned kernel importer; a shm fd is not made into a DMA-BUF by being kept open or mapped. [`msm_vidc_buf_queue`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/media/platform/msm/vidc/msm_vidc.c#L1228-L1263) converts an import failure into a session error.
- The pinned ZoomPilot [`VisionBuf::allocate`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/visionipc/visionbuf.cc) and [`V4LEncoder::queue_buffer`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/loggerd/encoder/v4l_encoder.cc#L44-L61) also show `/dev/shm` allocations passed as `reserved[0]`; `VisionIpcServer::create_buffers` calls that allocator, and encoder capture buffers call it too. This is a source-level mismatch between the two pins, not a claim that a live device was observed failing. No target-device encoding, kernel revision, `/dev/ion` node permission, or camera/recorder coexistence was tested in this work.
- The helper now uses the pinned kernel's ION UAPI rather than POSIX shared memory. AGNOS builder's [`build_kernel.sh`](https://github.com/commaai/agnos-builder/blob/5b865b6cff9499fdf71ab6492de26ad0bd3ca536/build_kernel.sh) selects [`tici_defconfig`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/arch/arm64/configs/tici_defconfig#L4260-L4263); that config enables `CONFIG_ION=y` and `CONFIG_ION_MSM=y`. Comma's [`comma_tizi.dts`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/arch/arm64/boot/dts/qcom/comma_tizi.dts) includes the SDM845 tree whose [`sdm845-ion.dtsi`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/arch/arm64/boot/dts/qcom/sdm845-ion.dtsi) declares the non-secure system heap at ID 25. [`msm_ion.h`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/staging/android/uapi/msm_ion.h#L36-L60) identifies that heap ID; [`ion.h`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/staging/android/uapi/ion.h#L75-L174) defines allocation and `ION_IOC_SHARE`; and [`ion.c`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/staging/android/ion/ion.c#L1570-L1620) exports a DMA-BUF fd with `O_CLOEXEC`. The helper requests only that non-secure system heap, maps the exported fd, and frees the ION handle after closing the exported fd. The pinned VIDC [`msm_smem.c`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/media/platform/msm/vidc/msm_smem.c#L34-L147) attaches imported DMA-BUFs to its device and maps their scatter-gather tables into the SMMU; `msm_comm_get_vidc_buffer` applies this path to submitted planes from both V4L2 OUTPUT and CAPTURE queues. Encoder OUTPUT QBUF cache handling cleans/invalidates the NV12 input, and CAPTURE DQBUF invalidates the returned H.264 bitstream in [`msm_vidc_common.c`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/media/platform/msm/vidc/msm_vidc_common.c#L5825-L5950). Thus heap ID 25 is source-compatible with both queue directions through this pinned VIDC SMMU path; actual allocation/import is still untested on the device.
- AGNOS builder [`base_setup.sh`](https://github.com/commaai/agnos-builder/blob/5b865b6cff9499fdf71ab6492de26ad0bd3ca536/userspace/base_setup.sh) adds `comma` to the `gpu` supplementary group. Its pinned [`boot.sh`](https://github.com/commaai/agnos-builder/blob/5b865b6cff9499fdf71ab6492de26ad0bd3ca536/userspace/root/usr/comma/boot.sh) assigns `/dev/ion` to group `gpu` and mode `0660`. The pinned ION [`miscdevice registration`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/staging/android/ion/ion.c#L2057-L2065) supplies no owner/mode override; pinned [`devtmpfs`](https://github.com/commaai/agnos-kernel-sdm845/blob/e88ac80cc893f8d1808be58affdfc8c638e6b898/drivers/base/devtmpfs.c#L90-L101) starts device nodes as root:root, so the intended final node is `root:gpu 0660`. The stock [`comma.service`](https://github.com/commaai/agnos-builder/blob/5b865b6cff9499fdf71ab6492de26ad0bd3ca536/userspace/root/usr/lib/systemd/system/comma.service) and staged sender unit both run as `comma`; the staged unit sets `NoNewPrivileges=true` but has no `PrivateDevices`, `DevicePolicy`, `DeviceAllow`, or `ProtectDevices` restriction. This source intends to permit the sender's `/dev/ion` open without an added grant. The existing explicit one-session proof now checks that exact node/mode/group and effective O_RDWR access before running its read-only V4L2 checks; only the subsequent bounded synthetic encode proves ION allocation and output. No preflight changes ownership or permissions. Runtime node setup, effective service groups, heap availability, and hardware mapping remain unverified.
- [`VisionIpcClient::recv`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/visionipc/visionipc_client.cc) returns a pointer into its reusable buffer ring. The current Python road adapter copies rows into owned bytes and discards the source fd. A future zero-copy path must retain the VisionIPC mapping until the encoder's input-done notification; a copy path must use a DMA-BUF export accepted by this driver's importer.
- The packet callback receives a pointer into the capture buffer, which is requeued immediately after the callback. Any producer must synchronously copy the access unit before returning. The upstream input-done callback is invoked only after the output buffer is dequeued. Output timestamps are copied from `timestamp_eof`; upstream asserts that the encoded timestamp matches the submitted camera timestamp.
- The upstream H.264 configuration explicitly requests **High profile and CABAC**, including for its live encoder. The helper requests Constrained Baseline/CAVLC and selects the minimum level for the exact output mode: Level 3.1 within its macroblock limits, or Level 3.2 only for the bench-measured 1344×760@20 road-primary mode. It reads controls back, then inspects the actual SPS profile, level and coded dimensions. It refuses incompatible bitstreams before publication; it never relabels an SPS.
- WebRTC registers both supported level IDs but binds a single exact profile per feed/m-line. Pion's default H.264 fuzzy binding can otherwise select a Level 3.1 payload for a Level 3.2 track when level asymmetry is enabled; the product track narrows the bind context and the loopback Pion test checks the actual remote RTP codec. UI and secondary profiles remain Level 3.1. The Android receive path requests Level 3.2 only when API-reported decoder capabilities include Baseline 3.2 and pins that named decoder to the attempt's Surface. This capability report and software test do not prove Gen5W playback; unavailable capability keeps the Level 3.1 offer, and a Level 3.2 source is rejected for it.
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
- The helper holds one input at a time, uses bounded ION DMA-BUF pools and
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
   pattern under the existing service identity. Verify USERPTR plus ION
   DMA-BUF import, input completion/lifetime, color conversion, Baseline/CAVLC SPS,
   actual IDR after startup/PLI, 20/5 FPS behavior, bounded stop, and no
   interference with the stock recorder. Until then, service activation and
   all hardware/performance claims remain blocked.

The user-reported AGNOS build, architecture, UID/GID, and device node are
inputs for future validation, not independently observed device evidence.
