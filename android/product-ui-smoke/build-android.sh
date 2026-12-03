#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 2 || -e "$2" || -L "$2" ]]; then
    echo "Usage: $0 AUDITED_X86_LIBCOMMA_RECEIVER.so NEW_TEST.apk" >&2
    exit 2
fi
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
library="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:?Android SDK required}}"
tools="$sdk/build-tools/35.0.0"
platform="$sdk/platforms/android-19/android.jar"
link_platform="$sdk/platforms/android-35/android.jar"
java_bin="${JAVA_HOME:+$JAVA_HOME/bin/}"
for tool in aapt2 d8 zipalign apksigner; do
    [[ -x "$tools/$tool" ]] || { echo "Missing build tool: $tools/$tool" >&2; exit 2; }
done
for jar in "$platform" "$link_platform"; do
    [[ -f "$jar" ]] || { echo "Missing Android platform jar: $jar" >&2; exit 2; }
done
(cd "$repo" && python3 - "$library" <<'PY'
from pathlib import Path
import sys
from scripts.check_webrtc_aar import native_api
path = Path(sys.argv[1])
if not path.is_file() or path.stat().st_size > 64 * 1024 * 1024 or native_api(path.read_bytes(), "x86") != 19:
    sys.exit("Expected Android API 19 x86 receiver library")
PY
)
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/classes" "$stage/zip/lib/x86"
bash "$here/compile-java.sh" "$platform" "$stage/classes"
"${java_bin}jar" cf "$stage/test.jar" -C "$stage/classes" .
"$tools/d8" --min-api 19 --lib "$platform" --output "$stage/zip" "$stage/test.jar"
"$tools/aapt2" link -I "$link_platform" --manifest "$here/AndroidManifest.xml" \
    --min-sdk-version 19 --target-sdk-version 28 -o "$stage/test.apk"
cp "$library" "$stage/zip/lib/x86/libcomma_receiver.so"
(cd "$stage/zip" && zip -q -0 ../test.apk classes.dex lib/x86/libcomma_receiver.so)
"$tools/zipalign" -f 4 "$stage/test.apk" "$stage/aligned.apk"
"${java_bin}keytool" -genkeypair -keystore "$stage/ephemeral.p12" -storetype PKCS12 \
    -alias smoke -keyalg RSA -keysize 2048 -validity 2 -dname 'CN=Disposable Product UI Smoke' \
    -storepass ephemeral-test-only -noprompt
"$tools/apksigner" sign --min-sdk-version 19 --v1-signing-enabled true --v4-signing-enabled false \
    --ks "$stage/ephemeral.p12" --ks-pass pass:ephemeral-test-only \
    --out "$stage/signed.apk" "$stage/aligned.apk"
"$tools/apksigner" verify --min-sdk-version 19 "$stage/signed.apk"
(set -o noclobber; cat "$stage/signed.apk" > "$2")
