#!/usr/bin/env bash
set -euo pipefail
product="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$product/../.." && pwd)"
platform="${1:?Pass the official API 19 android.jar}"
[[ -f "$platform" ]]
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
command -v openssl >/dev/null
openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 2 \
    -subj /CN=viewer-enrollment-fixture \
    -addext subjectAltName=IP:192.168.25.43,IP:192.168.25.44 \
    -keyout "$stage/viewer-fixture.key" -out "$stage/viewer-cert.pem" \
    >/dev/null 2>&1
openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 2 \
    -subj /CN=wrong-viewer-enrollment-fixture \
    -addext subjectAltName=IP:192.168.25.45 \
    -keyout "$stage/wrong-san-fixture.key" -out "$stage/wrong-san-cert.pem" \
    >/dev/null 2>&1
chmod 600 "$stage"/viewer-fixture.key "$stage"/wrong-san-fixture.key
java_bin="${JAVA_HOME:+$JAVA_HOME/bin/}"
viewer="$repo/android/webrtc-product/java/com/nemesis/viewer"
peer="$repo/android/native-receiver/java/com/nemesis/viewer/diagnostic"
surface="$repo/android/receiver-surface/java/com/nemesis/viewer/diagnostic"
"${java_bin}javac" --release 8 -classpath "$platform" -d "$stage" \
    "$product/java/com/nemesis/viewer/MainActivity.java" \
    "$product/java/com/nemesis/viewer/diagnostic/"*.java \
    "$viewer/Discovery.java" "$viewer/FeedPlaybackState.java" "$viewer/LanOfferClient.java" "$viewer/LanPairingClient.java" "$viewer/ViewerSession.java" \
    "$peer/DiagnosticPeer.java" "$peer/NativeReceiver.java" \
    "$surface/AnnexBInput.java" "$surface/SurfaceDecoder.java" \
    "$product/tests/ProductPaneGeometryTest.java" \
    "$product/tests/ProductConnectionTest.java" \
    "$product/tests/LanPairingContractTest.java" \
    "$product/tests/ViewerEnrollmentFileTest.java" \
    "$product/tests/FeedSelectorModelTest.java" \
    "$product/tests/DiscoveryLifecycleTest.java" \
    "$product/tests/EndpointRecoveryTest.java" \
    "$product/tests/ThumbnailPlanTest.java" \
    "$product/tests/ProductWindowContractTest.java" \
    "$repo/android/host-tests/com/nemesis/viewer/ViewerSessionTest.java" \
    "$repo/android/host-tests/com/nemesis/viewer/FeedPlaybackStateTest.java"
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.FeedSelectorModelTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.ProductPaneGeometryTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.DiscoveryLifecycleTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.EndpointRecoveryTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.ProductConnectionTest \
    "$stage/viewer-cert.pem" "$stage/wrong-san-cert.pem"
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.LanPairingContractTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.ViewerEnrollmentFileTest \
    "$stage/viewer-cert.pem" "$stage/wrong-san-cert.pem"
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.ThumbnailPlanTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.diagnostic.ProductWindowContractTest \
    "$product/AndroidManifest.xml" \
    "$product/java/com/nemesis/viewer/diagnostic/ProductViewerActivity.java"
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.ViewerSessionTest
"${java_bin}java" -cp "$stage:$platform" com.nemesis.viewer.FeedPlaybackStateTest
