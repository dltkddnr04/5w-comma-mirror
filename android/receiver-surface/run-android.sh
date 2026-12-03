#!/usr/bin/env bash
set -euo pipefail
apk="${1:?Usage: $0 TEST-SIGNED.apk emulator-SERIAL}"
serial="${2:?Explicit API 19 emulator serial required}"
[[ -f "$apk" && "$serial" =~ ^emulator-[0-9]+$ ]]
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:?Android SDK required}}"
tools="$sdk/build-tools/35.0.0"
package=io.github.dltkddnr04.commamirror.receiversurfacesmoke
metadata="$("$tools/aapt2" dump badging "$apk")"
grep -q "^package: name='$package'" <<< "$metadata"
"$tools/apksigner" verify --min-sdk-version 19 "$apk"
device=(adb -s "$serial")
property() { "${device[@]}" shell getprop "$1" | tr -d '\r'; }
[[ "$(property ro.kernel.qemu)" == 1 && "$(property ro.build.version.sdk)" == 19 ]]
[[ "$(property sys.boot_completed)" == 1 ]]
framework="$( "${device[@]}" shell pm list packages android | tr -d '\r')"
grep -Fxq 'package:android' <<< "$framework"
existing="$( "${device[@]}" shell pm list packages "$package" | tr -d '\r')"
if grep -Fxq "package:$package" <<< "$existing"; then
    echo 'Refusing to replace an existing diagnostic package' >&2
    exit 2
fi
install="$("${device[@]}" install "$apk" | tr -d '\r')"
grep -Fxq Success <<< "$install"
trap '"${device[@]}" uninstall "$package" >/dev/null 2>&1 || true' EXIT
python3 - "$serial" "$package" <<'PY'
import subprocess
import sys

serial, package = sys.argv[1:]
instrumentation = package + "/com.nemesis.viewer.diagnostic.SurfaceInstrumentation"
result = subprocess.run(["adb", "-s", serial, "shell", "am", "instrument", "-r", "-w", instrumentation],
                        text=True, capture_output=True, timeout=45)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
if result.returncode or not {"ANDROID_SURFACE_REATTACH_PASS", "INSTRUMENTATION_CODE: -1"}.issubset(
        result.stdout.splitlines()):
    sys.exit("Android Surface smoke did not pass")
PY
