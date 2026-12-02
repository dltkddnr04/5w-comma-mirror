#!/usr/bin/env bash
# Build this dependency-free application directly with the official Android SDK tools.
set -euo pipefail
cd "$(dirname "$0")/.."
sdk="${ANDROID_HOME:-${ANDROID_SDK_ROOT:?Set ANDROID_HOME to the Android SDK directory}}"
tools="$sdk/build-tools/35.0.0"
platform="$sdk/platforms/android-35/android.jar"
project=android/app/src/main
build=android/app/build/sdk-preview
mkdir -p "$build"/{generated,classes,dex,lint/src,lint/bin/classes}
cp -R "$project/java/." "$build/lint/src/"
cp -R "$project/res" "$build/lint/"
python3 - "$project/AndroidManifest.xml" "$build/lint/AndroidManifest.xml" <<'PY'
import sys
import xml.etree.ElementTree as ET

android = "http://schemas.android.com/apk/res/android"
ET.register_namespace("android", android)
tree = ET.parse(sys.argv[1])
root = tree.getroot()
root.set("package", "io.github.dltkddnr04.commamirror")
root.set(f"{{{android}}}versionCode", "1")
root.set(f"{{{android}}}versionName", "0.1.0")
root.insert(0, ET.Element("uses-sdk", {f"{{{android}}}minSdkVersion": "19",
                                     f"{{{android}}}targetSdkVersion": "28"}))
activity = root.find("application/activity")
activity.set(f"{{{android}}}name", "com.nemesis.viewer.MainActivity")
tree.write(sys.argv[2], encoding="utf-8", xml_declaration=True)
PY
"$tools/aapt2" compile --dir "$project/res" -o "$build/resources.zip"
"$tools/aapt2" link -I "$platform" --manifest "$build/lint/AndroidManifest.xml" \
    --custom-package com.nemesis.viewer --java "$build/generated" \
    -o "$build/unsigned.apk" "$build/resources.zip"
find "$project/java" "$build/generated" -name '*.java' > "$build/sources.txt"
javac --release 8 -classpath "$platform" -d "$build/classes" @"$build/sources.txt"
jar cf "$build/classes.jar" -C "$build/classes" .
"$tools/d8" --lib "$platform" --min-api 19 --output "$build/dex" "$build/classes.jar"
zip -q -j -0 "$build/unsigned.apk" "$build/dex/classes.dex"
"$tools/zipalign" -f 4 "$build/unsigned.apk" "$build/aligned.apk"
if [[ ! -f "$build/preview.p12" ]]; then
    keytool -genkeypair -keystore "$build/preview.p12" -storetype PKCS12 \
        -storepass android -keypass android -alias preview -keyalg RSA -keysize 2048 \
        -validity 3650 -dname 'CN=5W Comma Mirror Preview'
fi
"$tools/apksigner" sign --ks "$build/preview.p12" --ks-pass pass:android \
    --ks-key-alias preview --v1-signing-enabled true --min-sdk-version 19 \
    --out "$build/CommaMirror.apk" "$build/aligned.apk"
lint_tool=$(find "$sdk/cmdline-tools" -path '*/bin/lint' | sort | tail -1)
cp -R "$build/classes/." "$build/lint/bin/classes/"
"$lint_tool" --check NewApi,InlinedApi --exitcode "$build/lint"
