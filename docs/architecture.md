# Architecture status

## Current release path

The previously released preview is a single-feed JPEG pull system. Its
ZoomPilot renderer hook copies the final CPU framebuffer while the old sender
reports viewer interest, then a worker encodes and publishes JPEG over
loopback HTTP. The Gen5W/browser clients consume that JPEG endpoint. This is
legacy preview behavior; it is not the next-generation media path or a JPEG
fallback for the new adapters. Its documented capture limit is 5 FPS.

## M2 read-only sources

The source-adapter stage keeps the canonical registry `[ui, wide, narrow,
driver]` and provides separate inputs:

- `ui`: owned raw RGBA bytes copied from the final `rl.cpu.screen()` buffer and
  emitted by a worker through typed local `AF_UNIX` IPC. The pinned optional
  capture hook and private receiver are connected behind the explicit
  `ZOOMPILOT_RAW_UI_IPC=1` opt-in; the legacy JPEG path remains the default.
  No encoding or IP networking runs in the renderer callback. No hook is
  installed or enabled on a device.
- `wide` / `narrow`: a passive reader for already-published H.264
  `livestream*EncodeData` topics, plus an independent raw NV12 `camerad`
  VisionIPC source. The H.264 reader does not start the conditional live
  publisher; absent packets are reported unavailable. A source selector is
  provided by the hardware-independent `FeedCoordinator`, with H.264 versus
  NV12 chosen explicitly rather than discovered automatically. Raw frames are copied from borrowed shared buffers, and
  H.264 waits for codec config plus IDR after loss. Buffer orientation, reader
  capacity and live-topic availability still require device validation.
- `driver`: consent-gated cabin and read-only `DriverStateV2` data. Samples
  join by frame ID and expire using their own timestamp clock domains. No
  overlay is emitted because coordinate alignment is unproven; the cabin
  dialog and its state changes are not reused. Consent is an adapter-level
  grant only; no user consent UI or delivery path is integrated yet.

Ordinary device road encoding is HEVC. Separate H.264 `livestream*EncodeData`
topics are conditional on ZoomPilot's existing live-stream process. The
adapters may read those topics only if another actor already publishes them;
they do not change `IsLiveStreaming`, start `webrtcd`, request keyframes, or
alter existing stream sessions. No source selection or existing stream state
has been hardware-verified. See [ADR 0003](adr/0003-read-only-source-adapters.md)
and [pinned source evidence](../zoompilot/ROAD_FEED.md).

## Not connected yet

M2 source adapters and the hardware-independent `FeedCoordinator` are not
connected to a real encoder, sender, WebRTC server/client, Android decoder,
browser renderer, or Gen5W display. The coordinator fails closed when asked to
use an unavailable encoding/transport backend.
The new path does not add JPEG or MJPEG fallback. Source adapters are software
tested with synthetic bindings only; they are not evidence that real camera or
driver frames are being captured on comma four.

The target policy remains 20 FPS for the primary feed, 5 FPS for each
secondary feed, 50 ms primary pacing, and end-to-end latency at or below
100 ms. These are acceptance goals, not achieved measurements. Hardware
encoding/decoding, reader-slot headroom, CPU/GPU use, memory bandwidth,
recording coexistence, actual Gen5W decode support, and latency all remain
unverified.
