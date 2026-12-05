# ADR 0003: read-only ZoomPilot source adapters

- Status: superseded by the WebRTC-only sender/receiver integration; target hardware acceptance remains open
- Date: 2026-12-03
- Pinned ZoomPilot source: [`62258a0d7ca1cbcf2267013bf2f77319fddb3ba0`](https://github.com/zoompilot/zoompilot/commit/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0)

## Decision

**Current implementation note (2026-12-05):** The UI/raw road source path is
now wired to the native V4L2/WebRTC sender and maintained Android JNI product
viewer. The earlier statement below that the adapters are disconnected is
historical. Driver remains unavailable in the product. The old JPEG sender,
polling viewer, and fallback path have been removed. Software and synthetic
playback checks do not prove the target V4L2 profile, recorder coexistence,
actual UI capture, Gen5W codec support, performance, or OEM priority.

Keep the four canonical feed IDs `[ui, wide, narrow, driver]`. Add independent,
read-only source adapters:

1. Capture UI pixels as owned RGBA bytes and hand them to a background local
   `AF_UNIX` worker using the typed, versioned M1 IPC record. The renderer API
   has no encoder, network socket, retry wait, or remote control operation.
2. Passively subscribe to existing `wide` / `narrow` H.264 Cereal topics when
   an independent publisher is already active. Require source config plus IDR
   after startup, frame loss, or error. Also provide the existing raw NV12
   `camerad` VisionIPC sources as an independent input. Do not activate an
   H.264 publisher, toggle Params, or request keyframes.
3. Expose a consent-gated driver source over the pinned cabin VisionIPC and
   read-only `DriverStateV2` bindings. Preserve the cabin buffer layout and
   pair model data to camera only by matching `frameId`. Keep overlay
   generation disabled until the actual crop/orientation/coordinate transform
   is proven.

Carry clock domains explicitly in M1 IPC v2. UI capture uses
`MONOTONIC_NS`; VisionIPC camera timestamps use `BOOTTIME_NS`; Cereal's
`DriverStateV2` `logMonoTime` uses `MONOTONIC_NS`. Freshness checks compare
timestamps only to their matching local clock. Camera/model association uses
`frameId`, never cross-domain timestamp subtraction.

The new sources are not connected to the existing JPEG preview service, a
sender, a WebRTC server/client, or an Android decoder in this stage. They add no
JPEG fallback. The existing preview pipeline remains a separate legacy path
until a later transport migration.

## H.264 source decision

The fixed source configures ordinary device road encoding as `FULL_HEVC`.
ZoomPilot also publishes H.264 `livestreamWideRoadEncodeData`,
`livestreamNarrowRoadEncodeData`, and `livestreamCabinEncodeData`, but these are
`is_live` streams. The live process is gated by `IsLiveStreaming`; the existing
WebRTC track writes `LivestreamRequestKeyframe`. No adapter toggles that Param,
starts the live process, requests keyframes, or exposes existing `webrtcd`.
No always-available H.264 publisher is established. `H264CerealSource` only
subscribes to those topics and reports unavailable while no frames arrive;
`VisionIpcRoadSource` supplies the separate raw NV12 input. The software
coordinator requires an explicit H.264 or NV12 selection; it does not probe,
start, or silently switch publishers on a device. No additional encoder
session is started.

## Driver privacy and lifecycle

Driver is default-deny. Readers are not acquired or polled without explicit
consent. Revoke clears any pending frame and prevents subsequent polling and
delivery. Driver data never changes Params, alerts, timeouts, `selfdriveState`,
monitoring state, or warning behavior. The existing `CabinCameraDialog` is not
used. No driver overlay is emitted: frame ID can associate a model result with
a camera capture, but the existing Mici transform is not proven for the new
raw presentation.

The pinned UI warns that destroying a VisionIPC client does not reclaim its
msgq reader slot. Road and cabin adapters retain one client per feed for the
process lifetime, stop reading at zero demand, and reuse the same client. The
driver Cereal subscription is dropped at zero demand/revoke, while physical
VisionIPC detach requires process restart. Reader-slot headroom and this
lifecycle remain hardware gates. Adapters fail closed if a source binding is
missing, stale, malformed, or outside its byte/freshness limits.

## Consequences

- Camera input is sourced from actual upstream VisionIPC, not synthetic or
  client-reconstructed imagery.
- UI and road buffers are copied before leaving their borrowed lifetimes.
- Road and driver adapters bind lazily to the pinned API and can be tested with
  injected bindings, but have not been exercised against comma four.
- The opt-in UI IPC producer, receiver, and hardware-independent
  `FeedCoordinator` are connected and software-tested. A real encoder,
  transport, decoder, and display integration are still absent, so no frame
  reaches an end-user viewer through this path.
- Target FPS, 50 ms pacing, hardware encoding/decoding, and 100 ms latency are
  not claimed as achieved.
- The canonical M1 captured-frame record currently lacks NV12 stride/format
  fields; road/driver adapters retain those in source-specific records until a
  versioned encoded-input contract is approved and implemented.

## Evidence

See [`ZoomPilot source adapter evidence`](../../zoompilot/ROAD_FEED.md) for
file-level links and the separation of pinned-source facts, local test results,
and unverified hardware claims.
