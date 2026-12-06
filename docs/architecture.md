# Architecture and acceptance status

## Product path

The product runtime is WebRTC-only. The comma sender acquires the final
ZoomPilot UI through an opt-in renderer hook and can read the existing wide and
narrow VisionIPC sources without changing their producers. A persistent native
V4L2 H.264 backend feeds bounded CMIP access units into the authenticated
WebRTC publisher. The Gen5W app receives H.264 through the maintained JNI
receiver and renders to Android surfaces. Browser viewing uses authenticated
HTTPS signaling and WebRTC. The former JPEG/HTTP polling implementation and
its Android application/build are removed; no JPEG fallback is provided.

## Feed and privacy policy

The canonical IDs remain `[ui, wide, narrow, driver]`. Public product playback
supports UI, Wide Road, and Narrow Road. Driver is unavailable by default and
is not subscribed, encoded, or transmitted by the product viewer. The driver
source/DM research adapters are not a product path. No remote touch/input,
vehicle control, driving restriction, OEM warning, rear-camera priority, or
stock ZoomPilot recording behavior is changed.

UI capture is opt-in and copies owned RGBA bytes to a bounded local Unix
socket. Camera paths retain source format metadata and use bounded source and
encoder workers. The production encoder selection is explicit V4L2; libx264 is
only for synthetic test fixtures. Unavailable or incompatible formats fail
closed. Network signaling is authenticated HTTPS with enrolled trust and a
private interface/subnet allowlist. Development listeners remain loopback.

Systemd registration is manually approved and current-boot only. The sender
restarts a failed process within a bounded systemd start budget. The installer
targets `/run/systemd/system`, verifies `/run` is a single tmpfs mount and the
unit directory shares its filesystem, never remounts `/`, and does not write
`/etc`. An intact approved installation can be explicitly restored after a
reboot while preserving its private enrollment. The package has no persistent
boot hook, so automatic restoration after power loss remains unsupported. A
platform that does not satisfy the runtime-mount check is rejected.

## Verification versus target behavior

The repository includes synthetic H.264/browser/Android checks, Go concurrency
and transport tests, Python source/installer tests, API 19 compilation, and
fake-root transaction rehearsal. These tests establish software contracts and
synthetic rendering only. They do not prove camera capture, V4L2 negotiation,
encoder profile/SPS, recorder coexistence, installed UI hook loading, actual
Gen5W ABI/MediaCodec behavior, OEM display priority, or target install/update/
rollback.

The design goals remain primary 20 FPS, secondary 5 FPS, and end-to-end
latency at or below 100 ms. They are not measured performance claims. See
[validation gates](validation.md) and
[pinned source evidence](../zoompilot/ROAD_FEED.md).

## Long-term roadmap: distributed native rendering

Status: planned / deferred. This is a future architectural direction, not a
current preview acceptance criterion or an implementation claim. First complete
the existing preview's installation, service lifecycle, launcher integration
and parked hardware acceptance. Do not replace the current product path until
the alternative is validated.

Goal: transmit the sources that compose the screen rather than the rendered
screen itself. Keep inference, driver-monitoring decisions and vehicle control
on comma four; Gen5W is a visualization-only distributed display client.

- Separate video and telemetry transport: transmit the three original camera
  feeds (wide, narrow and driver) as encoded video and the state needed for
  rendering. Preserve source resolution and identity; do not capture or encode
  the composed UI in the replacement path.
- Use the matching ZoomPilot renderer as the reference implementation for
  road paths, lane lines, road boundaries, lead vehicles, HUD, alerts and
  driver-monitoring visualization. Share rendering logic, coordinate
  transformations, constants, shaders, fonts and graphic assets where
  practical. Version the canonical render-state contract and reference binding.
- Retain the four-pane layout, sharing decoded camera textures across the
  main and secondary views. Do not duplicate encoding, transport or decoding
  of the same camera stream. Prefer GPU texture sharing without CPU readback.
- Preserve camera frame IDs, capture timestamps, model input-frame identity
  and telemetry timestamps; define time alignment and bounded buffering.
  Decouple video, telemetry and UI rendering update rates.
- Automatically test pixel parity of road and driver-monitoring renders at
  identical resolution, frame inputs, state history and clock. Validate
  projection, geometry, colors and layout separately; explicitly quantify
  permitted GPU, antialiasing and font rasterization differences. Only after
  reference parity, implement adaptive rendering for arbitrary resolutions
  and aspect ratios.
- Independently recover video and telemetry after delay, loss or disconnect;
  never display stale state as current. Preserve existing privacy controls,
  OEM display priority and safety restrictions. Driver video requires
  explicit authorization.
- Compare with the existing mirroring baseline: video quality, end-to-end
  latency, CPU/GPU/RAM, network throughput, thermal and power consumption,
  hardware encoder/decoder occupancy, and coexistence with stock recording
  and inference. Validate actual Gen5W graphics and simultaneous decoding
  capacity on hardware.
- After the replacement passes these acceptance criteria, remove obsolete
  screen-capture, composition, mirroring protocol, dependencies and tests.
  Preserve the local ZoomPilot UI and native Sender management panel.

The target is on-road and driver-monitoring visualization parity, not a claim
of generic remote access to all ZoomPilot screens. Remote input is outside
this rendering migration and does not alter the existing safety boundary.
