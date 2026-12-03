#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 4 ]]; then
    echo "Usage: $0 NDK_R25C LIBDATACHANNEL_CHECKOUT OPENSSL_CHECKOUT NEW_OUTPUT_DIR" >&2
    exit 2
fi
if [[ "$(uname -sm)" != "Linux x86_64" ]]; then
    echo "This build uses the official NDK r25c Linux x86_64 toolchain" >&2
    exit 2
fi
probe="$(cd "$(dirname "$0")" && pwd)"
ndk="$(cd "$1" && pwd)"
upstream="$(cd "$2" && pwd)"
openssl="$(cd "$3" && pwd)"
grep -Eq '^Pkg\.Revision[[:space:]]*=[[:space:]]*25\.2\.9519653[[:space:]]*$' "$ndk/source.properties"
[[ "$(git -C "$upstream" rev-parse HEAD)" == 6b1e2e620f1e37f0eafeee702eaea0043cb305fd ]]
[[ "$(git -C "$openssl" rev-parse HEAD)" == c8bd5a57108599ac650bbae77fcabe3109dab2e8 ]]
modules="$(git -C "$upstream" submodule status --recursive)"
[[ -n "$modules" && -z "$(printf '%s\n' "$modules" | grep '^[^ ]')" ]]
for checkout in "$upstream" "$openssl"; do
    [[ -z "$(git -C "$checkout" status --porcelain --ignore-submodules=none)" ]]
done
toolchain="$ndk/toolchains/llvm/prebuilt/linux-x86_64"
for tool in cmake ninja make perl python3; do command -v "$tool" >/dev/null; done
for tool in llvm-readelf llvm-objcopy armv7a-linux-androideabi19-clang i686-linux-android19-clang; do
    [[ -x "$toolchain/bin/$tool" ]]
done

stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT
for abi in armeabi-v7a x86; do
    case "$abi" in
        armeabi-v7a) target=android-arm; triple=arm-linux-androideabi ;;
        x86) target=android-x86; triple=i686-linux-android ;;
    esac
    prefix="$stage/$abi/openssl"
    mkdir -p "$stage/$abi/openssl-build"
    (
        cd "$stage/$abi/openssl-build"
        export ANDROID_NDK_ROOT="$ndk"
        export PATH="$toolchain/bin:$PATH"
        perl "$openssl/Configure" "$target" -D__ANDROID_API__=19 -fPIC \
            no-shared no-module no-tests no-apps no-asm no-zstd no-zlib \
            --prefix="$prefix" --libdir=lib
        make -j4 build_libs
        make install_dev
    )
    cmake -S "$probe" -B "$stage/$abi/build" -G Ninja \
        -DCMAKE_TOOLCHAIN_FILE="$ndk/build/cmake/android.toolchain.cmake" \
        -DANDROID_ABI="$abi" -DANDROID_PLATFORM=android-19 -DANDROID_STL=c++_static \
        -DCMAKE_BUILD_TYPE=Release -DCMAKE_POSITION_INDEPENDENT_CODE=ON -DCMAKE_DISABLE_FIND_PACKAGE_PkgConfig=TRUE \
        -DLIBDATACHANNEL_SOURCE="$upstream" -DOPENSSL_ROOT_DIR="$prefix" \
        -DOPENSSL_INCLUDE_DIR="$prefix/include" -DOPENSSL_USE_STATIC_LIBS=ON \
        -DOPENSSL_SSL_LIBRARY="$prefix/lib/libssl.a" \
        -DOPENSSL_CRYPTO_LIBRARY="$prefix/lib/libcrypto.a"
    cmake --build "$stage/$abi/build" --target receiver_probe --parallel 4
    python3 "$probe/check-android-elf.py" "$toolchain/bin" \
        "$toolchain/sysroot/usr/lib/$triple/19" "$abi" "$stage/$abi/build/receiver_probe"
done
mkdir "$4"
for abi in armeabi-v7a x86; do
    mkdir "$4/$abi"
    cp "$stage/$abi/build/receiver_probe" "$4/$abi/"
done
