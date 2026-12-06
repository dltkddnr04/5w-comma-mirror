#!/usr/bin/env bash
# Local synthetic VisionIPC + UI -> dispatcher -> CMIP -> WebRTC -> Chrome pixels.
set -euo pipefail
cd "$(dirname "$0")/../.."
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
(
  cd webrtc
  go build -mod=readonly -o "$stage/mirror-integration" ./cmd/mirror-integration
)
for port in 18767 18768; do
  if nc -z -w 1 127.0.0.1 "$port"; then
    echo "Local smoke port $port is in use" >&2
    exit 1
  fi
done
url=http://127.0.0.1:18767/
set --
if [[ "${COMMA_RAW_WEBRTC_MEASURE:-0}" == "1" ]]; then
  set -- --local-performance-dir "$stage/observations"
fi
PYTHONDONTWRITEBYTECODE=1 python3 -m zoompilot.feed_dispatcher --synthetic --encoder libx264 \
  --http-listen 127.0.0.1:18767 --publisher-listen 127.0.0.1:18768 \
  --go-binary "$stage/mirror-integration" "$@" >"$stage/sender.log" 2>&1 &
sender_pid=$!
ready=0
for ((i=0;i<100;i++)); do
  if ! kill -0 "$sender_pid" 2>/dev/null; then break; fi
  if curl -fsS --max-time 1 "${url}healthz" >/dev/null 2>&1; then ready=1; break; fi
  sleep 0.1
done
if [[ "$ready" != 1 ]]; then cat "$stage/sender.log" >&2; exit 1; fi
COMMA_TEST_SCREENSHOT="$stage/view.png" node scripts/webrtc_browser_smoke.js "$url" ui,wide,narrow \
  >"$stage/result.json" || { cat "$stage/sender.log" >&2; exit 1; }
python3 - "$stage" <<'PY'
import json
from pathlib import Path
import subprocess
import sys

from zoompilot.feed_dispatcher import secondary_size

stage = Path(sys.argv[1])
result = json.loads((stage / "result.json").read_text())
video = {row["feed"]: row for row in result["videos"]}
secondary = secondary_size(320, 240)
for feed, size in {"ui": (320, 240), "wide": secondary, "narrow": secondary}.items():
    actual = (video[feed]["width"], video[feed]["height"])
    assert actual == size, (feed, actual, size)
assert not video["driver"]["tracks"]
rgb = subprocess.run(["ffmpeg", "-v", "error", "-i", str(stage / "view.png"), "-f",
                      "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                     capture_output=True, check=True, timeout=10).stdout
counts = [0, 0, 0]
for r, g, b in zip(rgb[::3], rgb[1::3], rgb[2::3]):
    color = (r, g, b)
    for channel in range(3):
        if color[channel] >= 150 and all(color[channel] - color[j] > 110
                                         for j in range(3) if j != channel):
            counts[channel] += 1
assert min(counts) > 1000, counts
print("RAW_WEBRTC_PIXELS_PASS", counts)
print(json.dumps(video, indent=2))
PY

if [[ "${COMMA_RAW_WEBRTC_MEASURE:-0}" == "1" ]]; then
  kill "$sender_pid"
  wait "$sender_pid"
  sender_pid=
  python3 scripts/summarize_local_pipeline.py --directory "$stage/observations" \
    --expect ui/primary --expect wide/secondary --expect narrow/secondary
fi
