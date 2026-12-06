# Development roadmap

This document records planned work, not current implementation or verified
capabilities. See [architecture](architecture.md) for the current design and
[validation](validation.md) for acceptance criteria. Move implemented and
validated architectural changes into the architecture document.

## Near term: stabilize the WebRTC preview

- Complete clean-install and parked hardware acceptance on comma four and Gen5W.
- Complete single-command sender installation, service startup and persistent
  boot restoration, preserving the existing platform and safety boundaries.
- Improve network reconnection and DHCP rebinding, discovery, and enrollment.
- Resolve OEM launcher visibility and integrate its installation package.
- Validate the native MICI settings panel, actual H.264 encoding and playback,
  concurrent encoder/decoder capacity, recorder coexistence and performance.
- Complete supported multi-feed playback and driver-monitoring visualization,
  subject to measured capacity and explicit driver-video authorization.
- Remove obsolete production and diagnostic code once replacement coverage is established.

## Medium term: beta readiness

- Resolve remaining preview acceptance gaps and verify recovery and removal on hardware.
- Defer cross-version migration until the formal beta stage.
- Reassess the scope of additional features against hardware capability and
  the existing vehicle safety boundaries before implementation.

## Long term: distributed native rendering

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
