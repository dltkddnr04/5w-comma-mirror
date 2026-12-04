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
smoke_dir=$(mktemp -d)
trap 'rm -rf -- "$smoke_dir"' EXIT
export COMMA_LAN_SMOKE_DIR="$smoke_dir"
go build -mod=readonly -o "$smoke_dir/sender" ./cmd/mirror-integration
go test -mod=readonly -c -o "$smoke_dir/smoke" ./cmd/mirror-integration
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 1 \
    -subj /CN=comma-lan-smoke -addext subjectAltName=IP:192.168.240.2 \
    -keyout "$smoke_dir/key.pem" -out "$smoke_dir/cert.pem"
printf '{"bind":"192.168.240.2:8769","scope":"192.168.240.0/24","interface":"smoke0","certificate":"cert.pem","private_key":"key.pem","token":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}\n' > "$smoke_dir/lan.json"
cd "$smoke_dir"
if [ "$(id -u)" -eq 0 ]; then
    namespace=(unshare --net)
else
    command -v sudo >/dev/null 2>&1 || { echo "LAN smoke needs root or sudo to create an isolated network namespace" >&2; exit 1; }
    namespace=(sudo --preserve-env=COMMA_LAN_SMOKE_DIR -n unshare --net)
fi
"${namespace[@]}" sh -eu -c '
    ip link set lo up
    ip link add smoke0 type veth peer name smoke1
    ip addr add 192.168.240.2/24 dev smoke0
    ip addr add 192.168.240.3/24 dev smoke1
    ip link set smoke0 up
    ip link set smoke1 up
    export COMMA_LAN_DISCOVERY_SMOKE="$3"
    # Only network setup needs privilege. Run the checkout-built test as the runner.
    if [ "$1" -ne 0 ]; then
        exec setpriv --reuid="$1" --regid="$2" --clear-groups --no-new-privs \
            ./smoke -test.run "^TestLANCommandSmoke$" -test.v -test.timeout=30s
    fi
    exec ./smoke -test.run "^TestLANCommandSmoke$" -test.v -test.timeout=30s
' lan-smoke "$(id -u)" "$(id -g)" "$discovery"
