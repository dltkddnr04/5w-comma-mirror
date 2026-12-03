# Acceptance gates

## Software Acceptance

Review the GitHub Actions run for the tested commit. The workflow runs Python syntax, unit, protocol and installer checks, builds the APK with the Android SDK and runs Android API lint. It verifies the APK signature for Android API 19, verifies both ZIP layouts and uploads their checksums. The emulator check uses the actual HTTP sender with a synthetic JPEG to test visible frames, stale-frame removal and recovery.

Distribution APKs use the pinned project certificate. CI verifies API 19 and v1 signatures before packaging. A tagged build creates a GitHub prerelease. The first project-signed build may require uninstalling the build-generated-key v0.1.0-preview.1 APK. See [signing and recovery](signing.md).

## Hardware Acceptance

Perform these checks while parked on the specific Gen5W firmware and comma four build. Record the AGNOS release, ZoomPilot SHA, NEMESIS version, Android API level, firmware ID and advertised codec profiles.

- Confirm the stock AP permits receiver-to-sender traffic. Test discovery, manual addressing and recovery after an IP change.
- On supported AGNOS, run the packaged installer and verify sender startup, the reported Wi-Fi address and publisher credential continuity after a repeated install. Reboot while parked and verify the service and capture are available without running setup again.
- Install, launch and uninstall through NEMESIS Manager. Confirm backing out returns to stock UI.
- Compare the original and receiver display side by side through settings, pop-ups and display sleep. Verify bounds, pixel orientation and aspect ratio.
- Interrupt Wi-Fi, stop capture and stop the sender separately. Check that the latest visible frame clears and recovery does not reuse a cached frame.
- Measure capture, receive and display FPS independently on the stock AP. Compare the sustained display rate with the 20 FPS target. Record median and tail capture intervals against the 50 ms cadence target. Under encoder or network load, verify that the newest frame replaces older pending work and that recovery produces no catch-up burst.
- Use a high-speed camera encompassing both screens or an equivalent calibrated procedure to compare end-to-end latency with the 100 ms target. Record median and tail latency along with the test conditions.
- Compare CPU and GPU utilization, framebuffer memory traffic where measurable, network throughput, temperature, inference cadence and UI frame time with mirroring disabled and enabled. Verify that ZoomPilot's existing inference and rendering cadence is preserved.
- In the multiview development build, verify that a primary UI subscription requests 20 FPS, a secondary UI subscription requests 5 FPS and the capture counter stops advancing after the final UI subscription expires. Record 20 FPS as an achieved result only after a sustained test on the target hardware.
- Demonstrate stock rear camera and OEM alerts preempt the app, and that the firmware's motion restrictions remain in force.
- Run the packaged uninstaller and confirm the service stays disabled after reboot, managed credentials are removed, the renderer bytes and ownership are restored, and ZoomPilot starts normally.

Hardware Acceptance is pending physical testing.

## M2 source-adapter software checks

Run `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s zoompilot/tests -v`
for UI raw-frame IPC, road VisionIPC mapping/layout/ownership, passive H.264
topic mapping/config/IDR recovery, and driver consent, freshness and frame-ID
alignment. Run
`PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_media_contract -v`
for M1 canonical feed and encoded-unit contracts. These tests use synthetic
screen objects and injected source bindings. They do not emulate a loaded
ZoomPilot UI process, AGNOS VisionIPC, camera contents, H.264 encoder, real
driver model, or a display. H.264 tests use fabricated Cereal messages and do
not establish that conditional live-stream topics are publishing. The source
coordinator selects adapters in software, but no real encoder, sender, WebRTC
peer, decoder, or end-user viewer is integrated in this stage.

Before enabling adapters on hardware, while parked and without changing
ZoomPilot Params or process configuration, record the observed `camerad`
VisionIPC streams, reader slots before/after one source lease, per-frame
`frameId`/SOF/EOF, monotonic age, NV12 dimensions/stride/UV offset, UI
framebuffer shape/orientation, and driver model frame-ID match rate. Revoke
driver consent and confirm no subsequent `recv`, pending sample, or IPC
delivery; physical VisionIPC detach may require restarting the UI process
because the pinned source warns that destroying a client does not reclaim its
reader slot. Check whether the separate live H.264 topics already publish,
their SPS/PPS and IDR behavior, frame IDs/timestamps/flags, and recorder
coexistence without changing Params, process configuration, or keyframe state.
Do not report camera capture, H.264 availability, DM overlays, source FPS, or
latency as hardware verified until that gate passes.

