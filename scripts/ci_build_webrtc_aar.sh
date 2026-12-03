#!/usr/bin/env bash
# Build a local, compile-only Android 19 WebRTC library from fixed upstream sources.
# This legacy SDK is for isolated evaluation, not a production release SDK.
set -euo pipefail
[[ $# == 2 ]] || { echo "usage: $0 SCRATCH_DIR ARTIFACT_DIR" >&2; exit 2; }
[[ $(uname -s):$(uname -m) == Linux:x86_64 ]] || { echo 'Linux x86_64 required' >&2; exit 2; }
for tool in git curl python3 gcc g++ make ninja sha1sum sha256sum zip readelf; do
  command -v "$tool" >/dev/null || { echo "Missing tool: $tool" >&2; exit 2; }
done
source_rev=29fec66c776740a1b3c796fb9e427396b299f85a
depot_rev=46b5f069accc4e06df93ef943b3c7490be50058f
gn_rev=a5bcbd726ac7bd342ca6ee3e3a006478fd1f00b5
python_sha=b62c0e7937551d0cc02b8fd5cb0f544f9405bafc9a54d3808ed4594812edef43
repo="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$1" "$2"
root="$(cd "$1" && pwd)"
artifacts="$(cd "$2" && pwd)"
cd "$root"
if [[ ! -d src/.git ]]; then
  available="$(df -Pk . | awk 'NR==2 {print $4}')"
  if [[ "$available" -lt 16777216 ]]; then
    echo 'Native build requires at least 16 GiB of free scratch before checkout.' >&2
    exit 3
  fi
fi
checkout_pinned() {
  local dir=$1 url=$2 rev=$3
  if [[ ! -d "$dir/.git" ]]; then
    git init -q "$dir"
    git -C "$dir" remote add origin "$url"
  fi
  if [[ $(git -C "$dir" rev-parse HEAD 2>/dev/null || true) != "$rev" ]]; then
    git -C "$dir" fetch --depth 1 origin "$rev"
    git -C "$dir" checkout -q --detach FETCH_HEAD
  fi
  [[ $(git -C "$dir" rev-parse HEAD) == "$rev" ]]
}
checkout_pinned depot_tools https://chromium.googlesource.com/chromium/tools/depot_tools.git "$depot_rev"
checkout_pinned src https://webrtc.googlesource.com/src.git "$source_rev"
export PATH="$root/depot_tools:$PATH" DEPOT_TOOLS_UPDATE=0 GIT_TERMINAL_PROMPT=0
export TMPDIR="$root/tmp" XDG_CACHE_HOME="$root/cache" VPYTHON_VIRTUALENV_ROOT="$root/cache/vpython"
export CIPD_CACHE_DIR="$root/cache/cipd"
mkdir -p "$TMPDIR" "$XDG_CACHE_HOME" "$VPYTHON_VIRTUALENV_ROOT" "$CIPD_CACHE_DIR"
cat > .gclient <<'GCLIENT'
solutions = [{
    "name": "src",
    "url": "https://webrtc.googlesource.com/src.git",
    "deps_file": "DEPS",
    "managed": False,
    "custom_deps": {},
}]
target_os = ["android"]
target_os_only = True
GCLIENT
gclient sync --shallow --no-history --nohooks -j 4 -r "src@$source_rev"
mkdir -p src/buildtools/linux64
printf 'gn/gn/linux-amd64 git_revision:%s\n' "$gn_rev" > gn.ensure
cipd ensure -root "$root/src/buildtools/linux64" -ensure-file "$root/gn.ensure"
if [[ ! -x "$root/Python-2.7.18/python" ]]; then
  curl -fLSs --retry 2 --max-time 90 https://www.python.org/ftp/python/2.7.18/Python-2.7.18.tar.xz -o Python-2.7.18.tar.xz
  printf '%s  Python-2.7.18.tar.xz\n' "$python_sha" | sha256sum --check --strict
  tar -xJf Python-2.7.18.tar.xz
  (cd Python-2.7.18; CFLAGS='-O2 -std=gnu11' ./configure --without-ensurepip; make -j 4)
fi

cd src
export JAVA_HOME="$PWD/third_party/jdk/current"
export PATH="$root/Python-2.7.18:$JAVA_HOME/bin:$PATH"
export HOME="$root/build-home" ANDROID_SDK_HOME="$root/build-home" ANDROID_USER_HOME="$root/build-home/.android"
mkdir -p "$ANDROID_USER_HOME"
b=third_party/binutils/Linux_x64
h="$(tr -d '\r\n' < "$b/binutils.tar.bz2.sha1")"
[[ "$h" =~ ^[a-f0-9]{40}$ ]]
if [[ ! -x "$b/Release/bin/ld.gold" ]]; then
  curl -fLSs --retry 2 --max-time 120 "https://storage.googleapis.com/chromium-binutils/$h" -o "$b/binutils.tar.bz2"
  printf '%s  %s\n' "$h" "$b/binutils.tar.bz2" | sha1sum --check --strict
  mkdir -p "$b/Release"
  tar -xjf "$b/binutils.tar.bz2" -C "$b/Release" --no-same-owner --no-same-permissions
fi
python3 tools/clang/scripts/update.py
python build/linux/sysroot_scripts/install-sysroot.py --arch=amd64
python build/util/lastchange.py -o build/util/LASTCHANGE
out=out/webrtc-ci-armv7-api19
gn_args='target_os="android" target_cpu="arm" arm_version=7 android32_ndk_api_level=19 is_debug=false is_component_build=false rtc_include_tests=false use_goma=false symbol_level=0'
buildtools/linux64/gn gen "$out" --fail-on-unused-args --args="$gn_args"
# Clang 10 bundles an old libstdc++. On Ubuntu 24.04 its host linker also
# loads distro ICU, which requires newer GLIBCXX symbols. Preload only the
# distro C++ runtime for the host build processes; NDK target linkage is
# still determined by the pinned toolchain and verified below.
host_cxx="$(g++ -print-file-name=libstdc++.so.6)"
host_cxx="$(readlink -f "$host_cxx")"
case "$host_cxx" in
  /usr/lib/*|/lib/*) ;;
  *) echo "Unexpected host libstdc++ location: $host_cxx" >&2; exit 3 ;;
esac
test -f "$host_cxx"
readelf --version-info "$host_cxx" | grep -F 'Name: GLIBCXX_3.4.30' >/dev/null
LD_PRELOAD="$host_cxx" third_party/llvm-build/Release+Asserts/bin/ld.lld --version
# Resolve the system Ninja rather than depot_tools' wrapper.
PATH="$root/Python-2.7.18:$JAVA_HOME/bin:/usr/local/bin:/usr/bin:/bin:$PATH" \
  LD_PRELOAD="$host_cxx" ninja -C "$out" -j 4 sdk/android:libwebrtc sdk/android:libjingle_peerconnection_so
readelf -h "$out/libjingle_peerconnection_so.so" > "$artifacts/webrtc-armv7-elf.txt"
readelf -n "$out/libjingle_peerconnection_so.so" >> "$artifacts/webrtc-armv7-elf.txt"

stage="$(mktemp -d "$TMPDIR/aar.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/jni/armeabi-v7a"
cp sdk/android/AndroidManifest.xml "$stage/AndroidManifest.xml"
cp "$out/lib.java/sdk/android/libwebrtc.jar" "$stage/classes.jar"
cp "$out/libjingle_peerconnection_so.so" "$stage/jni/armeabi-v7a/"
cp LICENSE PATENTS AUTHORS "$artifacts/"
PATH="$PWD/buildtools/linux64:$PATH" python tools_webrtc/libs/generate_licenses.py \
  --target sdk/android:libwebrtc --target sdk/android:libjingle_peerconnection_so "$artifacts" "$out"
# Keep dependency graph/license provenance beside the compile-only artifacts.
buildtools/linux64/gn desc "$out" //sdk/android:libjingle_peerconnection_so deps --all > "$artifacts/webrtc-native-deps.txt"
aar="$artifacts/libwebrtc-armv7-api19.aar"
(cd "$stage"; zip -q "$aar" AndroidManifest.xml classes.jar jni/armeabi-v7a/libjingle_peerconnection_so.so)
digest="$(sha256sum "$aar" | awk '{print $1}')"
mkdir "$stage/verified"
python3 "$repo/scripts/check_webrtc_aar.py" "$aar" "$digest" armeabi-v7a "$stage/verified"
printf 'SDK source=%s\ndepot_tools=%s\nGN=%s\nABI=armeabi-v7a (candidate)\nJNI API=19\nEvaluation only; not a release.\n' \
  "$source_rev" "$depot_rev" "$gn_rev" > "$artifacts/webrtc-build.txt"
