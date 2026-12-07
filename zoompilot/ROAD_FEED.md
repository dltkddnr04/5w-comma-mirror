# ZoomPilot source adapter evidence

All source references in this document are pinned to
[`62258a0d7ca1cbcf2267013bf2f77319fddb3ba0`](https://github.com/zoompilot/zoompilot/commit/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0).
The raw UI source has an opt-in hook through `capture_hook.py` and a private
local `AF_UNIX` receiver. The sender's manual activation marker selects only
the fixed private `ui.sock`; the marker is read once when the UI process imports
the hook. Without the marker, this project's capture hook does nothing. There
is no JPEG capture branch or HTTP publisher in this repository. The optional
sender installer checks for the exact pinned hook and owns only its exact
renderer patch and helper files. Creating or removing the marker takes effect
when the UI process next imports the hook. None of these facts prove target
activation or hardware operation.

## Feed mapping and selected road source

| Canonical feed | ZoomPilot source | Adapter state |
| --- | --- | --- |
| `ui` | Final Raylib CPU framebuffer | Opt-in renderer hook, owned RGBA snapshot, bounded local `AF_UNIX` receiver and installer helper packaging are implemented; no capture occurs until explicitly approved. |
| `wide` | `camerad` / `VISION_STREAM_WIDE_ROAD` (VisionIPC stream 2); conditional `livestreamWideRoadEncodeData` H.264 | Raw NV12 and passive H.264 adapters can be selected explicitly by `feed_coordinator.py`; target binding, reader budget, and H.264 publisher availability are untested. |
| `narrow` | `camerad` / `VISION_STREAM_NARROW_ROAD` (VisionIPC stream 0); conditional `livestreamNarrowRoadEncodeData` H.264 | Same as `wide`. |
| `driver` | `camerad` / `VISION_STREAM_CABIN` (stream 1), joined to `driverStateV2` by `frameId` | Consent-gated owned-frame/model adapter and lazy pinned API readers implemented in `driver_source.py`; physical VisionIPC unsubscribe remains gated. No overlay is emitted. |

The upstream [`modeld.py`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/modeld/modeld.py#L252-L277)
uses conflated `VisionIpcClient` readers for the wide and narrow streams.
[`visionipc.py`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/visionipc.py#L1-L9)
maps narrow road to stream 0, cabin to 1, and wide road to 2. The exact pinned
[`visionipc_py.cc`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/visionipc/visionipc_py.cc)
binding exposes `VisionBuf.data` as a memoryview and exposes width, height,
stride and UV offset; it does **not** expose `VisionBuf.len`. It also exposes
`VisionIpcClient.frame_id`, `timestamp_sof`, `timestamp_eof`, and `valid`.
The adapter copies the shared ring-buffer view into owned bytes before
returning it and validates the exported byte count and NV12 planes.

`camerad` SOF/EOF values use `CLOCK_BOOTTIME` nanoseconds. The pinned
[`camera pipeline`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/camerad/cameras/spectra.cc)
computes processing age with `nanos_since_boot() - timestamp_eof`; the pinned
VisionIPC binding carries these timestamps from the publisher. The adapter
compares source age only against the same BOOTTIME clock domain. In contrast,
the pinned Cereal [`messaging.new_message`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/messaging/__init__.py)
sets `logMonoTime` using Python `time.monotonic()`. Driver model freshness is
therefore checked in MONOTONIC separately; camera and model timestamps are
never subtracted across domains. The DriverStateV2 `frameId` is the only join
key. The adapter retains upstream-native orientation and does not infer rotation. NV12 stride,
UV offset, image orientation, reader-slot headroom, and frame freshness must
still be confirmed on comma four.

## H.264 preference and availability

The standard road encoder is configured as `FULL_HEVC` on device in
[`loggerd.h`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/loggerd/loggerd.h#L18-L20).
ZoomPilot's H.264 topics are a separate live-stream path:

| Upstream topic | Source |
| --- | --- |
| `livestreamWideRoadEncodeData` | `wideRoad` |
| `livestreamNarrowRoadEncodeData` | `road` |
| `livestreamCabinEncodeData` | `driver` |

The mapping and concatenation of codec header plus encoded data are in
[`video.py`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/webrtc/device/video.py#L33-L72).
`loggerd.h` marks those outputs `QCAMERA_H264` and `is_live=true`, while
[`process_config.py`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/manager/process_config.py#L70-L74)
gates the live process on `IsLiveStreaming`. The existing WebRTC track also
writes `LivestreamRequestKeyframe` through Params. M2 does not change that
Param, start that process, call its keyframe API, or expose its endpoint. Since
the publisher is conditional, a missing packet is reported unavailable. The
reader validates frame IDs/timestamps, owns and bounds header/data bytes, and
waits for codec config plus IDR after startup, discontinuity, stale data,
malformed input, or receive failure. It does not drop arbitrary P frames. The
raw VisionIPC source is a distinct input, not a JPEG fallback. This does not
claim that AGNOS VisionIPC or the live H.264 publisher is present or working on
a physical device.

## Driver feed and privacy limits

The pinned [`dmonitoringmodeld.py`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/modeld/dmonitoringmodeld.py#L140-L160)
passes the cabin VisionIPC client's frame ID and SOF timestamp to the model
packet. [`log.capnp`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/log.capnp#L2134-L2158)
defines `DriverStateV2.frameId`, face position/orientation, eye probabilities,
and sunglasses probability. The adapter accepts model data only when the
frame ID matches and timestamps are fresh. It does not run
`CabinCameraDialog`: that dialog changes Params, alerts, and timeout state in
[`cabin_camera_dialog.py`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/ui/mici/onroad/cabin_camera_dialog.py#L42-L59).

The pinned `CameraView` mirrors the cabin NV12 pixels only at draw time. The
read-only source adapter preserves the unmirrored VisionIPC bytes and reports
that payload orientation explicitly; any viewer that chooses a mirrored
presentation must apply that transform itself. The existing Mici preview's
1.5 camera scale, crop, and approximate model-to-display coordinate mapping do
not prove that coordinates align with a separately presented raw stream.
The adapter therefore reports `overlay_supported=False`; no face box, eye,
DMoji, or warning overlay is drawn. Driver source acquisition is default-deny
until an explicit consent grant. Revoke purges pending samples and stops reads.
The pinned UI notes that destroying a VisionIPC client does not reclaim its
msgq reader slot; process-level teardown/reacquisition cannot be claimed until
the AGNOS behavior and reader budget are measured. A process restart remains a
hardware acceptance item for physical detach.

## Evidence classification

**Verified from the pinned source:** stream IDs, upstream raw NV12 client
construction, Cereal feed/topic names, raw VisionBuf metadata lifetime,
CLOCK_BOOTTIME camera timestamps, MONOTONIC Cereal publication timestamps,
standard-device HEVC versus conditional live H.264 topics, and read-only DM
model fields/frame IDs.

**Implemented and software-tested:** owned buffer copies, canonical road feed
mapping, passive H.264 sequence/config/IDR recovery, malformed/stale input
rejection, consent/default-deny/revoke state, frame-ID-only DM join, UI RGBA
local IPC send/receive and socket lifecycle, plus bounded latest-frame
handoff. The opt-in hook-to-receiver integration test uses a synthetic RGBA
frame and a temporary local socket; it does not run the ZoomPilot UI process.
Activation-marker parsing, exact pinned-hook preflight, and fake service
activation/deactivation preserve the marker-to-fixed-socket contract in
software tests only.

**Not verified on hardware:** camera streams currently published by AGNOS,
additional reader-slot headroom, Python binding installation, source orientation,
camera/DM timing under load, installed hook activation,
real display content, H.264 availability, hardware encoder/decoder, FPS,
latency, and whether restarting the target UI process safely reimports the
hook on the installed AGNOS build.
