#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
SRC="$ROOT/native/v4l2_encoder_helper.cc"
OUT="$ROOT/native/build/msm-v4l2-encoder-helper"
TARGET_ONLY=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --target-only) TARGET_ONLY=1 ;;
    --output) shift; [ "$#" -gt 0 ] || exit 2; OUT=$1 ;;
    *) echo "usage: $0 [--target-only] [--output PATH]" >&2; exit 2 ;;
  esac
  shift
done
CXX=${CXX:-c++}
READELF=${READELF:-readelf}
mkdir -p "$(dirname -- "$OUT")"
"$CXX" -std=c++17 -O2 -Wall -Wextra -Werror -static-libstdc++ -static-libgcc \
  -Wl,-z,relro,-z,now -o "$OUT" "$SRC" -lrt
chmod 0755 "$OUT"
file "$OUT"
needed=$($READELF -d "$OUT" | sed -n 's/.*Shared library: \[\([^]]*\)\].*/\1/p')
printf '%s\n' "$needed" | while IFS= read -r lib; do
  case "$lib" in
    ""|libc.so.6|libm.so.6|librt.so.1|libpthread.so.0|ld-linux-aarch64.so.1|ld-linux-x86-64.so.2) ;;
    *) echo "unsupported dynamic dependency: $lib" >&2; exit 1 ;;
  esac
done
echo "native_v4l2_dynamic_dependencies_begin"
printf '%s\n' "$needed"
echo "native_v4l2_dynamic_dependencies_end"
if [ "$TARGET_ONLY" -eq 1 ]; then
  "$READELF" -h "$OUT" | grep -q 'Machine:.*AArch64' || {
    echo "target-only build is not an AArch64 ELF" >&2
    exit 1
  }
else
  if "$OUT" --help >/dev/null 2>&1; then
    echo "unexpected helper accepted --help" >&2
    exit 1
  else
    status=$?
    test "$status" -eq 2 || exit "$status"
  fi
fi
echo "native_v4l2_build_complete=$OUT"
