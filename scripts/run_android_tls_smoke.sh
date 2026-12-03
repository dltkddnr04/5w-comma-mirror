#!/usr/bin/env bash
set -euo pipefail
apk="${1:?Usage: run_android_tls_smoke.sh SMOKE.apk emulator-SERIAL}"
serial="${2:?Explicit API 19 emulator serial required}"
[[ "$serial" =~ ^emulator-[0-9]+$ ]]
device=(adb -s "$serial")
property() { "${device[@]}" shell getprop "$1" | tr -d '\r'; }
[[ "$(property ro.kernel.qemu)" == 1 && "$(property ro.build.version.sdk)" == 19 ]]
stage="$(mktemp -d)"
remote="/data/local/tmp/comma-tls-${stage##*/}"
trap '"${device[@]}" shell rm -rf "$remote" >/dev/null 2>&1 || true; rm -rf "$stage"' EXIT
openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost \
  -addext subjectAltName=IP:127.0.0.1 -keyout "$stage/key.pem" -outform DER -out "$stage/cert.der"
openssl pkcs8 -topk8 -nocrypt -in "$stage/key.pem" -outform DER -out "$stage/key.der"
"${device[@]}" shell mkdir "$remote"
"${device[@]}" shell chmod 700 "$remote"
"${device[@]}" push "$apk" "$remote/smoke.apk"
"${device[@]}" push "$stage/cert.der" "$stage/key.der" "$remote/"
"${device[@]}" shell dalvikvm -cp "$remote/smoke.apk" com.nemesis.viewer.TlsSmoke \
  "$remote/cert.der" "$remote/key.der" | tr -d '\r' | tee "$stage/result"
grep -Fxq ANDROID_TLS_SMOKE_PASS "$stage/result"
