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

Planned architectural changes are tracked in the [development roadmap](roadmap.md), not as part of the current product design.
