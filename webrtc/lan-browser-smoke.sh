#!/usr/bin/env bash
# Disposable Linux runner only. Trust and links exist only in private namespaces.
set -euo pipefail
if [[ "$(uname -s)" != Linux || "$(id -u)" == 0 ]]; then
    echo "LAN browser smoke requires an unprivileged Linux runner with noninteractive sudo" >&2
    exit 2
fi
cd "$(dirname "$0")/.."
chrome="${CHROME_BIN:-$(command -v google-chrome || command -v chromium || true)}"
node="$(command -v node)"
[[ -x "$chrome" ]] || { echo "Chrome with H.264 and the standard sandbox is required" >&2; exit 2; }
for bin in ip unshare nsenter sudo certutil openssl curl ffmpeg python3; do command -v "$bin" >/dev/null; done
stage="$(mktemp -d /tmp/comma-lan-browser-smoke.XXXXXX)"
trap 'rm -rf -- "$stage"' EXIT
umask 077
echo "LAN_BROWSER_PHASE build disposable sender"
(
    cd webrtc
    go build -mod=readonly -o "$stage/sender" ./cmd/mirror-integration
)
mkdir -p "$stage/isolation-home" "$stage/fixture/comma" "$stage/fixture/zoompilot"
cp scripts/webrtc_browser_smoke.js "$stage/fixture/smoke.mjs"
cp comma/media_contract.py comma/media_ipc_v3.py "$stage/fixture/comma/"
cp zoompilot/ffmpeg_backend.py webrtc/lan_browser_fixture.py "$stage/fixture/zoompilot/"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 1 \
    -subj /CN=comma-lan-browser-fixture-root -addext basicConstraints=critical,CA:TRUE \
    -keyout "$stage/root.key" -out "$stage/root.pem" 2>/dev/null
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -subj /CN=comma-lan-browser-fixture \
    -keyout "$stage/key.pem" -out "$stage/leaf.csr" 2>/dev/null
printf '%s\n' 'subjectAltName=IP:192.168.240.2' 'extendedKeyUsage=serverAuth' > "$stage/x509.ext"
openssl x509 -req -in "$stage/leaf.csr" -CA "$stage/root.pem" -CAkey "$stage/root.key" \
    -CAcreateserial -days 1 -extfile "$stage/x509.ext" -out "$stage/cert.pem" 2>/dev/null
printf '{"bind":"192.168.240.2:8769","scope":"192.168.240.0/24","interface":"smoke0","certificate":"cert.pem","private_key":"key.pem","token":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","browser_viewer":true}\n' > "$stage/lan.json"
echo "LAN_BROWSER_PHASE configure isolated network and test CA home"
sudo -n unshare --net --mount bash -s -- "$stage" "$chrome" "$node" "$(id -u)" "$HOME" <<'NAMESPACE'
set -euo pipefail
stage=$1 chrome=$2 node=$3 uid=$4 user_home=$5
[[ "$user_home" == /* && "$user_home" != / && -d "$user_home" ]]
for item in "$stage" "$chrome" "$node"; do
    [[ "$item" != "$user_home/"* ]] || { echo "Fixture stage and tools must be outside the runner home mount" >&2; exit 2; }
done
mount --make-rprivate /
mount --bind "$stage/isolation-home" "$user_home"
cd "$stage"
ip link set lo up
ip link add smoke0 type veth peer name smoke1
ip addr add 192.168.240.2/24 dev smoke0
ip link set smoke0 up
as_user() (exec sudo -n -u "#$uid" -H -- env "$@")
sender_pid=
fixture_pid=
browser_ns_pid=
cleanup() {
    for pid in "$fixture_pid" "$sender_pid" "$browser_ns_pid"; do
        if [[ -n "$pid" ]]; then kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi
    done
}
trap cleanup EXIT
unshare --net sleep 200 &
browser_ns_pid=$!
sender_ns="$(readlink /proc/self/ns/net)"
browser_ns=
for ((i=0;i<50;i++)); do
    browser_ns="$(readlink "/proc/$browser_ns_pid/ns/net" || true)"
    if [[ -n "$browser_ns" && "$browser_ns" != "$sender_ns" ]]; then break; fi
    sleep 0.1
done
[[ -n "$browser_ns" && "$browser_ns" != "$sender_ns" ]]
ip link set smoke1 netns "$browser_ns_pid"
nsenter -t "$browser_ns_pid" -n -- ip link set lo up
nsenter -t "$browser_ns_pid" -n -- ip addr add 192.168.240.3/24 dev smoke1
nsenter -t "$browser_ns_pid" -n -- ip link set smoke1 up
as_browser() (exec nsenter -t "$browser_ns_pid" -n -- sudo -n -u "#$uid" -H -- env "$@")
echo "LAN_BROWSER_PHASE wait for HTTPS readiness across veth"
as_user ./sender --lan-config lan.json &
sender_pid=$!
ready=0
for ((i=0;i<100;i++)); do
    if as_browser curl -q --noproxy '*' --cacert root.pem --fail --silent --max-time 1 https://192.168.240.2:8769/ >/dev/null; then
        ready=1
        break
    fi
    if ! kill -0 "$sender_pid" 2>/dev/null; then break; fi
    sleep 0.1
done
[[ "$ready" == 1 ]] || { echo "TLS fixture unavailable" >&2; exit 1; }
echo "LAN_BROWSER_PHASE reject the untrusted certificate"
as_browser CHROME_BIN="$chrome" COMMA_LAN_BROWSER_SMOKE=untrusted "$node" "$stage/fixture/smoke.mjs" https://192.168.240.2:8769/
echo "LAN_BROWSER_PHASE trust only the disposable fixture CA"
for nss in "$user_home/.pki/nssdb" "$user_home/.local/share/pki/nssdb"; do
    as_user mkdir -p "$nss"
    as_user certutil -N -d "sql:$nss" --empty-password
    as_user certutil -A -d "sql:$nss" -n 'Disposable Comma Mirror fixture CA' -t 'C,,' -i "$stage/root.pem"
done
as_user PYTHONPATH="$stage/fixture" PYTHONDONTWRITEBYTECODE=1 python3 "$stage/fixture/zoompilot/lan_browser_fixture.py" "$stage" &
fixture_pid=$!
echo "LAN_BROWSER_PHASE play authenticated streams and recover a stale feed"
as_browser CHROME_BIN="$chrome" COMMA_LAN_BROWSER_SMOKE=trusted COMMA_LAN_FIXTURE_DIR="$stage" \
    "$node" "$stage/fixture/smoke.mjs" https://192.168.240.2:8769/
NAMESPACE
