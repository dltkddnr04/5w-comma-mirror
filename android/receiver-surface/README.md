# Android API 19 Surface receiver smoke

The isolated diagnostic activity owns a separate decoder and session for each
`TextureView` attachment. It retains the texture until the codec releases
its Surface. A removal or background transition closes the viewer attempt.
The next attachment starts a new session. Stale or failed sessions cover the
video until a fresh output is submitted.

The worker starts MediaCodec after compatible Baseline AVC SPS/PPS and an IDR
arrive. It supplies SPS and PPS as codec-specific data, uses the parsed
visible dimensions, and submits timestamps derived from the local monotonic
clock. These are presentation timestamps for MediaCodec. They do not represent
sender capture time or an end-to-end latency measurement. Invalid input,
parameter changes, or decoder backpressure end the attempt so it can restart
with fresh configuration and a keyframe.

The default activity source is the synthetic two-tone fixture. An in-package
test controller can select the authenticated `DiagnosticPeer` with an
enrolled certificate, explicit private endpoint and bearer. This uses the same
codec and Surface lifecycle. The activity exposes no intent extras for
credentials or LAN activation. Include the corresponding ABI's built JNI
library when preparing an authenticated-LAN diagnostic APK.

```sh
bash android/receiver-surface/run-host.sh
bash android/receiver-surface/build-android.sh /tmp/receiver-surface-unsigned.apk
# Supply a separate API 19-compatible, test-signed copy to the emulator runner.
bash android/receiver-surface/run-android.sh /tmp/receiver-surface-test.apk emulator-5554
```

The optional build arguments are `x86 /path/to/libcomma_receiver.so` or the
corresponding `armeabi-v7a` pair. The runner enforces the diagnostic package ID
and an explicit booted API 19 emulator, refuses to replace an existing install,
and removes its test install. The instrumentation requires a texture update
after decoder output for both the first attachment and a forced reattachment.
The required markers are `ANDROID_SURFACE_REATTACH_PASS` and
`INSTRUMENTATION_CODE: -1`. This verifies the synthetic Surface path.
Authenticated LAN media on Android and Gen5W hardware decode, output priority,
and performance remain separate checks.

## Authenticated LAN Surface acceptance

Build a dedicated debuggable diagnostic APK containing the x86 JNI library.
Use a separate API 19-compatible test-signed copy for emulator execution.

```sh
COMMA_LAN_FIXTURE_BUILD=1 bash android/receiver-surface/build-android.sh \
  /tmp/receiver-lan-unsigned.apk x86 /tmp/comma-jni-x86/libcomma_receiver.so
PYTHONDONTWRITEBYTECODE=1 python3 android/receiver-surface/lan_fixture.py --dry-run \
  --namespace comma-smoke --interface commatap \
  --host 192.168.240.1 --guest 192.168.240.2
```

The runtime requires a Linux network namespace with only loopback and a
dedicated TAP or equivalent private link. The guest and sender must sit
directly on the same /30. Emulator SLIRP aliases and TCP-only forwarding
cannot meet the sender's authenticated client IP restriction for UDP ICE.
On a disposable Linux runner, an example TAP setup is:

```sh
sudo ip netns add comma-smoke
sudo ip netns exec comma-smoke ip link set lo up
sudo ip netns exec comma-smoke ip tuntap add dev commatap mode tap user "$(id -un)"
sudo ip netns exec comma-smoke ip addr add 192.168.240.1/30 dev commatap
sudo ip netns exec comma-smoke ip link set commatap up
```

Attach the disposable API 19 x86 emulator's Ethernet device to that TAP.
For a QEMU-backed image with a virtio network driver, the TAP arguments are
`-qemu -netdev tap,id=lanfixture,ifname=commatap,script=no,downscript=no -device virtio-net-pci,netdev=lanfixture`.
Launch that emulator in the namespace and assign `192.168.240.2/30` to the
TAP-backed guest interface. Interface names and the virtual network driver
depend on the system image. The harness checks the guest's direct route and
source address before starting Pion. Keep ADB accessible through an explicitly
selected emulator serial. Use `--adb-in-namespace` when the emulator's ADB
server is inside the isolated namespace.

```sh
PYTHONDONTWRITEBYTECODE=1 python3 android/receiver-surface/lan_fixture.py \
  --namespace comma-smoke --interface commatap \
  --host 192.168.240.1 --guest 192.168.240.2 \
  --sdk "$ANDROID_HOME" --apk /tmp/receiver-lan-test.apk \
  --serial emulator-5554 --adb-in-namespace
```

The harness starts the real Pion sender with `--lan-config` and its owner-local
MICI socket, then feeds only the synthetic UI IDR through the loopback CMIP
publisher. It creates short-lived certificates, enables media only in the
isolated fixture, and issues a one-time PIN through MICI. The PIN is captured
into a mode-0600 temporary fixture and deleted with the test stage. The
diagnostic app is provisioned through `run-as`, and its installation is
removed on exit. The only intent extra selects LAN fixture mode. The test
requires untrusted-certificate, wrong-PIN, and unregistered-credential
rejection before rendering, followed by a successful pair and authenticated
Surface output. It pauses the producer until the viewer covers stale video,
then resumes and checks for a newly rendered frame. Success requires
`ANDROID_LAN_SURFACE_PASS TLS_REJECT PIN_REJECT AUTH_REJECT RENDER STALE RECONNECT`
and `INSTRUMENTATION_CODE: -1`.

### Same-guest alternative

When the Linux runner cannot create network namespaces, keep the sender and
receiver inside one disposable Android API 19 x86 emulator. This uses the
same signed diagnostic APK and instrumentation. First run the static build
check on the host. It needs Go and OpenSSL and does not contact ADB.

```sh
PYTHONDONTWRITEBYTECODE=1 python3 android/receiver-surface/lan_guest_fixture.py --dry-run
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover \
  -s android/receiver-surface/tests -p test_lan_guest_fixture.py
```

For the runtime check, use a disposable emulator already booted with root
ADB. The runner checks the explicit emulator serial, QEMU property, SDK,
x86 ABI, and guest kernel version before writing anything. Go 1.24 and newer
require Linux 3.2 or later on i386. The executable also performs a real
loopback socket preflight in the guest before the runner creates the fixture
link. [Go minimum requirements](https://go.dev/wiki/MinimumRequirements)

```sh
PYTHONDONTWRITEBYTECODE=1 python3 android/receiver-surface/lan_guest_fixture.py \
  --serial emulator-5554 --sdk "$ANDROID_HOME" --apk /tmp/receiver-lan-test.apk
```

The runner builds two unmodified-runtime Linux i386 executables with
`CGO_ENABLED=0`, the real Pion sender and a test-only CMIP publisher. It
rejects a dynamic dependency segment or ELF interpreter. A fresh dummy link
inside the guest, with veth as a fallback, carries `192.168.240.1/30` for the
sender and `192.168.240.2/30` for the viewer. The runner sets source
selection only for the new local route. It checks that TLS uses the same
viewer IP advertised by ICE. No host network namespace, interface, or
firewall changes are required.

If the guest disallows creating both link types or cannot select the
required source address, the run fails before Pion starts. Use a disposable
image whose kernel supports either link type, or the separate routed Linux
fixture above where available. The test harness removes its guest link,
processes, credentials, and app on exit. `GO_GUEST_SOCKET_PASS` is a runtime
preflight only. Full acceptance still requires the existing LAN Surface
marker and Android instrumentation result code.
