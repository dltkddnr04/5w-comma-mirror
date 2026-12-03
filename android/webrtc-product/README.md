# Unsigned maintained WebRTC product candidate

This separate source set uses the installed app ID
`io.github.dltkddnr04.commamirror` and HMG-API launch component
`com.nemesis.viewer.MainActivity`. It shows one selected read-only feed at a
time. The decoder's visible dimensions determine the aspect-fit rectangle.
Driver is unavailable. The activity uses the system window and closes its
receiver when it loses focus or enters the background. Stale and failed
sessions cover the Surface.

The Connect dialog preloads existing IP and port fields from `viewer_settings`.
It requires an explicit private IPv4 address, the sender's HTTPS port,
enrolled PEM certificate, and LAN sender credential. It retains credentials in
memory only. The local Discover action selects exactly one active private
IPv4 broadcast interface and sends one nonce-based address query; ambiguous
routes fall back to manual entry. A reply can suggest only a same-subnet
private IPv4 address. It does not authenticate, enroll, broadcast credentials,
or choose the endpoint port from the legacy UDP hint. The HTTPS port is set to
the app's fixed 8769 default. The user must review the suggested address, enter
the enrolled certificate and credential, and tap Connect. Android TLS verifies
the enrolled trust and endpoint address.
ICE binds to the route-selected private local interface and accepts the
enrolled sender's UDP host address. The previous preview's IP and port are
never used to open cleartext or JPEG connections.

The UI offers Comma UI, Wide Road and Narrow Road focus selection. Only the
selected feed is negotiated and decoded on the main display. Other selector
cards explicitly say `No live preview`; simultaneous live thumbnails are not
implemented in this API 19 candidate. Driver remains unavailable.

With explicit LAN signaling configuration, the maintained Go sender also
attempts the existing nonce-only UDP 8767 protocol on its configured interface
and private subnet. If that port is already occupied by the legacy sender, the
WebRTC offer service remains available and manual private address entry remains
available; the existing responder can still provide an address hint. The viewer
accepts only a same-subnet private address, ignores the untrusted advertised
port (including the legacy HTTP port), and sets HTTPS to the app's 8769 default.

## Local build

Install Android platform 35 and Build Tools 35.0.0 on the build runner.
Use the selected ABI's `libcomma_receiver.so` and `android-elf.json`
from the maintained JNI validation artifact. From the repository root:

```sh
bash scripts/build_webrtc_product_candidate.sh armeabi-v7a +  /tmp/jni-artifact/libcomma_receiver.so /tmp/jni-artifact/android-elf.json +  0.2.0-preview.1 6 /tmp/CommaMirrorWebRtc-unsigned.apk
```

The target includes an explicit list of shared Java files. It excludes the
diagnostic activity, instrumentation, synthetic input and legacy WebRTC SDK.
Packaging checks the native library against its audit hash, APK package and
launcher, API level, permissions and DEX contents. It does not sign or install
the APK. The expected build verifier marker is
`UNSIGNED_WEBRTC_PRODUCT_CANDIDATE_PASS`.

Host checks can compile the same Java source set with the official API 19
stubs and exercise the connection and aspect policy:

```sh
bash android/webrtc-product/run-host.sh /path/to/android-19/android.jar
python3 -m unittest discover -s tests -p test_webrtc_product_candidate.py -v
```

The candidate's receive and rendering path requires Android emulator
integration, parked Gen5W validation, and update and rollback evidence
before release. See [release evidence](../../docs/webrtc-jni-validation.md).
