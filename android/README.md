# Android WebRTC viewer

The product viewer receives authenticated HTTPS/WebRTC video through a native
H.264 receiver and Android `MediaCodec` surfaces. It retains the existing
package ID `io.github.dltkddnr04.commamirror` and launcher activity
`com.nemesis.viewer.MainActivity`, and is built from `android/webrtc-product/`.
The former JPEG/HTTP polling app and Gradle module have been removed; there is
no cleartext or JPEG fallback.

The maintained source and API 19 compile path are documented in
[the WebRTC receiver guide](../docs/android-webrtc.md). Distribution builds
must use the protected signing workflow and the existing certificate described
in [APK signing](../docs/signing.md). The unsigned candidate is not an update
package and must not be installed over the signed app.

API 19 emulator results cover only the synthetic test fixture. Gen5W ABI,
hardware decoding, live sender trust enrollment, layout on the vehicle display,
launcher behavior, update compatibility and OEM screen priority remain parked
hardware acceptance items.
