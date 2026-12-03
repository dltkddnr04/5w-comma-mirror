# WebRTC sender staging

Build from the repository root and stage into a new local directory.

```sh
(cd webrtc && GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -mod=readonly -trimpath -o /tmp/comma-webrtc-sender ./cmd/mirror-integration)
python3 scripts/stage_webrtc_sender.py stage /tmp/comma-webrtc-stage --binary /tmp/comma-webrtc-sender
python3 scripts/stage_webrtc_sender.py status /tmp/comma-webrtc-stage
python3 scripts/stage_webrtc_sender.py remove /tmp/comma-webrtc-stage
```

The stage contains a manually started systemd unit for a separate sender under
`/data/5w-comma-mirror-webrtc`. It has no automatic boot activation. Both
`private/approved` and a locally supplied `private/lan.json` are required.
Keep activation gated on operator approval, viewer trust enrollment, verified
target Python and service UID, and a validated capture backend. The stage ships
with an empty mode-0700 private directory. Only the intended service account
should have access to its runtime configuration and TLS key.

The Go listener validates the explicit private IPv4 bind, interface, scope,
certificate and bearer at startup. The dispatcher keeps demand and CMIP on
loopback. Road sources consume already-published H.264 Cereal topics on demand.
Missing road topics remain unavailable. UI requires the existing raw renderer
hook configured for the dedicated socket and a working
`h264_v4l2m2m` encoder. The dispatcher probes the encoder before it starts
signaling. The stage does not patch the renderer or start upstream streaming.
Driver remains unavailable through this sender.

Local staging verifies archive inputs and file layout. Actual AGNOS service
activation, capture, LAN streaming, and Gen5W reception require separate checks.

The stage tool is deliberately not an installer: it does not copy into the
device root, register a unit, invoke systemd, or create an account. Repeating
stage is a no-op only when the managed files match the same input binary and
checked-in sources; changed content is never overwritten. `status` is
read-only. `remove` removes only the exact staged tree and is a no-op when it
is already absent. A populated private directory blocks removal. Offline
fake-root tests model registration and start failures; they do not prove that
AGNOS systemd accepts this unit.

Before implementing a target installer, collect these read-only facts from a
parked comma four and retain sanitized output only:

- `/etc/os-release`, `uname -m`, `systemd --version`, and whether PID 1 is
  systemd.
- `readlink -f /usr/local/venv/bin/python`, its `--version`, and import
  locations for the pinned ZoomPilot packages. Do not start ZoomPilot.
- Whether the `comma` account exists and its UID/GID, without creating or
  modifying accounts.
- The exact unit search path and runtime data mount/ownership policy.
- Presence and versions of the read-only H.264 source interfaces, FFmpeg
  encoder build/capabilities, and UI capture hook prerequisites. Inspect
  device-node metadata only; do not read camera frames or start an encoder.
- Whether the capture path can provide bounded local samples without changing
  existing streaming, recordings, DM, or vehicle state.

If any item is missing or inconsistent, leave the sender staged and inactive.
Desktop tests do not establish the target Python environment, service account,
unit paths, encoder availability, boot persistence, or rollback behavior on
AGNOS.
