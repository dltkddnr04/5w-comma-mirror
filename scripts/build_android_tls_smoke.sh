#!/usr/bin/env bash
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
out="${1:?Usage: build_android_tls_smoke.sh OUTPUT.apk}"
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:?Android SDK required}}"
tools="$sdk/build-tools/35.0.0"
platform="$sdk/platforms/android-35/android.jar"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
mkdir "$stage/classes"
javac --release 8 -classpath "$platform" -d "$stage/classes" \
  "$repo/android/webrtc-product/java/com/nemesis/viewer/Discovery.java" "$repo/android/webrtc-product/java/com/nemesis/viewer/LanOfferClient.java" \
  "$repo/android/tls-smoke/TlsSmoke.java"
jar cf "$stage/classes.jar" -C "$stage/classes" .
"$tools/d8" --lib "$platform" --min-api 19 --output "$stage" "$stage/classes.jar"
"$tools/aapt2" link -I "$platform" --manifest "$repo/android/tls-smoke/AndroidManifest.xml" \
  --min-sdk-version 19 --target-sdk-version 19 -o "$stage/smoke.apk"
(cd "$stage" && zip -q -0 smoke.apk classes.dex)
cp "$stage/smoke.apk" "$out"
