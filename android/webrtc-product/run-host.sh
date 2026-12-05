#!/usr/bin/env bash
set -euo pipefail
product="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$product/../.." && pwd)"
platform="${1:?Pass the official API 19 android.jar}"
[[ -f "$platform" ]]
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
java_bin="${JAVA_HOME:+$JAVA_HOME/bin/}"
viewer="$repo/android/webrtc-product/java/com/nemesis/viewer"
peer="$repo/android/native-receiver/java/com/nemesis/viewer/diagnostic"
surface="$repo/android/receiver-surface/java/com/nemesis/viewer/diagnostic"
"${java_bin}javac" --release 8 -classpath "$platform" -d "$stage" \
    "$product/java/com/nemesis/viewer/MainActivity.java" \
    "$product/java/com/nemesis/viewer/diagnostic/"*.java \
    "$viewer/Discovery.java" "$viewer/LanOfferClient.java" "$viewer/ViewerSession.java" \
    "$peer/DiagnosticPeer.java" "$peer/NativeReceiver.java" \
    "$surface/AnnexBInput.java" "$surface/SurfaceDecoder.java" \
    "$product/tests/ProductPaneGeometryTest.java" \
    "$product/tests/ProductConnectionTest.java" \
    "$product/tests/FeedSelectorModelTest.java" \
    "$product/tests/DiscoveryLifecycleTest.java" \
    "$product/tests/ThumbnailPlanTest.java" \
    "$repo/android/host-tests/com/nemesis/viewer/ViewerSessionTest.java"
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.FeedSelectorModelTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.ProductPaneGeometryTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.DiscoveryLifecycleTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.ProductConnectionTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.ThumbnailPlanTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.ViewerSessionTest
