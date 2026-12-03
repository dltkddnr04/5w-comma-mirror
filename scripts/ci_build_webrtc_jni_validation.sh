#!/usr/bin/env bash
set -euo pipefail
repo="$(cd "$(dirname "$0")/.." && pwd)"
abi="${1:?Usage: $0 {x86|armeabi-v7a} WORK_DIRECTORY NEW_OUTPUT_DIRECTORY}"
work="${2:?Pass a writable work directory}"
output="${3:?Pass a new output directory}"
case "$abi" in
    x86) openssl_target=android-x86 ;;
    armeabi-v7a) openssl_target=android-arm ;;
    *) exit 2 ;;
esac
[[ "$(uname -sm)" == "Linux x86_64" ]] || { echo "Linux x86_64 runner required" >&2; exit 2; }
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:?Android SDK required}}"
ndk="$sdk/ndk/25.2.9519653"
grep -Eq '^Pkg\.Revision[[:space:]]*=[[:space:]]*25\.2\.9519653[[:space:]]*$' "$ndk/source.properties"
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
