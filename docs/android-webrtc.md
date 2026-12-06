# Android WebRTC receiver

The product app is built from `android/webrtc-product/` and keeps package ID
`io.github.dltkddnr04.commamirror` with launcher activity
`com.nemesis.viewer.MainActivity`. Its native receive-only H.264 peer uses
libdatachannel v0.24.6 through JNI, OpenSSL 3.6.5, and the checked-in NDK
cross-build scripts. H.264 access units are delivered to Android's
MediaCodec-backed Surface renderer. Discovery is only a private-network hint.
A local `viewer-enrollment.json` import supplies only the private address and
public certificate; an explicit eight-digit MICI PIN exchange over verified
HTTPS enrolls a per-device credential. Android wraps that credential with an
Android Keystore RSA key. The app accepts UI, Wide and Narrow; Driver is
unavailable.

The former JPEG/HTTP app, polling implementation, Gradle module, build script,
and CI workflow have been removed. There is no JPEG fallback. Synthetic
diagnostic and fixture targets remain separate from the product app.

## Reproducible candidate build

The maintained JNI validation workflow pins the Android NDK r25c, libdatachannel
v0.24.6, OpenSSL 3.6.5, API 19, and the product APK toolchain. It verifies
ARMv7 and x86 ELF/API properties, builds the unsigned WebRTC product candidate,
and performs API 19 source/fixture checks. Use only the artifact for the exact
successful commit and ABI. The candidate is unsigned and must not be installed
over the signed product.

To build the APK locally, obtain the matching verified ABI library and audit
manifest from that workflow and use Android platform 35 and Build Tools 35.0.0:

```sh
bash scripts/build_webrtc_product_candidate.sh \
  armeabi-v7a /path/to/libcomma_receiver.so /path/to/android-elf.json \
  0.2.0-preview.2 7 /tmp/CommaMirrorWebRtc-unsigned.apk
```

The script verifies the JNI audit hash, app identity, launcher activity, API
level, permissions, and DEX contents. It does not sign or install. Distribution
uses the protected workflow and the existing pinned APK certificate; see
[signing](signing.md).

## Evidence and limitations

The synthetic API 19 x86 emulator suite has exercised authenticated TLS offer
signaling, bad-credential and trust rejection, actual H.264 decoded Surface
pixels, stale blanking, reconnect, three public-feed color routing and the
opt-in three-surface layout. Those are emulator/fixture results, not Gen5W
hardware results.

Still required on the target: actual ABI confirmation, MediaCodec hardware
selection and performance, rendering under the vehicle's app content area,
NEMESIS install/update/removal, HMG-API tile persistence, real sender
certificate enrollment, private AP connectivity, OEM warning and rear-camera
priority, and rollback. Do not infer target behavior from an API 19 x86 guest.
