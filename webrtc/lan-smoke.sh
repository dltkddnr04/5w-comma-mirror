#!/usr/bin/env bash
set -euo pipefail

if [ "$(uname -s)" != Linux ]; then
    echo "LAN smoke requires Linux with unshare and iproute2" >&2
    exit 1
fi

discovery=0
case "${1:-}" in
    "") ;;
    --discovery) discovery=1 ;;
    *) echo "Usage: $0 [--discovery]" >&2; exit 2 ;;
esac

cd "$(dirname "$0")"
umask 077
smoke_dir=$(mktemp -d)
trap 'rm -rf -- "$smoke_dir"' EXIT
export COMMA_LAN_SMOKE_DIR="$smoke_dir"
go build -mod=readonly -o "$smoke_dir/sender" ./cmd/mirror-integration
go test -mod=readonly -c -o "$smoke_dir/smoke" ./cmd/mirror-integration
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 1 \
    -subj /CN=comma-lan-smoke -addext subjectAltName=IP:192.168.240.2 \
    -keyout "$smoke_dir/key.pem" -out "$smoke_dir/cert.pem"
printf '{"bind":"192.168.240.2:8769","scope":"192.168.240.0/24","interface":"smoke0","certificate":"cert.pem","private_key":"key.pem"}\n' > "$smoke_dir/lan.json"
mkdir -m 700 "$smoke_dir/private"
cd "$smoke_dir"
if [ "$(id -u)" -eq 0 ]; then
    namespace=(unshare --net)
else
    command -v sudo >/dev/null 2>&1 || { echo "LAN smoke needs root or sudo to create an isolated network namespace" >&2; exit 1; }
    namespace=(sudo --preserve-env=COMMA_LAN_SMOKE_DIR -n unshare --net)
fi
"${namespace[@]}" sh -eu -c '
    sender_pid=
    publisher_pid=
    client_ns_pid=
    cleanup() {
        status=$?
        trap - EXIT
        for pid in "$client_ns_pid" "$publisher_pid" "$sender_pid"; do
            if [ -n "$pid" ]; then
                kill "$pid" 2>/dev/null || true
                wait "$pid" 2>/dev/null || true
            fi
        done
        if [ "$status" -ne 0 ]; then
            for log in sender.log publisher.log; do
                if [ -f "$log" ]; then
                    echo "LAN fixture $log"
                    cat "$log"
                fi
            done
        fi
        exit "$status"
    }
    trap cleanup EXIT
    trap "exit 130" INT
    trap "exit 143" TERM
    as_runner() (
        if [ "$runner_uid" -ne 0 ]; then
            exec setpriv --reuid="$runner_uid" --regid="$runner_gid" --clear-groups --no-new-privs "$@"
        fi
        exec "$@"
    )
    runner_uid=$1 runner_gid=$2 smoke_dir=$4
    export COMMA_LAN_DISCOVERY_SMOKE="$3"

    # Neither namespace has a default route. Move the peer before assigning
    # addresses so each routing table has only one end of the test subnet.
    ip link set lo up
    ip link add smoke0 type veth peer name smoke1
    unshare --net sleep 60 &
    client_ns_pid=$!
    sender_ns=$(readlink /proc/self/ns/net)
    client_ns=
    for attempt in $(seq 1 50); do
        client_ns=$(readlink "/proc/$client_ns_pid/ns/net" 2>/dev/null || true)
        if [ -n "$client_ns" ] && [ "$client_ns" != "$sender_ns" ]; then break; fi
        sleep 0.1
    done
    [ -n "$client_ns" ] && [ "$client_ns" != "$sender_ns" ]
    ip link set smoke1 netns "$client_ns_pid"
    ip addr add 192.168.240.2/24 brd + dev smoke0
    ip link set smoke0 up
    nsenter -t "$client_ns_pid" -n -- ip link set lo up
    nsenter -t "$client_ns_pid" -n -- ip addr add 192.168.240.3/24 brd + dev smoke1
    nsenter -t "$client_ns_pid" -n -- ip link set smoke1 up

    # An omitted broadcast attribute can make .255 resolve as ordinary
    # unicast. Explicitly require broadcast egress and routed reply ingress.
    broadcast=$(nsenter -t "$client_ns_pid" -n -- ip -4 route get 192.168.240.255 from 192.168.240.3)
    reply=$(ip -4 route get 192.168.240.3 from 192.168.240.2)
    case "$broadcast" in
        "broadcast 192.168.240.255 from 192.168.240.3 dev smoke1 "*) ;;
        *) echo "Missing directed broadcast route: $broadcast" >&2; exit 1 ;;
    esac
    case "$reply" in
        "192.168.240.3 from 192.168.240.2 dev smoke0 "*) ;;
        *) echo "Missing veth reply route: $reply" >&2; exit 1 ;;
    esac
    echo "LAN_TEST_ROUTE sender=$sender_ns client=$client_ns"
    echo "LAN_TEST_BROADCAST $broadcast"
    echo "LAN_TEST_REPLY $reply"

    # Only the fixture processes below run unprivileged. CMIP stays on
    # sender loopback. The separate client sees only private LAN endpoints.
    as_runner env COMMA_MICI_SOCKET="$smoke_dir/private/mici.sock" ./sender \
        --lan-config lan.json --mici-socket "$smoke_dir/private/mici.sock" >sender.log 2>&1 &
    sender_pid=$!
    as_runner env COMMA_LAN_PUBLISHER_SMOKE=1 ./smoke \
        -test.run "^TestLANCommandPublisher$" -test.v -test.timeout=30s >publisher.log 2>&1 &
    publisher_pid=$!
    if [ "$runner_uid" -ne 0 ]; then
        nsenter -t "$client_ns_pid" -n -- \
            setpriv --reuid="$1" --regid="$2" --clear-groups --no-new-privs \
            env COMMA_MICI_SOCKET="$smoke_dir/private/mici.sock" \
            ./smoke -test.run "^TestLANCommandSmoke$" -test.v -test.timeout=30s
    else
        nsenter -t "$client_ns_pid" -n -- \
            env COMMA_MICI_SOCKET="$smoke_dir/private/mici.sock" \
            ./smoke -test.run "^TestLANCommandSmoke$" -test.v -test.timeout=30s
    fi
    wait "$publisher_pid"
    publisher_pid=
    grep -Fx LAN_LOOPBACK_PUBLISHER_PASS publisher.log
' lan-smoke "$(id -u)" "$(id -g)" "$discovery" "$smoke_dir"
