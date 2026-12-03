#!/usr/bin/env bash
set -euo pipefail
out="${1:?Usage: run-android-probe.sh BUILD_OUTPUT emulator-SERIAL}"
serial="${2:?Specify an API 19 x86 emulator}"
[[ "$serial" =~ ^emulator-[0-9]+$ ]]
[[ -f "$out/receiver.apk" && -f "$out/libcomma_receiver.so" ]]
device=(adb -s "$serial")
property() { "${device[@]}" shell getprop "$1" | tr -d '\r'; }
[[ "$(property ro.kernel.qemu)" == 1 && "$(property ro.build.version.sdk)" == 19 ]]
[[ "$(property ro.product.cpu.abi)" == x86 ]]
stage="$(mktemp -d)"
remote="/data/local/tmp/comma-jni-${stage##*/}"
trap 'rm -rf "$stage"' EXIT
"${device[@]}" shell mkdir "$remote"
trap '"${device[@]}" shell rm -rf "$remote" >/dev/null 2>&1 || true; rm -rf "$stage"' EXIT
"${device[@]}" shell chmod 700 "$remote"
"${device[@]}" push "$out/receiver.apk" "$out/libcomma_receiver.so" "$remote/"
python3 - "$serial" "$remote" <<'PY'
import subprocess
import sys

serial, remote = sys.argv[1:]
launch = (f"echo $$ > {remote}/pid; exec dalvikvm -Djava.library.path={remote} "
          f"-cp {remote}/receiver.apk com.nemesis.viewer.diagnostic.JniReceiveSmoke --probe")
device = ["adb", "-s", serial, "shell"]
try:
    result = subprocess.run([*device, launch], text=True, capture_output=True, timeout=20)
except subprocess.TimeoutExpired:
    pid = subprocess.check_output([*device, f"cat {remote}/pid"], text=True, timeout=5).strip()
    if pid.isascii() and pid.isdigit() and int(pid) > 1:
        subprocess.run([*device, "kill", "-9", pid], timeout=5, check=False)
    sys.exit("Android JNI receiver probe timed out")
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
if result.returncode or "ANDROID_JNI_RECEIVER_PROBE_PASS" not in result.stdout.splitlines():
    sys.exit("Android JNI receiver probe did not pass")
PY
