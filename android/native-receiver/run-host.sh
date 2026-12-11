#!/usr/bin/env bash
set -euo pipefail
probe="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$probe/../.." && pwd)"
upstream="$(cd "${1:?Pass the pinned libdatachannel checkout}" && pwd)"
build="${2:?Pass a build directory}"
openssl="${3:?Pass an OpenSSL 3.6.5 installation prefix}"
: "${JAVA_HOME:?Set JAVA_HOME to a JDK}"
[[ "$(git -C "$upstream" rev-parse HEAD)" == 6b1e2e620f1e37f0eafeee702eaea0043cb305fd ]]
modules="$(git -C "$upstream" submodule status --recursive)"
[[ -n "$modules" && -z "$(printf '%s\n' "$modules" | grep '^[^ ]')" ]]
[[ -z "$(git -C "$upstream" status --porcelain --ignore-submodules=none)" ]]
"$openssl/bin/openssl" version | grep -E '^OpenSSL 3\.6\.5 '
cmake -S "$probe" -B "$build" -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DLIBDATACHANNEL_SOURCE="$upstream" -DOPENSSL_ROOT_DIR="$openssl"
cmake --build "$build" --target comma_receiver --parallel 4
build="$(cd "$build" && pwd)"
mkdir -p "$build/classes"
java_dir="$probe/java/com/nemesis/viewer/diagnostic"
viewer="$repo/android/webrtc-product/java/com/nemesis/viewer"
"$JAVA_HOME/bin/javac" --release 8 -d "$build/classes" \
    "$java_dir/NativeReceiver.java" "$java_dir/JniReceiveSmoke.java" \
    "$probe/tests/H264CapabilityPolicyTest.java" \
    "$viewer/Discovery.java" "$viewer/LanOfferClient.java" "$viewer/ViewerSession.java" \
    "$repo/android/host-tests/com/nemesis/viewer/ViewerSessionTest.java"
"$JAVA_HOME/bin/java" -cp "$build/classes" com.nemesis.viewer.ViewerSessionTest
"$JAVA_HOME/bin/java" -cp "$build/classes" com.nemesis.viewer.diagnostic.H264CapabilityPolicyTest
cat > "$build/java-receiver" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
base="$(cd "$(dirname "$0")" && pwd)"
exec "$JAVA_HOME/bin/java" -Djava.library.path="$base" -cp "$base/classes" \
    com.nemesis.viewer.diagnostic.JniReceiveSmoke
SH
chmod +x "$build/java-receiver"
(cd "$repo/webrtc" && go build -mod=readonly -o "$build/annexb-dev" ./cmd/annexb-dev)
python3 "$repo/android/native-receiver-probe/smoke.py" "$build/annexb-dev" "$build/java-receiver"
