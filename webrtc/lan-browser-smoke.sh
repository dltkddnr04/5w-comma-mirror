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
for bin in ip unshare nsenter setpriv sudo timeout certutil openssl curl ffmpeg python3; do command -v "$bin" >/dev/null; done
stage="$(mktemp -d /tmp/comma-lan-browser-smoke.XXXXXX)"
trap 'rm -rf -- "$stage"' EXIT
umask 077
echo "LAN_BROWSER_PHASE build disposable sender"
(
    cd webrtc
    go build -mod=readonly -o "$stage/sender" ./cmd/mirror-integration
)
mkdir -p "$stage/isolation-home" "$stage/fixture/comma" "$stage/fixture/zoompilot"
mkdir -m 700 "$stage/private"
cp scripts/webrtc_browser_smoke.js "$stage/fixture/smoke.mjs"
cp comma/media_contract.py comma/media_ipc_v3.py "$stage/fixture/comma/"
cp zoompilot/h264_access_unit.py webrtc/lan_browser_fixture.py "$stage/fixture/zoompilot/"
cp scripts/enroll_lan_browser_ca.sh "$stage/enroll_lan_browser_ca.sh"
cp webrtc/lan-browser-processes.sh "$stage/lan-browser-processes.sh"
echo "LAN_BROWSER_PHASE create disposable TLS identity"
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 1 \
    -subj /CN=comma-lan-browser-fixture-root -addext basicConstraints=critical,CA:TRUE \
    -keyout "$stage/root.key" -out "$stage/root.pem" 2>/dev/null
openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -subj /CN=comma-lan-browser-fixture \
    -keyout "$stage/key.pem" -out "$stage/leaf.csr" 2>/dev/null
printf '%s\n' 'subjectAltName=IP:192.168.240.2' 'extendedKeyUsage=serverAuth' > "$stage/x509.ext"
openssl x509 -req -in "$stage/leaf.csr" -CA "$stage/root.pem" -CAkey "$stage/root.key" \
    -CAcreateserial -days 1 -extfile "$stage/x509.ext" -out "$stage/cert.pem" 2>/dev/null
printf '{"bind":"192.168.240.2:8769","scope":"192.168.240.0/24","interface":"smoke0","certificate":"cert.pem","private_key":"key.pem","browser_viewer":true}\n' > "$stage/lan.json"
echo "LAN_BROWSER_PHASE configure isolated network and test CA home"
# The watchdog must share the namespace supervisor's privileges, or it
# cannot guarantee termination of a stalled root-owned setup process.
sudo -n timeout --signal=TERM --kill-after=12s 165s unshare --net --mount bash -s -- \
    "$stage" "$chrome" "$node" "$(id -u)" "$(id -g)" "$HOME" <<'NAMESPACE'
