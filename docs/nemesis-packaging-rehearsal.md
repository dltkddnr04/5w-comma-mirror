# Local NEMESIS packaging rehearsal

Run the synthetic, offline packaging rehearsal with:

```sh
python3 -m unittest tests.test_nemesis_packaging_rehearsal -v
```

The tests create a fabricated APK and NEMESIS Manager/USB archives under a
temporary directory, verify the exact nested archive layout and SHA-256 file,
then remove the temporary tree. They generate disposable OpenSSL test
certificates; private test keys are deleted with the temporary directory and
are never APK or release signing keys. Android SDK signing tools are not
available in the local environment, so `apksigner`, `aapt2`, and
`apkanalyzer` results are simulated in the release-gate tests. The production
preflight code is exercised with the temporary test certificate as an
isolated test pin; a different temporary certificate is rejected. No
production signer is accepted by this rehearsal.

Covered negative cases include a tampered inner Manager descriptor, an ABI
mismatch, a lower NEMESIS package version, and a candidate signed by a
different temporary certificate. Synthetic APK metadata and tool responses
are not evidence of an Android build, cryptographic APK signature, NEMESIS
installation, or device compatibility. Results are test-only and never
release-grade.

## Parked hardware handoff checklist

- [ ] Capture static Gen5W Android API level and ABI from an operator-provided
  non-secret export; compare against the exact candidate ABI and API floor.
- [ ] Capture static comma four AGNOS release, architecture, init system,
  service account, ZoomPilot root, Python executable, and encoder capability.
- [ ] Review each item as observed, missing, or conflicting. Do not infer a
  service layout or encoder from a software fixture.
- [ ] Only after a separately authorized parked test, use real signed
  candidate artifacts and the pinned production certificate with the full
  Android toolchain preflight. Confirm NEMESIS Manager update in place,
  launcher identity, settings retention, OEM warning/rear-camera priority,
  and rollback.
- [ ] Keep hardware acceptance open until those observations are recorded.

This checklist is read-only guidance. The rehearsal does not contact a device,
install an archive, start a service, or alter OEM behavior.

## Inputs for a real signed parked test

The current WebRTC Actions lanes deliberately produce unsigned artifacts. A
future signed parked candidate needs all of the following before the existing
release gate can run against real files:

- A reviewed source commit and product version/version-code above the already
  installed app, plus the actual installed APK and its NEMESIS package version.
- A signed product APK produced by the existing protected signing process,
  using the established project key and certificate pin. Keep the key in its
  existing protected store; never place it in this repository or rehearsal.
- The actual Gen5W API level and ABI from a static non-secret export, and a
  candidate native library built for that exact ABI with API 19 compatibility.
- Android SDK Build Tools providing `apksigner`, `aapt2` and
  `apkanalyzer`; pass their real paths to
  `scripts/preflight_webrtc_manager_package.py`.
- Manager and USB archives generated from that exact signed APK by
  `scripts/package.py`, the matching HMG-API launcher module and its day/night
  icons, and `SHA256SUMS` verified from the same build.
- The existing public signing-certificate fingerprint, previous app/package
  version, and release-evidence binding for the commit, APK hash, launcher
  metadata hash, ABI and version numbers.
- A separately authorized parked Gen5W/comma four run for install-in-place,
  settings retention, actual video, OEM warning and rear-camera priority, and
  rollback evidence. Keep unobserved results open; synthetic receipts cannot
  satisfy this gate.

The old `.github/workflows/build.yml` signed path is scoped to the legacy
preview and the `next-multiview` branch. It runs the legacy APK signing,
certificate/API 19 verification, `scripts/package.py`, and checksum check;
it is not a WebRTC product acceptance run. In the WebRTC product lane,
`.github/workflows/webrtc-jni-validation.yml` builds unsigned candidates and
host evidence. The new synthetic package rehearsal is run in its
`host-acceptance` job. However, `scripts/sign_webrtc_release.sh`,
`scripts/preflight_webrtc_manager_package.py`, and
`scripts/check_webrtc_release_evidence.py` are not wired into that workflow
for real signed product inputs or receipts. The PR/manual candidate workflows
have read-only repository permissions and no signing secret or publish step.
