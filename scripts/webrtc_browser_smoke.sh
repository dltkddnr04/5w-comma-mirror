#!/bin/sh
set -eu

repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
tmp=$(mktemp -d)
server_pid=
cleanup() {
  [ -z "$server_pid" ] || kill "$server_pid" 2>/dev/null || true
  rm -rf "$tmp"
}
trap cleanup EXIT HUP INT TERM

cd "$repo/webrtc"
GOCACHE=/private/tmp/5w-go-build GOPROXY=off go build -o "$tmp/annexb-dev" ./cmd/annexb-dev
"$tmp/annexb-dev" --listen 127.0.0.1:8767 >"$tmp/server.log" 2>&1 &
server_pid=$!
ready=0
for _ in $(seq 1 100); do
  if curl --silent --fail http://127.0.0.1:8767/healthz >/dev/null; then ready=1; break; fi
  sleep 0.1
done
if [ "$ready" -ne 1 ]; then cat "$tmp/server.log" >&2; exit 1; fi

ffmpeg -hide_banner -loglevel error -f lavfi -i testsrc2=size=320x240:rate=1 -frames:v 1 \
  -an -c:v libx264 -profile:v baseline -level 3.1 -pix_fmt yuv420p \
  -x264-params keyint=1:scenecut=0 -f h264 "$tmp/frame.h264"

(
  while :; do
    for feed in ui wide narrow; do
      profile=secondary
      [ "$feed" = ui ] && profile=primary
      curl --silent --show-error --fail --max-time 2 \
        -H 'Content-Type: video/h264' -H "X-Comma-Profile: $profile" \
        --data-binary "@$tmp/frame.h264" "http://127.0.0.1:8767/dev/ingest/$feed" >/dev/null || exit 1
    done
    sleep 0.25
  done
) &
publisher_pid=$!
cleanup_all() {
  kill "$publisher_pid" 2>/dev/null || true
  cleanup
}
trap cleanup_all EXIT HUP INT TERM

node "$repo/scripts/webrtc_browser_smoke.js" http://127.0.0.1:8767/
