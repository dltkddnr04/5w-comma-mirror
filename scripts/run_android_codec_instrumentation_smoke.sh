#!/usr/bin/env bash
set -euo pipefail
apk="${1:?Usage: run_android_codec_instrumentation_smoke.sh UNSIGNED.apk emulator-SERIAL}"
serial="${2:?Explicit API 19 emulator serial required}"
[[ -f "$apk" && "$serial" =~ ^emulator-[0-9]+$ ]]
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:?Android SDK required}}"
signer="$sdk/build-tools/35.0.0/apksigner"
[[ -x "$signer" ]]
dev=(adb -s "$serial")
property() { "${dev[@]}" shell getprop "$1" | tr -d '\r'; }
[[ "$(property ro.kernel.qemu)" == 1 && "$(property ro.build.version.sdk)" == 19 ]]
[[ "$(property sys.boot_completed)" == 1 ]]
pkg=io.github.dltkddnr04.commamirror.mediacodecsmoke
[[ -z "$("${dev[@]}" shell pm path "$pkg" | tr -d '\r')" ]] || {
    echo 'Refusing to overwrite an existing diagnostic package' >&2; exit 2;
}
tmp="$(mktemp -d)"
installed=0
cleanup() {
    if [[ "$installed" == 1 ]]; then "${dev[@]}" uninstall "$pkg" >/dev/null 2>&1 || true; fi
    rm -rf "$tmp"
}
trap cleanup EXIT
keytool -genkeypair -alias ephemeral -keyalg RSA -keysize 2048 \
    -dname "CN=Ephemeral MediaCodec fixture" -validity 1 -storetype PKCS12 \
    -keystore "$tmp/test.p12" -storepass temporaryfixture
"$signer" sign --ks "$tmp/test.p12" --ks-pass pass:temporaryfixture \
    --v1-signing-enabled true --out "$tmp/test.apk" "$apk"
"$signer" verify --min-sdk-version 19 "$tmp/test.apk"
"${dev[@]}" install "$tmp/test.apk" | tee "$tmp/install"
tr -d '\r' < "$tmp/install" | grep -Fxq 'Success'
installed=1
python3 - "$serial" "$pkg" "$tmp/result" <<'PY'
import pathlib
import subprocess
import sys
serial, package, out = sys.argv[1:]
result = subprocess.run(["adb", "-s", serial, "shell", "am", "instrument", "-r", "-w",
    package + "/com.nemesis.viewer.diagnostic.CodecSmokeInstrumentation"],
    text=True, capture_output=True, timeout=90)
print(result.stdout, end="")
print(result.stderr, end="", file=sys.stderr)
pathlib.Path(out).write_text(result.stdout)
if result.returncode or not {
    "ANDROID_MEDIACODEC_INSTRUMENTATION_PASS 64x48",
    "INSTRUMENTATION_CODE: -1",
}.issubset(result.stdout.splitlines()):
    sys.exit("Android MediaCodec instrumentation failed")
PY
