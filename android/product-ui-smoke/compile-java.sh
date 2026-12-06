#!/usr/bin/env bash
set -euo pipefail
[[ $# == 2 ]] || { echo "Usage: $0 OFFICIAL_API19_ANDROID.jar CLASSES_DIRECTORY" >&2; exit 2; }
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
java_bin="${JAVA_HOME:+$JAVA_HOME/bin/}"
platform="$1"
[[ -f "$platform" && -d "$2" ]]
product="$repo/android/webrtc-product/java/com/nemesis/viewer"
viewer="$repo/android/webrtc-product/java/com/nemesis/viewer"
peer="$repo/android/native-receiver/java/com/nemesis/viewer/diagnostic"
surface="$repo/android/receiver-surface/java/com/nemesis/viewer/diagnostic"
"${java_bin}javac" --release 8 -classpath "$platform" -d "$2" \
    "$here/ProductUiInstrumentation.java" "$product/MainActivity.java" "$product/diagnostic/"*.java \
    "$viewer/Discovery.java" "$viewer/FeedPlaybackState.java" "$viewer/LanOfferClient.java" "$viewer/LanPairingClient.java" "$viewer/ViewerSession.java" \
    "$peer/DiagnosticPeer.java" "$peer/NativeReceiver.java" "$surface/AnnexBInput.java" "$surface/SurfaceDecoder.java"
