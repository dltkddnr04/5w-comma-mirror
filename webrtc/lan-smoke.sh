#!/bin/sh
set -eu

if [ "$(uname -s)" != Linux ]; then
    echo "LAN smoke requires Linux with unshare and iproute2" >&2
    exit 1
fi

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
unshare --user --map-root-user --net sh -eu -c '
    ip link set lo up
    ip link add smoke0 type veth peer name smoke1
    ip addr add 192.168.240.2/24 dev smoke0
    ip addr add 192.168.240.3/24 dev smoke1
    ip link set smoke0 up
    ip link set smoke1 up
    exec ./smoke -test.run "^TestLANCommandSmoke$" -test.v -test.timeout=30s
'
