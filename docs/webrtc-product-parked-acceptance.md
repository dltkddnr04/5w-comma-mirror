# Maintained WebRTC product: parked acceptance

This checklist is for a future signed product candidate after the local package
preflight passes. It is not a claim that any test below has run. Keep the vehicle
parked throughout; do not change OEM display policy or test moving operation.
Use synthetic media for software checks and avoid retaining cabin imagery.

## Before testing

- [ ] Record the candidate commit, APK SHA-256, previous signed APK reference SHA-256,
  launcher `mod.json` SHA-256, signing-certificate SHA-256, ABI and both version
  numbers in the release evidence binding.
- [ ] Run the local package preflight against the installed APK, candidate
  `CommaMirror.apk`, `comma.mirror.zip`, `comma.mirror-usb.zip`, HMG-API module
  directory, pinned signer and Android tools. The previous APK is a bound
  signer/version reference; it is not evidence that this preview updates an
  installed viewer. Save only sanitized output.
- [ ] Confirm the comma sender has a separately reviewed, opt-in installer and
  rollback procedure. The current sender staging helper only builds a private
  staged tree; it does not install/register/enable a systemd service.
- [ ] Confirm the existing sender is healthy and capture its rollback state.
  Do not proceed if installation would replace files outside this project.

## Product identity and launch

- [ ] On a clean target with no Comma Mirror viewer installed, install this
  preview through NEMESIS. Confirm the existing package ID remains
  `io.github.dltkddnr04.commamirror`, launch activity remains
  `com.nemesis.viewer.MainActivity`, and configure the trusted sender explicitly.
- [ ] On the clean comma four target, install the matching Sender package using
  its approved plan and explicit activation flow. Confirm no existing stock or
  unrelated service is replaced.
- [ ] Separately attempt an unapproved install/update against a target with an
  existing Comma Mirror installation. It must be rejected before mutation;
  record that the original installed bytes and settings remain unchanged. This
  is a rejection check, not an update or settings-migration claim.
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

## OEM priority, reboot recovery and rollback

- [ ] While parked, verify that OEM rear-camera content preempts or covers the
  app as expected; record the result without attempting to override it.
- [ ] Verify an OEM warning remains visible and retains priority over the app.
- [ ] Reboot after explicit Sender approval. Confirm only the approved service
  is restored, the Sender's private enrollment/settings remain intact, and a
  fresh viewer frame returns. Keep secrets out of the receipt.
- [ ] Force a fresh Sender install failure and exercise rollback. Confirm the
  target returns to its pre-install state and no stock or unrelated files change.
- [ ] Remove the fresh Sender installation and viewer through their supported
  paths. Confirm only project-owned files are removed and recovery can reinstall
  the viewer through the supported clean-install path.
- [ ] Remove the launcher module and app through their supported managers, then
  follow the sender rollback procedure. Confirm OEM files and unrelated
  services are untouched.

## Evidence receipts

Create receipts only from observed runs, then bind and hash them with
`scripts/check_webrtc_release_evidence.py`. Required result IDs are:

- `product-identity.json`: `run_product_web_rtc`, `launch_from_hmg_api`,
  `clean_install_gen5w_from_nemesis`, `clean_install_sender_on_comma_four`.
- `software-acceptance.json`: `api19_native_load`,
  `authenticated_video_on_surface`, `invalid_bearer_denied`,
  `untrusted_certificate_denied`, `stale_hidden_and_reconnect`, `driver_denied`.
- `hardware-acceptance.json`: `parked_gen5w_video`,
  `parked_comma_four_capture`, `oem_rear_camera_priority`,
  `oem_warning_priority`, `performance_measurement`. The exact preview.2 also
  requires `parked_four_feed_playback`, `fps_and_end_to_end_latency`,
  `recording_and_inference_coexistence`, `resource_usage_measurement`,
  and `parked_remote_input_safety`.
- For this exact, not-yet-published `0.2.0-preview.2` / version-code `7` candidate,
  `update-and-rollback.json`: `unapproved_upgrade_rejected`,
  `original_settings_preserved_on_reject`, `sender_reboot_recovery`,
  `sender_reboot_auto_start`, `sender_service_failure_recovery`,
  `dhcp_wifi_recovery`, `fresh_install_failure_rollback`, `fresh_install_removal`, `viewer_recovery`,
  `launcher_cleanup`.

This candidate matrix deliberately does not claim in-place update or migration.
The already published `0.2.0-preview.1` signed APK is a lower-version
reference in the evidence binding for signer/version continuity. It is not an
update test. Every other release version, including future previews unless
separately reviewed, retains the formal update gate: `update_without_uninstall`
and `connection_settings_preserved` remain required.

The hardware receipt must identify a parked Gen5W and comma four test and state
the FPS, interval, throughput and latency method actually measured. Mark
unmeasurable values as unavailable. A software or emulator pass does not satisfy
the parked hardware receipt.

Manual Sender restoration does not satisfy unattended boot autostart.
The FPS/latency receipt must show an actual 20 FPS primary, 5 FPS secondary
profiles and end-to-end latency at or below 100 ms, not just a target.
