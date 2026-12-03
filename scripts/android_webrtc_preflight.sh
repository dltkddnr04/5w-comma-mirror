#!/usr/bin/env bash
set -euo pipefail

PINNED_REV=29fec66c776740a1b3c796fb9e427396b299f85a
API=19
SOURCE_DIR=
DEVICE_ABIS=
BUILD=0

usage() {
  cat <<'EOF'
Usage: android_webrtc_preflight.sh --source DIR --device-abis CSV [--api 19] [--build]

Checks an already-synced WebRTC source checkout. It never downloads source or
toolchains. --device-abis must come from read-only target evidence such as
ro.product.cpu.abilist. --build runs GN/Ninja only after every check passes.
EOF
}

while (($#)); do
  case "$1" in
    --source) SOURCE_DIR=${2:?missing source directory}; shift 2 ;;
    --device-abis) DEVICE_ABIS=${2:?missing device ABI list}; shift 2 ;;
    --api) API=${2:?missing API level}; shift 2 ;;
    --build) BUILD=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
done

[[ -n "$SOURCE_DIR" && -n "$DEVICE_ABIS" ]] || { usage >&2; exit 2; }
[[ "$API" == 19 ]] || { echo "only the API 19 feasibility target is supported" >&2; exit 2; }
[[ -e "$SOURCE_DIR/.git" && -f "$SOURCE_DIR/.gn" ]] || { echo "source must be an existing Git WebRTC checkout" >&2; exit 2; }
SOURCE_DIR=$(cd "$SOURCE_DIR" && pwd)
actual_rev=$(git -C "$SOURCE_DIR" rev-parse HEAD)
[[ "$actual_rev" == "$PINNED_REV" ]] || { echo "unexpected WebRTC revision: $actual_rev" >&2; exit 2; }
git -C "$SOURCE_DIR" diff --quiet HEAD -- ||
  { echo "tracked WebRTC sources differ from the pinned revision" >&2; exit 2; }

abi=
IFS=, read -r -a abis <<<"$DEVICE_ABIS"
for candidate in armeabi-v7a x86; do
  for reported in "${abis[@]}"; do
    if [[ "$candidate" == "$reported" ]]; then abi=$candidate; break 2; fi
  done
done
[[ -n "$abi" ]] || { echo "API 19 requires a reported 32-bit Android ABI (armeabi-v7a or x86)" >&2; exit 2; }
case "$abi" in
  armeabi-v7a) target_cpu=arm ;;
  x86) target_cpu=x86 ;;
esac

python3 - "$SOURCE_DIR/sdk/android/AndroidManifest.xml" <<'PY'
import sys, xml.etree.ElementTree as ET
uses = ET.parse(sys.argv[1]).getroot().find("uses-sdk")
api = uses.get("{http://schemas.android.com/apk/res/android}minSdkVersion", "") if uses is not None else ""
if not api.isdecimal() or not 1 <= int(api) <= 19:
    raise SystemExit(f"Full Android SDK manifest does not declare API <=19: {api!r}")
print(f"source_sdk_manifest_min={api}")
PY

printf 'source_revision=%s\napi=%s\ndevice_abis=%s\nselected_abi=%s\ntarget_cpu=%s\n' "$actual_rev" "$API" "$DEVICE_ABIS" "$abi" "$target_cpu"
if ((BUILD)); then
  [[ "$(uname -sm)" == "Linux x86_64" ]] ||
    { echo "Use a Linux x86_64 runner with this revision's synced Android toolchain" >&2; exit 2; }
  command -v gclient >/dev/null || { echo "Missing depot_tools gclient" >&2; exit 2; }
  [[ -f "$SOURCE_DIR/build/config/android/config.gni" ]] ||
    { echo "Missing Chromium build dependencies for the pinned checkout" >&2; exit 2; }
  out="$SOURCE_DIR/out/5w-api19-$target_cpu"
  mkdir -p "$out"
  cd "$SOURCE_DIR"
  python3 tools_webrtc/android/build_aar.py --output "$out/libwebrtc.aar" \
    --build-dir "$out/build" --arch "$abi" \
    --extra-gn-args=android32_ndk_api_level=19 --extra-gn-switches=--fail-on-unused-args
  sha256sum "$out/libwebrtc.aar"
else
  echo "Preflight only. Pass --build to build the pinned SDK targets."
fi
