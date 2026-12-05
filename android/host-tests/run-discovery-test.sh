#!/usr/bin/env bash
set -euo pipefail
repo="$(cd "$(dirname "$0")/../.." && pwd)"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
java_bin="${JAVA_HOME:+$JAVA_HOME/bin/}"
javac_bin="${java_bin}javac"
java_version="$("$javac_bin" -version 2>&1)"
if [[ "$java_version" == "javac 1.7"* ]]; then
  echo "A Java 8 or newer compiler is required (found $java_version). Set JAVA_HOME." >&2
  exit 2
fi
if "$javac_bin" --help 2>&1 | grep -q -- '--release'; then
  language_flags=(--release 8)
else
  language_flags=(-source 1.8 -target 1.8)
fi
"$javac_bin" "${language_flags[@]}" -d "$stage" \
  "$repo/android/webrtc-product/java/com/nemesis/viewer/Discovery.java" \
  "$repo/android/host-tests/com/nemesis/viewer/DiscoveryTest.java"
"${java_bin}java" -cp "$stage" com.nemesis.viewer.DiscoveryTest
