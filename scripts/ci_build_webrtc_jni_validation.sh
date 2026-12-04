#!/usr/bin/env bash
set -Eeuo pipefail
trap 'status=$?; printf "JNI validation failed at line %s with exit %s\n" "$LINENO" "$status" >&2; exit "$status"' ERR
repo="$(cd "$(dirname "$0")/.." && pwd)"
if [[ $# -ne 3 ]]; then
    printf 'Usage: %s ABI WORK_DIRECTORY NEW_OUTPUT_DIRECTORY (ABI: x86 or armeabi-v7a)\n' "$0" >&2
    exit 2
fi
abi="$1"
work="$2"
output="$3"
case "$abi" in
    x86) openssl_target=android-x86 ;;
    armeabi-v7a) openssl_target=android-arm ;;
    *) printf "Unsupported JNI validation ABI: %s\n" "$abi" >&2; exit 2 ;;
esac
kernel="$(uname -s)"
machine="$(uname -m)"
[[ "$kernel" == "Linux" && "$machine" == "x86_64" ]] || {
    printf 'Linux x86_64 runner required (got %s %s)\n' "$kernel" "$machine" >&2
    exit 2
}
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:?Android SDK required}}"
ndk="$sdk/ndk/25.2.9519653"
if [[ ! -r "$ndk/source.properties" ]] ||
    ! grep -Eq '^Pkg\.Revision[[:space:]]*=[[:space:]]*25\.2\.9519653[[:space:]]*$' "$ndk/source.properties"; then
    printf 'Expected Android NDK revision 25.2.9519653 in %s/source.properties\n' "$ndk" >&2
    exit 2
fi
printf 'Building JNI diagnostic ABI=%s with Android NDK 25.2.9519653\n' "$abi"
mkdir -p "$work"
work="$(cd "$work" && pwd)"
sources="$work/libdatachannel"
openssl="$work/openssl"
git clone --depth 1 --branch v0.24.6 --recurse-submodules --shallow-submodules \
    https://github.com/paullouisageneau/libdatachannel.git "$sources"
git clone --depth 1 --branch openssl-3.6.5 https://github.com/openssl/openssl.git "$openssl"
[[ "$(git -C "$sources" rev-parse HEAD)" == 6b1e2e620f1e37f0eafeee702eaea0043cb305fd ]]
[[ "$(git -C "$openssl" rev-parse HEAD)" == c8bd5a57108599ac650bbae77fcabe3109dab2e8 ]]

if [[ "$abi" == x86 ]]; then
    mkdir "$work/openssl-host"
    (
        cd "$work/openssl-host"
        perl "$openssl/Configure" linux-x86_64 no-tests no-zstd no-zlib \
            --prefix="$work/host-prefix" --libdir=lib
        make -j4
        make install_sw
    )
    LD_LIBRARY_PATH="$work/host-prefix/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" \
        bash "$repo/android/native-receiver/run-host.sh" "$sources" "$work/host-jni" "$work/host-prefix"
fi

prefix="$work/android-prefix"
mkdir "$work/openssl-android"
(
    cd "$work/openssl-android"
    export ANDROID_NDK_ROOT="$ndk"
    export PATH="$ndk/toolchains/llvm/prebuilt/linux-x86_64/bin:$PATH"
    perl "$openssl/Configure" "$openssl_target" -D__ANDROID_API__=19 -fPIC \
        no-shared no-module no-tests no-apps no-asm no-zstd no-zlib \
        --prefix="$prefix" --libdir=lib
    make -j4 build_libs
    make install_dev
)
bash "$repo/android/native-receiver/build-android.sh" "$sources" "$ndk" "$abi" "$prefix" "$work/jni"
library="$work/jni/libcomma_receiver.so"
apk="$work/surface-unsigned.apk"
COMMA_LAN_FIXTURE_BUILD=1 bash "$repo/android/receiver-surface/build-android.sh" "$apk" "$abi" "$library"
cd "$repo"
python3 -m scripts.check_webrtc_jni_elf "$library" "$ndk" "$abi" > "$work/elf.json"
python3 -m scripts.stage_webrtc_jni_evidence --abi "$abi" --native "$library" --apk "$apk" \
    --elf-report "$work/elf.json" --libdatachannel "$sources" --openssl "$openssl" \
    --ndk "$ndk" --sdk "$sdk" --output "$output"
(cd "$output" && sha256sum --strict -c SHA256SUMS)
