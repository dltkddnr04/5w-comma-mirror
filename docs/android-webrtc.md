# Android WebRTC feasibility

## Finding

No WebRTC Android artifact is selected for the Gen5W viewer. The repository currently has `minSdk 19`, `targetSdk 28`, and `compileSdk 35`, but its receiver is still the JPEG pull implementation. It contains no `org.webrtc` dependency or WebRTC decoder path.

The Mac checkout has no Android SDK under `~/Library/Android/sdk`, no `gradle` or `adb` executable on `PATH`, and the default Java reports `1.7.0_80`. Homebrew OpenJDK 25 is also available by explicit path, but the Android build toolchain and matching JDK for the pinned WebRTC source are unverified. The checked-in CI workflow installs Android platform 35 and build-tools 35.0.0 and runs an API 29 emulator, but this is not evidence of API 19 WebRTC compatibility.

## Source candidate

The official WebRTC source at commit [`29fec66c776740a1b3c796fb9e427396b299f85a`](https://webrtc.googlesource.com/src/+/29fec66c776740a1b3c796fb9e427396b299f85a) has an Android native API example whose GN target declares `min_sdk_version = 19`. This makes the pinned source a candidate for a controlled build experiment. It does not prove that the full peer-connection SDK, the required H.264 decoder path, or the target Gen5W firmware works at API 19. The source tree is BSD-style licensed with the accompanying WebRTC PATENTS grant. Review the exact pinned `LICENSE`, `PATENTS`, `AUTHORS`, and third-party notices before redistributing a built artifact.

The current WebRTC Android SDK build graph includes Java and JNI targets such as `libjingle_peerconnection_java`, `libjingle_peerconnection_so`, `hwcodecs_java`, and `surfaceviewrenderer_java` in [`sdk/android/BUILD.gn`](https://webrtc.googlesource.com/src/+/29fec66c776740a1b3c796fb9e427396b299f85a/sdk/android/BUILD.gn). The source build requires Chromium's GN/Ninja and Android toolchain setup. Ninja is available locally. The Android SDK/NDK, depot_tools, GN, and synced WebRTC dependencies are missing or unverified, so ABI outputs and a reproducible local build remain unverified.

## Unverified requirements

- ABI required by the Gen5W system image and matching WebRTC JNI libraries.
- Whether the complete pinned WebRTC Android target builds with API 19 rather than only the example target.
- H.264 decoder availability, `MediaCodec` behavior, simultaneous decoder sessions, and `Surface` rendering on Gen5W.
- Lifecycle recovery after surface recreation, network changes, codec failure, and peer reconnect.
- Whether hardware decoding is selected rather than software decoding.

## Acceptance steps

1. Pin the WebRTC source commit and depot_tools revision. Record Android SDK, NDK, JDK, GN, and Ninja versions, build arguments, and all license notices.
2. Build the peer-connection Java/JNI targets for the ABI reported by a read-only Gen5W system query. Inspect the resulting ELF ABI and minimum API metadata.
3. Run a minimal API 19 emulator or equivalent platform test with H.264 negotiation, `MediaCodec` decoder creation, `Surface` output, surface recreation, disconnect, and reconnect. API 29 CI smoke tests do not satisfy this gate.
4. On Gen5W, record codec capabilities and test one primary plus three secondary streams, then verify decoder recovery and resource use. Until then, hardware acceleration and API 19 compatibility remain unverified.

The repository preflight is `scripts/android_webrtc_preflight.sh`. It requires an existing checkout at the pinned revision, the device ABI list from read-only target evidence, Android SDK/NDK paths, and local GN/Ninja. Without `--build` it validates prerequisites only. With `--build` it invokes the pinned SDK aggregate target and never runs `gclient sync` or downloads tools. Its output still requires ELF/manifest inspection and target decoder tests before compatibility can be claimed.

## Local commands

After obtaining the actual target ABI list, run the preflight against an
existing checkout synced to the revision above:

```sh
bash scripts/android_webrtc_preflight.sh --source /path/to/webrtc/src --device-abis REPORTED_ABIS
bash scripts/android_webrtc_preflight.sh --source /path/to/webrtc/src --device-abis REPORTED_ABIS --build
```

The build rejects unused GN arguments and invokes the pinned upstream AAR builder. It is a build experiment, with no APK signing or
installation. Its success still requires inspecting the native library's ABI
and minimum platform, checking the full Java SDK against API 19 and verifying
a receiver against a real Surface. An Android example manifest alone cannot
establish the installed library's minimum platform.

The host `FeedPlaybackState` contract separates received, decoded and presented
frames and rejects callbacks from an old connection or withdrawn Driver grant.
It requires a verified native transport/renderer adapter before wiring it into
the Android activity.

## Compile-only Gen5W candidate

The full pinned SDK AAR manifest at `sdk/android/AndroidManifest.xml`
declares minSdk 16. The pinned `.gn` defaults are 16 for 32-bit JNI and 21
for 64-bit JNI. The SDK builder at `tools_webrtc/android/build_aar.py`
packages the actual manifest, `sdk/android:libwebrtc` JAR, and
`sdk/android:libjingle_peerconnection_so`. This 2020 source is for
isolated compile and loopback evaluation. It has not passed a production
security review or a full API 19 runtime test.

For the native SDK, use a Linux x86_64 runner with Android dependencies
synced according to the fixed WebRTC `DEPS`. The checked DEPS pins include
Chromium `81693dc9aabce59795ce42ebb3d0ecb234e23ede`, the Android NDK
`27c0a8d090c666a50e40fceb4ee5b40b1a2d3f87`, Linux GN
`a5bcbd726ac7bd342ca6ee3e3a006478fd1f00b5`, and the Android 29 SDK
and Build Tools 29.0.2 CIPD packages. The preflight invokes the upstream
AAR builder with one 32-bit ABI, records the resulting hash, and rejects
unused GN options. The synced runner and native AAR have yet to be exercised.

For the app compile stage, supply Temurin 17.0.17+10, Android platform 35
revision 2, and Build Tools 35.0.0. The app build takes the audited AAR and
its independently recorded SHA-256. It checks the AAR's declared minimum API,
JNI ELF machine and Android API note, then compiles a separate unsigned APK:

```sh
bash scripts/build_webrtc_candidate.sh /path/to/libwebrtc.aar PINNED_SHA256 armeabi-v7a CommaMirrorWebRtcCandidate-unsigned.apk
```

Use `x86` instead only for a matching ABI experiment or known x86 target.
The APK builder does not use production signing or the installed preview's
app ID. No AAR from a third-party mirror is selected by this command.
No resulting APK or Gen5W rendering outcome has been verified.

## GitHub Actions build and release transition

`WebRTC candidate` runs the source, browser and Android host checks on pull
requests. A push to the `main` branch or an explicit
workflow dispatch also compiles the pinned ARMv7 JNI/Java SDK from source,
verifies its ABI and API note, and builds the unsigned API 19 APK in Actions.
APK metadata, the pinned dependency record and SHA-256 checksums travel with
the short-lived artifact. The local bootstrap is
`scripts/ci_build_webrtc_aar.sh SCRATCH_DIR ARTIFACT_DIR`; use Linux x86_64.
The native job checks for at least 16 GiB free before the first checkout. If a
hosted runner cannot meet that floor, use an approved larger Linux runner
rather than deleting unrelated software or weakening verification.

The legacy JPEG workflow remains available for preview CI; pushing a tag no
longer publishes a release from that workflow. The new job has no release
write permissions, does not read signing secrets, and does not publish tags
or releases. Its APK has a separate candidate identity, loopback-only
signaling, and is not an installable update. A product release must promote
the same verified artifact through the product integration and hardware
gates, verify signing continuity, and receive explicit release approval.
Do not publish or install the candidate as the production NEMESIS package.

## LAN eligibility and parked runtime evidence

The ARMv7/API 19 unsigned candidate and its AAR were built in
[run 47056481485](https://github.com/dltkddnr04/5w-comma-mirror/actions/runs/47056481485)
and are in [artifact 15695214386](https://github.com/dltkddnr04/5w-comma-mirror/actions/runs/47056481485/artifacts/15695214386).
This is compile evidence for the loopback app. The January 2020 SDK is
restricted to that app's isolated evaluation. It is not selected for remote
LAN use.

API 19 is below the maintained upstream SDK baseline. For example, the
[upstream minimum increase](https://webrtc.googlesource.com/src.git/+/92434d8574e847c2a9d7d5c4e944d2090afdb9a3%5E%21/)
sets the Java and NDK minima to API 23. A maintained candidate must document
its full SDK and JNI minimum, load on the actual target ABI and pass the
Surface and lifecycle checks. Changing the APK manifest alone does not
satisfy that gate.

Read-only hardware evidence can be gathered independently of any test
signer or app installation:

1. Record `ro.build.version.sdk`, `ro.product.cpu.abilist` and
   `ro.product.cpu.abi` if the ABI list is absent. These are the already
   requested device facts. No other device identifiers are required.
2. In a controlled parked bench, inspect the OEM codec inventory and
   existing relevant MediaCodec logs for AVC decoder names/profiles and
   Surface support. The inventory is capability evidence, not a decode run.
3. For a future separately authorized runtime test, use the distinct
   candidate application ID and an ephemeral test signing key created on
   the test host if the platform requires signing. A production key or
   existing app update is unnecessary. Feed only a local loopback synthetic
   H.264 source, record the selected codec name and first actual Surface
   presentation, and exercise stop, resume and reconnect. Confirm OEM warning
   and priority UI remain available in a separate parked vehicle check.

## Authenticated LAN signaling boundary (not wired to a product client)

The shared Go package now has an opt-in HTTPS signaling boundary that accepts
only a declared, interface-assigned RFC1918 IPv4 address/subnet, with TLS 1.2+
and an address-valid certificate. A single exact origin and a separately
provisioned 32-byte bearer token are required before bounded JSON negotiation.
ICE binding is restricted to the selected address/interface, and remote
candidates to the authenticated client's address. Driver requests are rejected
on this listener, and revoking LAN access closes its own peers, not the local
capture broker. Only the offer endpoint is exposed; local acquisition/publisher
and diagnostics do not belong on this HTTPS route.

This is not enabled by the default sender, does not change the loopback
candidate, and is not an Android trust-enrollment or real-device LAN result.
The production path must still prove certificate enrollment, actual device
playback, and parked/OEM integration.
