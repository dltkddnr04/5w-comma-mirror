# Acceptance gates

## Software Acceptance

Review the GitHub Actions run for the tested commit. The workflow runs Python syntax, unit, protocol and installer checks, builds the APK with the Android SDK and runs Android API lint. It verifies the APK signature for Android API 19, verifies both ZIP layouts and uploads their checksums. The emulator check uses the actual HTTP sender with a synthetic JPEG to test visible frames, stale-frame removal and recovery.

Preview APKs are debug signed. For a distributable upgrade path, sign builds with a stable project key and verify uninstall/reinstall behavior. A tagged build creates a GitHub prerelease.

## Hardware Acceptance

Perform these checks while parked on the specific Gen5W firmware and comma four build. Record the AGNOS release, ZoomPilot SHA, NEMESIS version, Android API level, firmware ID and advertised codec profiles.

- Confirm the stock AP permits receiver-to-sender traffic. Test discovery, manual addressing and recovery after an IP change.
- Install, launch and uninstall through NEMESIS Manager. Confirm backing out returns to stock UI.
- Compare the original and receiver display side by side through settings, pop-ups and display sleep. Verify bounds, pixel orientation and aspect ratio.
- Interrupt Wi-Fi, stop capture and stop the sender separately. Check that the latest visible frame clears and recovery does not reuse a cached frame.
- Measure receive/render FPS, bandwidth and CPU/GPU, temperature and UI frame time with and without capture. Use a high-speed camera encompassing both screens or an equivalent calibrated procedure for end-to-end latency. Record median and tail latency.
- The initial capture cap is 5 FPS to constrain copy and encode load ahead of these measurements. Raising it toward the 30 FPS target requires comparing UI timing and thermals on the target device.
- Demonstrate stock rear camera and OEM alerts preempt the app, and that the firmware's motion restrictions remain in force. The manual park confirmation is a user acknowledgement.
- Remove the sender and confirm exact restoration of the original capture file and normal ZoomPilot startup.

Hardware Acceptance is pending physical testing.
