#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
jdk_bin="${JAVA_HOME:+$JAVA_HOME/bin/}"
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
for name in local other; do
    "${jdk_bin}keytool" -genkeypair -alias local -keyalg RSA -keysize 2048 \
        -dname "CN=$name" -ext SAN=IP:127.0.0.1 -validity 1 \
        -storetype PKCS12 -keystore "$tmp/$name.p12" -storepass fixture
done
"${jdk_bin}javac" --release 8 -d "$tmp" \
    webrtc-product/java/com/nemesis/viewer/Discovery.java \
    webrtc-product/java/com/nemesis/viewer/LanOfferClient.java \
    webrtc-product/java/com/nemesis/viewer/LanPairingClient.java
"${jdk_bin}javac" -cp "$tmp" -d "$tmp" host-tests/com/nemesis/viewer/LanOfferClientTest.java
"${jdk_bin}java" -Dsun.net.http.allowRestrictedHeaders=true -cp "$tmp" \
    com.nemesis.viewer.LanOfferClientTest "$tmp/local.p12" "$tmp/other.p12"
