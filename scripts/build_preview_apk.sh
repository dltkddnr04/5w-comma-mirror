#!/usr/bin/env bash
# Build this dependency-free application directly with the official Android SDK tools.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
project=android/app/src/main
build=android/app/build/sdk-preview
apk="$build/CommaMirror.apk"
signed_tmp="$build/CommaMirror.apk.tmp"
mkdir -p "$build"
# Never leave a prior or partially signed artifact looking like this build passed.
rm -f "$apk" "$signed_tmp"
cleanup_on_failure() {
    local status=$?
    trap - EXIT
    if [[ $status -ne 0 ]]; then
        rm -f "$apk" "$signed_tmp"
    fi
    exit "$status"
}
trap cleanup_on_failure EXIT
sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-}}"
if [[ -z "$sdk" ]]; then
    echo 'Set ANDROID_HOME to the Android SDK directory' >&2
    exit 1
fi
tools="$sdk/build-tools/35.0.0"
platform="$sdk/platforms/android-35/android.jar"
keystore="${ANDROID_SIGNING_KEYSTORE:-secrets/comma-mirror-release.jks}"
for variable in ANDROID_SIGNING_STORE_PASSWORD ANDROID_SIGNING_KEY_ALIAS ANDROID_SIGNING_KEY_PASSWORD; do
    if [[ -z "${!variable:-}" ]]; then
        echo "Set $variable to sign the release APK" >&2
        exit 1
    fi
done
fingerprint_file=android/release-cert-sha256.txt

if [[ ! -f "$keystore" ]]; then
    echo "Signing keystore not found: $keystore" >&2
    exit 1
fi
if [[ ! -f "$fingerprint_file" ]]; then
    echo "Expected release certificate fingerprint not found: $fingerprint_file" >&2
    exit 1
fi
expected_fingerprint=$(<"$fingerprint_file")
if [[ ! "$expected_fingerprint" =~ ^[0-9a-f]{64}$ ]]; then
    echo "Expected fingerprint must be 64 lowercase hexadecimal characters" >&2
    exit 1
fi

mkdir -p "$build"/{generated,classes,dex,lint/src,lint/bin/classes}
cp -R "$project/java/." "$build/lint/src/"
cp -R "$project/res" "$build/lint/"
python3 - "$project/AndroidManifest.xml" "$build/lint/AndroidManifest.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

android = "http://schemas.android.com/apk/res/android"
ET.register_namespace("android", android)
tree = ET.parse(sys.argv[1])
root = tree.getroot()
root.set("package", "io.github.dltkddnr04.commamirror")
root.set(f"{{{android}}}versionCode", "2")
root.set(f"{{{android}}}versionName", "0.1.0-preview.2")
root.insert(0, ET.Element("uses-sdk", {f"{{{android}}}minSdkVersion": "19",
                                     f"{{{android}}}targetSdkVersion": "28"}))
activity = root.find("application/activity")
activity.set(f"{{{android}}}name", "com.nemesis.viewer.MainActivity")
tree.write(sys.argv[2], encoding="utf-8", xml_declaration=True)
PY
"$tools/aapt2" compile --dir "$project/res" -o "$build/resources.zip"
"$tools/aapt2" link -I "$platform" --manifest "$build/lint/AndroidManifest.xml" \
    --custom-package com.nemesis.viewer --java "$build/generated" \
    -o "$build/unsigned.apk" "$build/resources.zip"
find "$project/java" "$build/generated" -name '*.java' > "$build/sources.txt"
javac --release 8 -classpath "$platform" -d "$build/classes" @"$build/sources.txt"
jar cf "$build/classes.jar" -C "$build/classes" .
"$tools/d8" --lib "$platform" --min-api 19 --output "$build/dex" "$build/classes.jar"
zip -q -j -0 "$build/unsigned.apk" "$build/dex/classes.dex"
"$tools/zipalign" -f 4 "$build/unsigned.apk" "$build/aligned.apk"
"$tools/apksigner" sign --ks "$keystore" \
    --ks-pass env:ANDROID_SIGNING_STORE_PASSWORD \
    --ks-key-alias "$ANDROID_SIGNING_KEY_ALIAS" \
    --key-pass env:ANDROID_SIGNING_KEY_PASSWORD \
    --v1-signing-enabled true --min-sdk-version 19 \
    --out "$signed_tmp" "$build/aligned.apk" >/dev/null 2>&1 || {
        echo "APK signing failed; check the signing keystore and configured credentials" >&2
        exit 1
    }

verify_log="$build/apk-verify.log"
if ! "$tools/apksigner" verify --verbose --print-certs --min-sdk-version 19 \
        "$signed_tmp" >"$verify_log" 2>&1; then
    echo "Signed APK verification failed" >&2
    exit 1
fi
signer_count=$(grep -Ec '^Signer #[0-9]+ certificate SHA-256 digest:' "$verify_log" || true)
actual_fingerprint=$(sed -n 's/^Signer #1 certificate SHA-256 digest: //p' "$verify_log" \
    | tr -d ':[:space:]' | tr '[:upper:]' '[:lower:]')
if [[ "$signer_count" != 1 || "$actual_fingerprint" != "$expected_fingerprint" ]]; then
    echo "Signed APK certificate does not match the expected single release signer" >&2
    exit 1
fi
if ! grep -Fxq 'Verified using v1 scheme (JAR signing): true' "$verify_log"; then
    echo "Signed APK is missing a valid v1 signature for API 19" >&2
    exit 1
fi
mv "$signed_tmp" "$apk"
lint_tool=$(find "$sdk/cmdline-tools" -path '*/bin/lint' | sort | tail -1)
cp -R "$build/classes/." "$build/lint/bin/classes/"
"$lint_tool" --check NewApi,InlinedApi --exitcode "$build/lint"
