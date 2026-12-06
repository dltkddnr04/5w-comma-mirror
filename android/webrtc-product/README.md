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
until the user explicitly enables live road thumbnails. That existing product
control requests UI, Wide and Narrow as separate, bounded WebRTC sessions;
each request still passes the sender's TLS, enrollment, per-device scope and
actual source-availability checks. A sender denial (403) or unavailable source
or capacity (503) leaves only that feed's tile covered with an unavailable
state and does not interrupt the other sessions. A 503 retries only that feed
with bounded exponential backoff up to 32 seconds; permission denial remains
terminal until an explicit new user attempt. Turning thumbnails off closes
both secondary sessions; turning them on again is an explicit retry. The
viewer enforces an absolute three-decoder lease cap,
including across Activity teardown. The normal launch still requests only the
selected primary. Driver is a static, non-clickable unavailable card: it is
not a supported selector, source, subscription, decoder, or remote-input
target. The decoder's visible dimensions determine each aspect-fit rectangle.
The activity closes receivers when it loses focus or enters the background,
and stale or failed sessions cover their own Surface.
For each public feed the receiver keeps separate counts for complete H.264
access units received, access units that yielded decoder output for the
Surface, and `TextureView` update callbacks. These use the Android monotonic clock and are
not a physical panel scanout measurement or cross-device end-to-end latency.
The app keeps the cover up until a current-generation texture update arrives;
it also blanks and recreates a feed if decoder output no longer reaches the
texture, with bounded per-feed retry backoff. A Surface stall does not restart
or block sibling feeds.

The connection dialog preloads the last private IP and port. Import the local
`viewer-enrollment.json` export to fill the address and public certificate, or
enter them manually. The certificate text area stays hidden unless the user
explicitly chooses manual entry; importing the export displays a short loaded
state instead of a screen-filling PEM block. The local document chooser does
not filter by MIME label because Android storage providers may mislabel JSON;
the bounded parser still requires the exact schema, private endpoint, matching
certificate SAN, and explicit user confirmation. The user then types the current eight-digit one-time PIN
issued by the sender's **Gen5W enrollment** control in the local MICI panel and
clicks **Pair and connect**. Browser enrollment PINs are separate and rejected
by the Android client. The app submits the PIN and its fixed `gen5w` client
class over TLS 1.2+ to the exact `/v1/pair` endpoint using enrolled
certificate trust, then stores the returned per-device credential encrypted
with an Android Keystore RSA key. It never displays, logs, or copies that
credential; Android backup is disabled. **Discover on local network** probes the sole eligible private
IPv4 broadcast route, or asks the user to select one if several distinct
routes exist. It sends at most three v2 directed queries with fresh nonces,
800 ms per reply window, and a short retry pause after a temporary socket
failure. Overlapping subnets on different interfaces or a changed route are
not probed implicitly. A reply can suggest only a same-subnet private IPv4
address; it does not authenticate, enroll, broadcast credentials or set the
endpoint automatically. The expected HTTPS port is fixed at 8769. The user
must review the suggested address and still import/verify the sender
certificate and enter an active PIN. Android TLS verifies the enrolled trust
and endpoint address. The initial public certificate still has to reach the
head unit through a protected local transfer and be selected once; removing
that out-of-band trust step would require a separate, reviewed trust-bootstrap
protocol. A browser page needs a separately issued **Browser
enrollment** PIN and gets a distinct sender-side device ID and credential; the
browser credential remains in page memory until disconnect or page close.
Both enrollments start with UI-only permission and can be revoked independently
in MICI. The sender binds each PIN to the locally selected client class; this
is an owner-approved enrollment purpose, not hardware attestation of the
client model.
ICE binds to the route-selected private local interface and accepts the
enrolled sender's UDP host address. The previous preview's IP and port are
never used to open cleartext or JPEG connections.

The UI offers Comma UI, Wide Road and Narrow Road focus selection in canonical
order. Tapping a public secondary card makes it primary; the previous primary
returns to its canonical secondary position. Other public cards explicitly say
`No live preview` until the left-rail multiview control is enabled. That
per-Activity opt-in subscribes only to admitted public road profiles; it does
not change the default decoder demand. Driver remains unavailable and passive.

This is a bounded software path, not proof that Gen5W can decode three streams
at once. Until the sender's independently measured hardware capacity permits a
feed, its card remains explicitly unavailable; there is no JPEG or software
decoder fallback.

The maintained sender accepts only v2 discovery on UDP 8770, on the enrolled
interface and subnet, and only advertises the canonical HTTPS port 8769. A
missing sender, noncanonical port, unavailable safe route, or AP-filtered
broadcast leaves discovery unsuccessful. For a known WebRTC sender, enter its
HTTPS address and port manually in those cases.

## Local build

Install Android platform 35 and Build Tools 35.0.0 on the build runner.
Use the selected ABI's `libcomma_receiver.so` and `android-elf.json`
from the maintained JNI validation artifact. From the repository root:

```sh
bash scripts/build_webrtc_product_candidate.sh \
  armeabi-v7a /tmp/jni-artifact/libcomma_receiver.so \
  /tmp/jni-artifact/android-elf.json 0.2.0-preview.1 6 \
  /tmp/CommaMirrorWebRtc-unsigned.apk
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
