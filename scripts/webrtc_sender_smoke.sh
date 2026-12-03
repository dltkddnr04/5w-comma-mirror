#!/usr/bin/env bash
# Exercise the supervised sender entry point through Chrome on localhost.
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
stage="$(mktemp -d)"
sender_pid=
cleanup() {
  if [[ -n "$sender_pid" ]]; then
    kill "$sender_pid" 2>/dev/null || true
    wait "$sender_pid" 2>/dev/null || true
  fi
  rm -rf "$stage"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
(
  cd "$repo/webrtc"
  go build -trimpath -mod=readonly -o "$stage/mirror-integration" ./cmd/mirror-integration
)
cd "$repo"
if curl --silent --max-time 1 http://127.0.0.1:8767/healthz >/dev/null; then
  echo "Port 8767 is already serving HTTP. Stop the other local test before running this smoke." >&2
  exit 1
fi
PYTHONDONTWRITEBYTECODE=1 python3 -m zoompilot.feed_dispatcher --synthetic --encoder libx264 \
  --go-binary "$stage/mirror-integration" >"$stage/sender.log" 2>&1 &
sender_pid=$!
ready=0
for ((i=0;i<100;i++)); do
  if ! kill -0 "$sender_pid" 2>/dev/null; then break; fi
  if curl --silent --fail --max-time 1 http://127.0.0.1:8767/healthz >/dev/null; then
    ready=1
    break
  fi
  sleep 0.1
done
if [[ "$ready" != 1 ]]; then cat "$stage/sender.log" >&2; exit 1; fi
COMMA_TEST_SCREENSHOT="${COMMA_TEST_SCREENSHOT:-$repo/out/webrtc-sender-smoke.png}" \
  node scripts/webrtc_browser_smoke.js http://127.0.0.1:8767/ ui ||
  { cat "$stage/sender.log" >&2; exit 1; }
