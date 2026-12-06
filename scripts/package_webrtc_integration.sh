#!/usr/bin/env bash
# Build a loopback integration bundle; never produce an installation archive.
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
if [[ $# != 2 || "$1" != "--integration-only" ]]; then
  echo "Only --integration-only OUTPUT_DIRECTORY is supported. Production packaging requires verified private-LAN authentication, a target encoder and a signed Gen5W WebRTC APK." >&2
  exit 2
fi
mkdir -p "$2"
output="$(cd "$2" && pwd)"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/5w-comma-webrtc-integration/bin"
bundle="$stage/5w-comma-webrtc-integration"
(
  cd "$repo/webrtc"
  go build -trimpath -mod=readonly -o "$bundle/bin/webrtc-integration" ./cmd/mirror-integration
)
go version -m "$bundle/bin/webrtc-integration" >"$bundle/BUILD-INFO"
grep -Eq '^[[:space:]]*path[[:space:]]+github.com/dltkddnr04/5w-comma-mirror/webrtc/cmd/mirror-integration$' "$bundle/BUILD-INFO" ||
  { echo "Unexpected publisher build identity" >&2; exit 1; }
printf '%s\n' 'Local integration only. Loopback. No installer, device service, or APK.' >"$bundle/INTEGRATION-ONLY"
mkdir -p "$bundle/comma" "$bundle/zoompilot"
for file in media_contract.py media_ipc_v3.py; do
  cp "$repo/comma/$file" "$bundle/comma/"
done
for file in feed_dispatcher.py lan_supervisor.py tls_identity.py ffmpeg_backend.py h264_access_unit.py h264_profile.py native_v4l2_backend.py feed_coordinator.py passive_encoded.py road_source.py ui_source.py driver_source.py mici_control.py mici_panel.py; do
  cp "$repo/zoompilot/$file" "$bundle/zoompilot/"
done
cp "$repo/webrtc/README.md" "$bundle/README.md"
tar -czf "$stage/comma-mirror-webrtc-integration.tar.gz" -C "$stage" 5w-comma-webrtc-integration
(
  cd "$stage"
  shasum -a 256 comma-mirror-webrtc-integration.tar.gz >SHA256SUMS.integration
)
mv "$stage/comma-mirror-webrtc-integration.tar.gz" "$stage/SHA256SUMS.integration" "$output/"
