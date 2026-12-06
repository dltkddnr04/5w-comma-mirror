#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 1 && $# != 3 ]]; then
    echo "Usage: $0 OUTPUT.apk [ABI LIBCOMMA_RECEIVER.so]" >&2
    exit 2
fi
probe="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$probe/../.." && pwd)"
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:?Android SDK required}}"
tools="$sdk/build-tools/35.0.0"
platform="$sdk/platforms/android-35/android.jar"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
mkdir "$stage/classes" "$stage/zip"
viewer="$repo/android/webrtc-product/java/com/nemesis/viewer"
native="$repo/android/native-receiver/java/com/nemesis/viewer/diagnostic"
javac --release 8 -classpath "$platform" -d "$stage/classes" \
    "$probe/java/com/nemesis/viewer/diagnostic/"*.java "$native/DiagnosticPeer.java" \
    "$native/NativeReceiver.java" "$viewer/ViewerSession.java" "$viewer/Discovery.java" "$viewer/LanOfferClient.java" \
    "$viewer/LanPairingClient.java"
jar cf "$stage/classes.jar" -C "$stage/classes" .
"$tools/d8" --min-api 19 --lib "$platform" --output "$stage/zip" "$stage/classes.jar"
flags=()
if [[ "${COMMA_LAN_FIXTURE_BUILD:-0}" == 1 ]]; then
    [[ $# == 3 ]] || { echo "LAN fixture requires the JNI library" >&2; exit 2; }
    flags+=(--debug-mode)
fi
"$tools/aapt2" link -I "$platform" --manifest "$probe/AndroidManifest.xml" \
    --min-sdk-version 19 --target-sdk-version 19 "${flags[@]}" -o "$stage/smoke.apk"
entries=(classes.dex)
if [[ $# == 3 ]]; then
    case "$2" in x86|armeabi-v7a) ;; *) exit 2 ;; esac
    entry="lib/$2/libcomma_receiver.so"
    mkdir -p "$stage/zip/lib/$2"
    cp "$3" "$stage/zip/$entry"
    entries+=("$entry")
fi
(cd "$stage/zip" && zip -q -0 ../smoke.apk "${entries[@]}")
"$tools/zipalign" -f 4 "$stage/smoke.apk" "$1"
