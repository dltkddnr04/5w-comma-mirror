#!/usr/bin/env bash
# Compile-only WebRTC APK. No production signing or existing app identity.
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
if [[ $# != 4 ]]; then
  echo "Usage: $0 VERIFIED_SDK.aar PINNED_SHA256 {armeabi-v7a|x86} OUTPUT.apk" >&2
  exit 2
fi
aar=$1
digest=$2
abi=$3
output=$4
case "$abi" in armeabi-v7a|x86) ;; *) echo "API 19 candidate requires a 32-bit ABI" >&2; exit 2;; esac
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-}}"
if [[ -z "$sdk" ]]; then
  echo "Missing Android SDK: set ANDROID_SDK_ROOT (platform 35 and build-tools 35.0.0)" >&2
  exit 2
fi
tools="$sdk/build-tools/35.0.0"
platform="$sdk/platforms/android-35/android.jar"
for dependency in "$tools/aapt2" "$tools/d8" "$tools/zipalign"; do
  [[ -x "$dependency" ]] || { echo "Missing SDK build tool: $dependency" >&2; exit 2; }
done
[[ -f "$platform" ]] || { echo "Missing SDK platform: $platform" >&2; exit 2; }
[[ -n "${JAVA_HOME:-}" && -x "$JAVA_HOME/bin/javac" ]] ||
  { echo "Set JAVA_HOME to the pinned OpenJDK 17.0.17+10 installation" >&2; exit 2; }
"$JAVA_HOME/bin/java" -version 2>&1 | grep -Eq '17\.0\.17\+10([^0-9]|$)' ||
  { echo "OpenJDK 17.0.17+10 is required" >&2; exit 2; }
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
export PATH="$JAVA_HOME/bin:$PATH"
python3 "$repo/scripts/check_webrtc_aar.py" "$aar" "$digest" "$abi" "$stage"
src="$repo/android/webrtc/src/main"
[[ -f "$src/AndroidManifest.xml" ]] || { echo "Missing candidate Android manifest" >&2; exit 2; }
python3 - "$src/AndroidManifest.xml" <<'PY'
import sys, xml.etree.ElementTree as ET
root = ET.parse(sys.argv[1]).getroot()
if root.get("package") != "io.github.dltkddnr04.commamirror.webrtccandidate":
    raise SystemExit("Refusing to package under any non-candidate app identity")
namespace = "{http://schemas.android.com/apk/res/android}"
permissions = {node.get(namespace + "name") for node in root.findall("uses-permission")}
if permissions != {"android.permission.INTERNET"}:
    raise SystemExit(f"Unexpected candidate permissions: {permissions}")
PY
mkdir "$stage/classes" "$stage/dex"
resources=()
if [[ -d "$src/res" ]]; then
  mkdir "$stage/generated"
  "$tools/aapt2" compile --dir "$src/res" -o "$stage/res.zip"
  resources=(--java "$stage/generated" "$stage/res.zip")
fi
"$tools/aapt2" link -I "$platform" --manifest "$src/AndroidManifest.xml" --min-sdk-version 19 \
  --target-sdk-version 28 -o "$stage/unsigned.apk" "${resources[@]}"
find "$src/java" -name '*.java' > "$stage/sources"
if [[ -d "$stage/generated" ]]; then find "$stage/generated" -name '*.java' >> "$stage/sources"; fi
printf '%s\n' "$repo/android/app/src/main/java/com/nemesis/viewer/FeedPlaybackState.java" >>"$stage/sources"
javac --release 8 -classpath "$platform:$stage/classes.jar" -d "$stage/classes" @"$stage/sources"
jar cf "$stage/app.jar" -C "$stage/classes" .
"$tools/d8" --lib "$platform" --min-api 19 --output "$stage/dex" "$stage/classes.jar" "$stage/app.jar"
[[ -f "$stage/dex/classes.dex" && ! -f "$stage/dex/classes2.dex" ]] ||
  { echo "API 19 candidate requires a single DEX" >&2; exit 2; }
cp "$stage/dex/classes.dex" "$stage/"
(cd "$stage" && zip -q -0 unsigned.apk classes.dex "lib/$abi/libjingle_peerconnection_so.so")
"$tools/zipalign" -f 4 "$stage/unsigned.apk" "$stage/aligned.apk"
"$tools/aapt2" dump badging "$stage/aligned.apk"
cp "$stage/aligned.apk" "$output"
echo "Unsigned compile-only APK: $output"
