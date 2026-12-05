#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
CXX=${CXX:-c++}
OUT=${TMPDIR:-/tmp}/comma-v4l2-fake-driver-test-$$
trap 'rm -f "$OUT"' EXIT HUP INT TERM
"$CXX" -std=c++17 -O0 -g -Wall -Wextra -Werror \
  -o "$OUT" "$ROOT/native/tests/fake_driver_test.cc" -lrt
"$OUT"
