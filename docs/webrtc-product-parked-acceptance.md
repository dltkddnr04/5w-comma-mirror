# Maintained WebRTC product: parked acceptance

This checklist is for a future signed product candidate after the local package
preflight passes. It is not a claim that any test below has run. Keep the vehicle
parked throughout; do not change OEM display policy or test moving operation.
Use synthetic media for software checks and avoid retaining cabin imagery.

## Before testing

- [ ] Record the candidate commit, APK SHA-256, previous installed APK SHA-256,
  launcher `mod.json` SHA-256, signing-certificate SHA-256, ABI and both version
  numbers in the release evidence binding.
- [ ] Run the local package preflight against the installed APK, candidate
  `CommaMirror.apk`, `comma.mirror.zip`, `comma.mirror-usb.zip`, HMG-API module
  directory, pinned signer and Android tools. Save only sanitized output.
- [ ] Confirm the comma sender has a separately reviewed, opt-in installer and
  rollback procedure. The current sender staging helper only builds a private
  staged tree; it does not install/register/enable a systemd service.
- [ ] Confirm the existing sender is healthy and capture its rollback state.
  Do not proceed if installation would replace files outside this project.

## Product identity and launch

- [ ] Install the NEMESIS Manager package over the existing viewer without
  uninstalling it. Confirm the existing package ID remains
  `io.github.dltkddnr04.commamirror`, launch activity remains
  `com.nemesis.viewer.MainActivity`, and saved address/port settings remain.
- [ ] Install/update the HMG-API launcher module through its normal review flow.
  Confirm exactly one **Comma Mirror** tile launches that activity directly and
  that removing the module removes only its tile.
- [ ] Confirm NEMESIS Manager still provides an independent launch route.

## Read-only media and session behavior

- [ ] Connect only to the explicitly configured trusted private sender. Confirm
  UI, Wide and Narrow arrive in turn over authenticated HTTPS/WebRTC when each
  is selected. The unselected cards must say they have no live preview.
- [ ] Confirm an invalid credential and an untrusted certificate are rejected;
  no frame is displayed and credentials do not appear in logs.
- [ ] Confirm Driver remains unavailable and no driver frame is sent without a
  separately approved policy. This release candidate has no Driver feed.
- [ ] Interrupt the network, sender and video source separately. Confirm stale
  content clears, the app reports the correct connection/feed state, and a
  recovered session displays only a fresh frame.
- [ ] Leave and return to the app. Confirm media resources close in the
  background and reconnect only through the saved trusted endpoint.
- [ ] Confirm UI frames preserve aspect ratio and no remote input is available.

## OEM priority, update and rollback

- [ ] While parked, verify that OEM rear-camera content preempts or covers the
  app as expected; record the result without attempting to override it.
- [ ] Verify an OEM warning remains visible and retains priority over the app.
- [ ] Exercise the documented sender update and rollback. Confirm the prior
  viewer can recover, its settings remain, and only project-owned files change.
- [ ] Remove the launcher module and app through their supported managers, then
  follow the sender rollback procedure. Confirm OEM files and unrelated
  services are untouched.

## Evidence receipts

Create receipts only from observed runs, then bind and hash them with
`scripts/check_webrtc_release_evidence.py`. Required result IDs are:

- `product-identity.json`: `run_product_web_rtc`, `launch_from_hmg_api`,
  `install_from_nemesis`.
- `software-acceptance.json`: `api19_native_load`,
  `authenticated_video_on_surface`, `invalid_bearer_denied`,
  `untrusted_certificate_denied`, `stale_hidden_and_reconnect`, `driver_denied`.
- `hardware-acceptance.json`: `parked_gen5w_video`,
  `parked_comma_four_capture`, `oem_rear_camera_priority`,
  `oem_warning_priority`, `performance_measurement`.
- `update-and-rollback.json`: `update_without_uninstall`,
  `connection_settings_preserved`, `sender_rollback`, `viewer_recovery`,
  `launcher_cleanup`.

The hardware receipt must identify a parked Gen5W and comma four test and state
the FPS, interval, throughput and latency method actually measured. Mark
unmeasurable values as unavailable. A software or emulator pass does not satisfy
the parked hardware receipt.
