#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 6 ]]; then
    echo "Usage: $0 ABI LIBCOMMA_RECEIVER.so ELF_AUDIT.json VERSION VERSION_CODE NEW_OUTPUT.apk" >&2
    exit 2
fi
abi="$1"
[[ -f "$2" && -f "$3" && ! -e "$6" && ! -L "$6" ]]
native="$(cd "$(dirname "$2")" && pwd)/$(basename "$2")"
report="$(cd "$(dirname "$3")" && pwd)/$(basename "$3")"
version="$4"
code="$5"
out="$(cd "$(dirname "$6")" && pwd)/$(basename "$6")"
repo="$(cd "$(dirname "$0")/.." && pwd)"
product="$repo/android/webrtc-product"
manifest="$product/AndroidManifest.xml"
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:?Android SDK required}}"
tools="$sdk/build-tools/35.0.0"
platform="$sdk/platforms/android-35/android.jar"
for tool in aapt2 d8 zipalign; do
    [[ -x "$tools/$tool" ]] || { echo "Missing Android tool: $tools/$tool" >&2; exit 2; }
done
[[ -f "$platform" ]] || { echo "Missing Android platform 35" >&2; exit 2; }
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
cd "$repo"
verify=(--manifest "$manifest" --abi "$abi" --native "$native" --elf-report "$report"
        --version "$version" --version-code "$code")
python3 -m scripts.verify_webrtc_product_candidate "${verify[@]}"
mkdir -p "$stage/classes" "$stage/zip/lib/$abi"
viewer="$repo/android/webrtc-product/java/com/nemesis/viewer"
peer="$repo/android/native-receiver/java/com/nemesis/viewer/diagnostic"
surface="$repo/android/receiver-surface/java/com/nemesis/viewer/diagnostic"
javac --release 8 -classpath "$platform" -d "$stage/classes" \
    "$product/java/com/nemesis/viewer/MainActivity.java" \
    "$product/java/com/nemesis/viewer/diagnostic/"*.java \
    "$viewer/Discovery.java" "$viewer/FeedPlaybackState.java" "$viewer/LanOfferClient.java" "$viewer/LanPairingClient.java" "$viewer/ViewerSession.java" \
    "$peer/DiagnosticPeer.java" "$peer/NativeReceiver.java" \
    "$surface/AnnexBInput.java" "$surface/SurfaceDecoder.java"
jar cf "$stage/product.jar" -C "$stage/classes" .
"$tools/d8" --lib "$platform" --min-api 19 --output "$stage/zip" "$stage/product.jar"
"$tools/aapt2" link -I "$platform" --manifest "$manifest" --min-sdk-version 19 \
    --target-sdk-version 28 --version-code "$code" --version-name "$version" -o "$stage/product.apk"
cp "$native" "$stage/zip/lib/$abi/libcomma_receiver.so"
(cd "$stage/zip" && zip -q -0 ../product.apk classes.dex "lib/$abi/libcomma_receiver.so")
"$tools/zipalign" -f 4 "$stage/product.apk" "$stage/aligned.apk"
python3 -m scripts.verify_webrtc_product_candidate "${verify[@]}" \
    --apk "$stage/aligned.apk" --aapt2 "$tools/aapt2"
(set -o noclobber; cat "$stage/aligned.apk" > "$out")
