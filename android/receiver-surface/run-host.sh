#!/usr/bin/env bash
set -euo pipefail
probe="$(cd "$(dirname "$0")" && pwd)"
source="$probe/java/com/nemesis/viewer/diagnostic"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
java_bin="${JAVA_HOME:+$JAVA_HOME/bin/}"
"${java_bin}javac" --release 8 -d "$stage" "$source/AnnexBInput.java" \
    "$source/FixtureBytes.java" "$probe/tests/AnnexBInputTest.java"
"${java_bin}java" -cp "$stage" com.nemesis.viewer.diagnostic.AnnexBInputTest
"${CXX:-c++}" -std=c++17 -Wall -Wextra -Werror -I "$probe/../native-receiver" \
    "$probe/tests/access_unit_queue_test.cpp" -o "$stage/queue-test"
"$stage/queue-test"
