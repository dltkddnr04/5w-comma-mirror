#!/usr/bin/env bash
set -euo pipefail
apk="${1:?Usage: run_android_mediacodec_smoke.sh SMOKE.apk emulator-SERIAL}"
serial="${2:?Explicit API 19 emulator serial required}"
[[ -f "$apk" && "$serial" =~ ^emulator-[0-9]+$ ]]
device=(adb -s "$serial")
property() { "${device[@]}" shell getprop "$1" | tr -d '\r'; }
[[ "$(property ro.kernel.qemu)" == 1 && "$(property ro.build.version.sdk)" == 19 ]]
stage="$(mktemp -d)"
remote="/data/local/tmp/comma-codec-${stage##*/}"
[[ "$remote" =~ ^/data/local/tmp/comma-codec-[a-zA-Z0-9.]+$ ]]
trap 'rm -rf "$stage"' EXIT
"${device[@]}" shell mkdir "$remote"
trap '"${device[@]}" shell rm -rf "$remote" >/dev/null 2>&1 || true; rm -rf "$stage"' EXIT
"${device[@]}" shell chmod 700 "$remote"
"${device[@]}" push "$apk" "$remote/smoke.apk"
python3 - "$serial" "$remote" <<'PY'
import subprocess
import sys

serial, remote = sys.argv[1:]
wrapper = (
    f"echo $$ > {remote}/pid; exec dalvikvm -cp {remote}/smoke.apk "
    "com.nemesis.viewer.diagnostic.MediaCodecSmoke"
)
device = ["adb", "-s", serial, "shell"]
try:
    result = subprocess.run([*device, wrapper], text=True, capture_output=True, timeout=30)
except subprocess.TimeoutExpired:
    pid = subprocess.check_output([*device, f"cat {remote}/pid"], text=True, timeout=5).strip()
    if pid.isascii() and pid.isdigit() and int(pid) > 1:
        subprocess.run([*device, "kill", "-9", pid], timeout=5, check=False)
    sys.exit("Android MediaCodec smoke timed out")
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
if result.returncode or "ANDROID_MEDIACODEC_SMOKE_PASS 64x48" not in result.stdout.splitlines():
    sys.exit("Android MediaCodec smoke did not pass")
PY