set -euo pipefail
umask 077
stage=$1 chrome=$2 node=$3 uid=$4 gid=$5 user_home=$6
[[ "$uid" =~ ^[1-9][0-9]*$ && "$gid" =~ ^[0-9]+$ ]]
[[ "$user_home" == /* && "$user_home" != / && -d "$user_home" ]]
for item in "$stage" "$chrome" "$node"; do
    [[ "$item" != "$user_home/"* ]] || { echo "Fixture stage and tools must be outside the runner home mount" >&2; exit 2; }
done
mount --make-rprivate /
mount --bind "$stage/isolation-home" "$user_home"
cd "$stage"
source "$stage/lan-browser-processes.sh"
ip link set lo up
ip link add smoke0 type veth peer name smoke1
ip addr add 192.168.240.2/24 dev smoke0
ip link set smoke0 up
as_user() (
    exec setpriv --reuid="$uid" --regid="$gid" --clear-groups --no-new-privs \
        env HOME="$user_home" XDG_CONFIG_HOME="$user_home/.config" \
        XDG_DATA_HOME="$user_home/.local/share" "$@" </dev/null
)
sender_pid=
fixture_pid=
browser_ns_pid=
browser_test_pid=
cleanup() {
    trap - EXIT
    echo "LAN_BROWSER_PHASE reap fixture processes"
    local pid
    for pid in "$browser_test_pid" "$fixture_pid" "$sender_pid" "$browser_ns_pid"; do
        if [[ -n "$pid" ]]; then lan_reap_group "$pid"; fi
    done
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
lan_session_exec unshare --net sleep 200 &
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
as_browser() (
    # Restore the unprivileged runner identity without a nested sudo/PAM
    # session. Chrome keeps its standard sandbox, including its normal
    # ability to select the sandbox backend supported by the runner.
    exec nsenter -t "$browser_ns_pid" -n -- \
        setpriv --reuid="$uid" --regid="$gid" --clear-groups \
            env HOME="$user_home" XDG_CONFIG_HOME="$user_home/.config" \
            XDG_DATA_HOME="$user_home/.local/share" "$@" </dev/null
)
as_browser_background() {
    local mode=$1 fixture_dir=$2
    shift 2
    exec nsenter -t "$browser_ns_pid" -n -- \
        setpriv --reuid="$uid" --regid="$gid" --clear-groups \
        env HOME="$user_home" XDG_CONFIG_HOME="$user_home/.config" \
            XDG_DATA_HOME="$user_home/.local/share" \
            python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' \
            env CHROME_BIN="$chrome" COMMA_LAN_BROWSER_SMOKE="$mode" \
                COMMA_LAN_FIXTURE_DIR="$fixture_dir" "$@" </dev/null
}
echo "LAN_BROWSER_PHASE start sender and wait for HTTPS readiness"
as_user_background "$uid" "$gid" "$user_home" ./sender \
    --lan-config lan.json --mici-socket "$stage/private/mici.sock" &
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
echo "LAN_BROWSER_PHASE launch Chrome for untrusted certificate check"
as_browser_background untrusted "" "$node" "$stage/fixture/smoke.mjs" \
    https://192.168.240.2:8769/ &
browser_test_pid=$!
if wait "$browser_test_pid"; then
    lan_reap_group "$browser_test_pid"
    browser_test_pid=
else
    smoke_status=$?
    lan_reap_group "$browser_test_pid"
    browser_test_pid=
    exit "$smoke_status"
fi
echo "LAN_BROWSER_PHASE enroll disposable CA in isolated browser profile"
bash "$stage/enroll_lan_browser_ca.sh" "$stage/isolation-home" "$stage" "$stage/root.pem" "$uid" "$gid"
as_user_background "$uid" "$gid" "$user_home" env PYTHONPATH="$stage/fixture" \
    PYTHONDONTWRITEBYTECODE=1 python3 "$stage/fixture/zoompilot/lan_browser_fixture.py" "$stage" &
fixture_pid=$!
for ((i=0;i<50;i++)); do
    [[ -s "$stage/pair_pin" ]] && break
    kill -0 "$fixture_pid" 2>/dev/null || { echo "Synthetic pairing fixture stopped" >&2; exit 1; }
    sleep 0.1
done
[[ -s "$stage/pair_pin" ]] || { echo "Synthetic pairing PIN was not ready" >&2; exit 1; }
echo "LAN_BROWSER_PHASE launch Chrome for trusted media playback"
as_browser_background trusted "$stage" "$node" "$stage/fixture/smoke.mjs" \
    https://192.168.240.2:8769/ &
browser_test_pid=$!
if wait "$browser_test_pid"; then
    lan_reap_group "$browser_test_pid"
    browser_test_pid=
    :
else
    smoke_status=$?
    lan_reap_group "$browser_test_pid"
    browser_test_pid=
    echo "LAN_BROWSER_PHASE collect sanitized sender readiness after browser failure"
    if as_user curl -q --noproxy '*' --fail --silent --show-error --max-time 2 \
        http://127.0.0.1:8767/local/v1/readiness |
        python3 -c 'import json,sys
try:
 d=json.load(sys.stdin)
 ready=type(d.get("ready")) is bool
 connected=type(d.get("publisher_connected")) is bool
 frames=d.get("frames_published")
 age=d.get("last_frame_age_ms")
 if not ready or not connected or type(frames) is not int or (age is not None and type(age) is not int): raise ValueError()
 print("LAN_BROWSER_DIAGNOSTIC sender_readiness ready=%s publisher_connected=%s frames_published=%d last_frame_age_ms=%s error_present=%s" % (str(d["ready"]).lower(), str(d["publisher_connected"]).lower(), frames, age if age is not None else "missing", str(bool(d.get("last_error"))).lower()))
except Exception:
 print("LAN_BROWSER_DIAGNOSTIC sender_readiness unavailable")
 sys.exit(1)'; then
        :
    else
        echo "LAN_BROWSER_DIAGNOSTIC sender_readiness unavailable"
    fi
    exit "$smoke_status"
fi
NAMESPACE