## Investigating a blank frame

Run `sudo ./comma/status.sh` from the sender bundle and inspect the dedicated service journal. Compare the browser viewer and `/v1/status` on the same Wi-Fi, then open **Info** in the Android viewer. A ready service only proves the transport started. An increasing hook call count confirms the patched renderer loaded. When viewer interest is active, compare capture, encode and publisher counters in that order. A valid LAN JPEG with a blank Android surface points to the receiver path. Exercise the flow after reboot to confirm the running renderer imported the current hook. Fixture images in CI verify transport and rendering. Actual ZoomPilot video remains a separate hardware check.

## Next-generation software and hardware gates

M2 has source-adapter tests only. They do not verify a rendered four-feed
layout, primary selection, feed switching, WebRTC, or a Gen5W display. Before
M3 transport work, confirm the M2 source boundaries and ownership contracts;
keep conditional H.264 availability and raw VisionIPC as separate candidate
inputs, and do not discard arbitrary H.264 P-frames to produce a secondary
rate. Driver must remain unavailable until an explicit grant and must not gain
an overlay until pixel-coordinate alignment is proven.

On the parked target, record active VisionIPC and conditional H.264 sources,
per-frame age and drops, and available reader slots without enabling existing
streaming or changing Params. A separate later codec gate must confirm comma
encoder format/stride/session budget and recorder coexistence, plus Gen5W
MediaCodec profiles and concurrent Surface decoding. Record camera, logger
and inference rates with and without mirroring. Use a high-speed camera or
synchronized clock setup for end-to-end latency; the 20/5/5/5 FPS and 100 ms
figures are acceptance targets.

## Local WebRTC migration gates

| Gate | Current evidence | Required before cutover |
|---|---|---|
| Source and encoder | Host source contract tests, synthetic H.264 RTP | Real UI capture → encoder → broker and each camera's supported H.264 profile; confirm timestamp continuity, IDR recovery, and no recording resource contention |
| Viewers | Embedded loopback development browser shell | Browser decoding and rendered frames; API 19 native build, verified Gen5W ABI, MediaCodec Surface lifecycle and OEM display priority |
| Deployment integration | Existing installer's status probe targets the detected private address and accepts bounded status JSON above 1 KiB | Authorized LAN signaling and consent, live directed discovery, launcher registration, boot/rebind and installation/rollback on target |
| Performance | Linux sampler tested with synthetic procfs | Paired preview and WebRTC runs with the same sources, display workload and client count; physical timing for capture-to-display latency |
| Release candidate | Local source and tests | Verified WebRTC cutover, signed target builds, install archives, checksums and hardware acceptance |

On an authorized Linux test host, use
`python3 scripts/measure_resources.py --pid PID --interface wlan0 --samples 30 --interval 1`
under matching idle and active workloads. Compare process CPU time, RSS and interface byte
deltas. The interface counts include unrelated traffic. Capture/render rates and
cross-device latency require separate instrumentation; the sampler uses one host's
monotonic clock and cannot provide end-to-end latency. The targets remain 20 FPS primary,
5 FPS secondary and under 100 ms end to end.

The existing preview remains the installation path until WebRTC cutover is verified.
The loopback viewer and synthetic RTP evidence do not establish release eligibility.

### Supervised sender acceptance

From the repository root, run `bash scripts/webrtc_sender_smoke.sh` on a
host with Go, Python, FFmpeg/libx264, Node and Chrome. The test starts the
same supervisor with explicit synthetic input, uses the loopback CMIP
publisher, and requires a presented UI frame in Chrome. It does not use
the Annex-B HTTP fixture route. Driver video remains disallowed at the
integration publisher.

Before treating the V4L2 encoder as a target backend, validate the
capture-hook socket ownership and negotiated RGBA size/stride on the target,
then run the synthetic encoder capability probe. Separately measure
end-to-end resource use with normal recordings and ZoomPilot running.
An encoder-list entry or one successfully encoded frame establishes
neither sustained 20 FPS nor safe coexistence. Verify passive camera
sources independently and keep unavailable profiles unavailable rather
than altering their encoder or discarding reference frames.
