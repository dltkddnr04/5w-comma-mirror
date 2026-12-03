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

## Investigating a blank frame

Run `sudo ./comma/status.sh` from the sender bundle and inspect the dedicated service journal. Compare the browser viewer and `/v1/status` on the same Wi-Fi, then open **Info** in the Android viewer. A ready service only proves the transport started. An increasing hook call count confirms the patched renderer loaded. When viewer interest is active, compare capture, encode and publisher counters in that order. A valid LAN JPEG with a blank Android surface points to the receiver path. Exercise the flow after reboot to confirm the running renderer imported the current hook. Fixture images in CI verify transport and rendering. Actual ZoomPilot video remains a separate hardware check.

## Next-generation software and hardware gates

The development tests use three distinct synthetic sources and a private driver placeholder. Check all four primary selections, canonical ordering, and frame bounds in the actual rendered output. Run a separate, access-controlled four-source test once a driver producer and privacy policy are implemented. Verify capture-age reporting using the co-located sender clock. Client-side measurements on unsynchronized clocks cannot establish one-way end-to-end latency.

On the parked target, record active VisionIPC streams, requested versus observed per-feed FPS, frame age and drops. If evaluating a hardware codec, confirm the codec name and successful concurrent Surface decoding on each supported Gen5W firmware. Record camera, logger and inference rates with and without mirroring. Use a high-speed camera or synchronized clock setup for end-to-end latency; the 20/5/5/5 FPS and 100 ms figures are acceptance targets.
