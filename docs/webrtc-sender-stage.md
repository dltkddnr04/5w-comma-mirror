# WebRTC sender staging

Build from the repository root and stage into a new local directory.

```sh
(cd webrtc && GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -mod=readonly -trimpath -o /tmp/comma-webrtc-sender ./cmd/mirror-integration)
python3 scripts/stage_webrtc_sender.py stage /tmp/comma-webrtc-stage \
  --binary /tmp/comma-webrtc-sender \
  --encoder-binary /path/to/reviewed/linux-arm64/msm-v4l2-encoder-helper
python3 scripts/stage_webrtc_sender.py status /tmp/comma-webrtc-stage
shasum -a 256 /tmp/comma-webrtc-stage/manifest.json
python3 scripts/rehearse_webrtc_sender_transaction.py \
  --candidate-stage /tmp/comma-webrtc-stage \
  --expected-stage-manifest-sha256 "$REVIEWED_STAGE_MANIFEST_SHA256" \
  --version-code 13
python3 scripts/stage_webrtc_sender.py remove /tmp/comma-webrtc-stage
```

The stage includes a canonical `manifest.json` with SHA-256 and mode for each
fixed project-owned path, including the required ARM64
`bin/msm-v4l2-encoder-helper`, the Linux ARM64/CGO-disabled Go target, and an explicit
`activation_default: false` declaration. The manifest does not include files
under `private/`; candidate status separately requires that directory to be
empty before rehearsal. It is an unsigned integrity inventory, not a
signature. The rehearsal therefore requires the exact manifest digest to be
provided independently of the stage, checks the staged Go binary's build
metadata, and runs its transaction only in a sentinel-protected temporary
fake root. The version code is also supplied outside the bundle. Its JSON
receipt is synthetic and never satisfies release or hardware acceptance.

The stage contains a manually started systemd unit for a separate sender under
`/data/5w-comma-mirror-webrtc`. It has no automatic boot activation. Both
`private/approved` and a locally supplied `private/lan.json` are required.
Keep activation gated on operator approval, viewer trust enrollment, verified
target Python and service UID, and a validated capture backend. The stage ships
with an empty mode-0700 private directory. Only the intended service account
should have access to its runtime configuration and TLS key. The unit selects
`native-v4l2` explicitly and names the staged helper; it never registers or
starts itself. Staging checks the helper's ELF64 little-endian AArch64 header
but does not execute it or prove Qualcomm VIDC support. The runtime must still
pass the pinned-kernel identity, control, negotiated-format, and SPS gates
before publishing frames. Missing or rejected native encoding is fail-closed;
there is no software/JPEG fallback.

The Go listener validates the explicit private IPv4 bind, interface, scope,
and certificate SAN at startup. LAN viewers must first pair through the
one-time PIN endpoint; each resulting credential is independently revocable.
The dispatcher keeps demand and CMIP on loopback. Wide and Narrow use read-only VisionIPC RAW NV12 by default and
are encoded on demand. The explicit `--road-source passive-h264` option instead
subscribes to already-published H.264 Cereal topics and provides only primary
profiles. Missing sources remain unavailable. UI requires the existing raw
renderer hook configured for the dedicated socket. The native encoder helper
must pass runtime V4L2 capability checks before signaling starts. The stage keeps the renderer and
upstream streaming configuration intact. Driver remains unavailable.

## DHCP and readiness

The approved service waits up to 45 seconds for one eligible IPv4 address in
the enrolled subnet on the configured interface. It uses read-only `ip -j -4`
metadata and requires a child-owned listening socket in Linux `/proc`, in
addition to loopback readiness, before logging `feed dispatcher ready`. The
service passes the approved config in a sealed Linux memory descriptor. The
enrollment JSON rejects duplicate, unknown and case-aliased field names.
The configured certificate and key must be present, and Go verifies the
certificate/key pair and address before offering HTTPS. A first-use
certificate contains IP SANs for the bounded `/24`–`/30` subnet selected at
enrollment (at most 254 usable addresses), so the same pinned certificate
identity can cover a DHCP address change inside that exact subnet. The
interface, subnet and certificate pin do
not change.

While running, the supervisor checks the assignment about once per second.
Loss of the selected address or a change to another certificate-covered
address closes the Go process and its peers before releasing media. The
supervisor then waits up to 45 seconds for one eligible address on the same
interface and inside the same enrolled subnet, and starts a new sealed-config
generation on that address. It allows at most three recoveries in one service
invocation; timeout or exhausted recovery budget exits with status 75. Each
systemd process restart is also bounded to five starts in five minutes. These
are current-boot runtime limits, not boot persistence.

An address outside the subnet, a changed interface/subnet, an ambiguous set
of assigned addresses, or an address missing from the enrolled certificate
SAN set fails closed. No certificate is reissued and no interface is selected
automatically. Restore the approved network assignment or perform a separately
reviewed enrollment change while stopped. Configuration, listener, trust and
approval errors are terminal rather than retried as transient Wi-Fi loss.

Run the fake address/child and offline stage/rollback tests locally:

```sh
python3 -m unittest tests.test_webrtc_lan_supervisor tests.test_stage_webrtc_sender tests.test_sender_transaction_rehearsal -v
```

Local staging verifies archive inputs and file layout. Actual AGNOS service
activation, capture, LAN streaming, and Gen5W reception require separate checks.

The stage tool remains a local bundle builder: it does not copy into the
device root, register a unit, invoke systemd, or create an account. The
separate [`inactive placement transaction`](webrtc-sender-installation.md)
can place a reviewed bundle under `/data` while leaving it inactive; it does
not register or start the unit. Both are distinct from production activation.
Repeating stage is a no-op only when the managed files match the same input
binary and checked-in sources; changed content is never overwritten. `status`
is read-only. `remove` removes only the exact staged tree and is a no-op when
it is already absent. A populated private directory blocks staging removal.
Offline fake-root tests model placement and rollback; they do not prove that
AGNOS systemd accepts this unit.

Before using the inactive target placement path, collect these read-only facts
from a parked comma four and retain sanitized output only:

- `/etc/os-release`, `uname -m`, `systemd --version`, and whether PID 1 is
  systemd.
- `readlink -f /usr/local/venv/bin/python`, its `--version`, and import
  locations for the pinned ZoomPilot packages. Do not start ZoomPilot.
- Whether the `comma` account exists and its UID/GID and supplemental groups,
  including access to the owned UI socket, camera IPC and encoder device nodes.
  Account, group and device-node assignments remain subject to target evidence.
- The exact unit search path and runtime data mount/ownership policy.
- Availability of the exact interface/address, `ip -j -4`, Linux sealed memory
  descriptors and readable process socket metadata for the service account.
- The pinned VisionIPC RAW NV12 bindings, optional passive H.264 interface,
  FFmpeg encoder build/capabilities and UI capture hook prerequisites. Inspect
  device-node metadata only during compatibility inventory.
- Whether the capture path can provide bounded local samples without changing
  existing streaming, recordings, DM, or vehicle state.

If any item is missing or inconsistent, leave the sender staged and inactive.
Desktop tests do not establish the target Python environment, service account,
unit paths, encoder availability, boot persistence, or rollback behavior on
AGNOS.
