#!/usr/bin/env bash
set -euo pipefail
probe="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$probe/../.." && pwd)"
upstream="$(cd "${1:?Pass the libdatachannel checkout}" && pwd)"
build="${2:?Pass a build directory}"
openssl="${3:?Pass an OpenSSL 3.6.5 installation prefix}"
[[ "$(git -C "$upstream" rev-parse HEAD)" == 6b1e2e620f1e37f0eafeee702eaea0043cb305fd ]]
modules="$(git -C "$upstream" submodule status --recursive)"
[[ -n "$modules" && -z "$(printf '%s\n' "$modules" | grep '^[^ ]')" ]]
[[ -z "$(git -C "$upstream" status --porcelain --ignore-submodules=none)" ]]
"$openssl/bin/openssl" version | grep -E '^OpenSSL 3\.6\.5 '
cmake -S "$probe" -B "$build" -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DLIBDATACHANNEL_SOURCE="$upstream" -DOPENSSL_ROOT_DIR="$openssl"
cmake --build "$build" --target receiver_probe --parallel 4
build="$(cd "$build" && pwd)"
(cd "$repo/webrtc" && go build -mod=readonly -o "$build/annexb-dev" ./cmd/annexb-dev)
python3 "$probe/smoke.py" "$build/annexb-dev" "$build/receiver_probe"
