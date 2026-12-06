#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 5 ]]; then
    echo "Usage: $0 LIBDATACHANNEL_CHECKOUT NDK_R25C ABI TARGET_OPENSSL_PREFIX NEW_OUTPUT_DIRECTORY" >&2
    exit 2
fi
probe="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$probe/../.." && pwd)"
upstream="$(cd "$1" && pwd)"
ndk="$(cd "$2" && pwd)"
abi="$3"
openssl="$(cd "$4" && pwd)"
case "$abi" in armeabi-v7a|x86) ;; *) exit 2 ;; esac
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:?Android SDK required}}"
platform="$sdk/platforms/android-35/android.jar"
tools="$sdk/build-tools/35.0.0"
grep -Eq '^Pkg\.Revision[[:space:]]*=[[:space:]]*25\.2\.9519653[[:space:]]*$' "$ndk/source.properties"
[[ "$(git -C "$upstream" rev-parse HEAD)" == 6b1e2e620f1e37f0eafeee702eaea0043cb305fd ]]
modules="$(git -C "$upstream" submodule status --recursive)"
[[ -n "$modules" && -z "$(printf '%s\n' "$modules" | grep '^[^ ]')" ]]
[[ -z "$(git -C "$upstream" status --porcelain --ignore-submodules=none)" ]]
grep -Eq '^#[[:space:]]*define OPENSSL_VERSION_STR "3\.6\.5"' "$openssl/include/openssl/opensslv.h"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
cmake -S "$probe" -B "$stage/native" -G Ninja -DCMAKE_DISABLE_FIND_PACKAGE_PkgConfig=TRUE -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_TOOLCHAIN_FILE="$ndk/build/cmake/android.toolchain.cmake" \
    -DANDROID_ABI="$abi" -DANDROID_PLATFORM=android-19 -DANDROID_STL=c++_static \
    -DLIBDATACHANNEL_SOURCE="$upstream" -DOPENSSL_ROOT_DIR="$openssl" -DOPENSSL_USE_STATIC_LIBS=ON \
    -DOPENSSL_INCLUDE_DIR="$openssl/include" \
    -DOPENSSL_SSL_LIBRARY="$openssl/lib/libssl.a" -DOPENSSL_CRYPTO_LIBRARY="$openssl/lib/libcrypto.a"
cmake --build "$stage/native" --target comma_receiver --parallel 4
mkdir -p "$stage/classes" "$stage/zip/lib/$abi"
viewer="$repo/android/webrtc-product/java/com/nemesis/viewer"
javac --release 8 -classpath "$platform" -d "$stage/classes" \
    "$probe/java/com/nemesis/viewer/diagnostic/"*.java \
    "$viewer/Discovery.java" "$viewer/LanOfferClient.java" "$viewer/ViewerSession.java"
jar cf "$stage/receiver.jar" -C "$stage/classes" .
"$tools/d8" --min-api 19 --lib "$platform" --output "$stage/zip" "$stage/receiver.jar"
"$tools/aapt2" link -I "$platform" --manifest "$probe/AndroidManifest.xml" \
    --min-sdk-version 19 --target-sdk-version 19 -o "$stage/receiver.apk"
cp "$stage/native/libcomma_receiver.so" "$stage/zip/lib/$abi/"
(cd "$stage/zip" && zip -q -0 ../receiver.apk classes.dex "lib/$abi/libcomma_receiver.so")
mkdir "$5"
cp "$stage/receiver.apk" "$stage/native/libcomma_receiver.so" "$5/"
