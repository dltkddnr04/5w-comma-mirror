# Unsigned maintained WebRTC product candidate

This separate source set uses the installed app ID
`io.github.dltkddnr04.commamirror` and HMG-API launch component
`com.nemesis.viewer.MainActivity`. The product view uses a left icon rail, an
aspect-fit primary feed, and a canonical right-side stack containing the other
public feeds plus a passive Driver-unavailable card. At 1920×720 content size,
the pane calculator produces an 80px rail, 4px gap, 1408px primary pane, 4px
gap, and 424px card column. The column heights are 237/238/237px with 4px gaps,
so integer rounding leaves no unused or overlapping pixels. Other sizes are
computed from the measured app content area and display density. If the three
cards cannot meet the minimum touch/layout constraints, the app uses a single
primary pane and keeps its app-owned rail where it fits. OEM/system bars are
left to Android and the vehicle.

The initial primary remains Comma UI. Secondary road cards are placeholders
until the user explicitly enables live road thumbnails. The existing bounded
decoder lease/admission and independent stale-session behavior remain in force;
the Gen5W default still requests only the selected primary. Driver is a static,
non-clickable unavailable card: it is not a supported selector, source,
subscription, decoder, or remote-input target. The decoder's visible
dimensions determine each aspect-fit rectangle. The activity closes receivers
when it loses focus or enters the background, and stale or failed sessions
cover their own Surface.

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

The UI offers Comma UI, Wide Road and Narrow Road focus selection in canonical
order. Tapping a public secondary card makes it primary; the previous primary
returns to its canonical secondary position. Other public cards explicitly say
`No live preview` until the left-rail multiview control is enabled. That
per-Activity opt-in subscribes only to admitted public road profiles; it does
not change the default decoder demand. Driver remains unavailable and passive.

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

Host checks compile the same Java source set with official API 19 stubs and
exercise connection, aspect-fit, canonical card order, pane geometry, bounded
thumbnail admission, and session lifecycle:

```sh
bash android/webrtc-product/run-host.sh /path/to/android-19/android.jar
python3 -m unittest discover -s tests -p test_webrtc_product_candidate.py -v
```

The API 19 source-level geometry checks do not replace a rendered emulator
capture. Android emulator visual review, parked Gen5W display-density/layout
validation, simultaneous decoder capability, and update/rollback evidence are
still required before hardware acceptance. See
[release evidence](../../docs/webrtc-jni-validation.md).
