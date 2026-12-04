#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 5 ]]; then
    echo "Usage: $0 ISOLATED_HOME FIXTURE_ROOT CERTIFICATE RUNNER_UID RUNNER_GID" >&2
    exit 2
fi

home_input=$1
root_input=$2
certificate_input=$3
uid=$4
gid=$5
[[ "$uid" =~ ^[1-9][0-9]*$ && "$gid" =~ ^[0-9]+$ ]]
[[ -d "$root_input" && ! -L "$root_input" ]]
[[ -d "$home_input" && ! -L "$home_input" ]]
root="$(cd -P "$root_input" && pwd)"
home="$(cd -P "$home_input" && pwd)"
[[ -f "$certificate_input" && ! -L "$certificate_input" ]] || {
    echo "LAN_BROWSER_NSS_FAILURE preflight fixture_certificate" >&2
    exit 2
}
certificate_directory="$(cd -P "$(dirname "$certificate_input")" && pwd)"
certificate="$certificate_directory/$(basename "$certificate_input")"
case "$home/" in
    "$root/"*) ;;
    *) echo "LAN_BROWSER_NSS_FAILURE preflight isolated_home" >&2; exit 2 ;;
esac
[[ "$certificate" == "$root/"* ]] || {
    echo "LAN_BROWSER_NSS_FAILURE preflight fixture_certificate" >&2
    exit 2
}
for tool in setpriv timeout certutil; do
    command -v "$tool" >/dev/null || {
        echo "LAN_BROWSER_NSS_FAILURE preflight tool_missing" >&2
        exit 2
    }
done

timeout_seconds=${NSS_COMMAND_TIMEOUT_SECONDS:-8}
[[ "$timeout_seconds" =~ ^[1-8]$ ]] || {
    echo "LAN_BROWSER_NSS_FAILURE preflight timeout_configuration" >&2
    exit 2
}

umask 077
as_runner() (
    exec setpriv --reuid="$uid" --regid="$gid" --clear-groups --no-new-privs \
        env HOME="$home" XDG_CONFIG_HOME="$home/.config" XDG_DATA_HOME="$home/.local/share" \
        "$@" </dev/null
)

run_nss() {
    label=$1
    shift
    log="$root/nss-command.log"
    if as_runner timeout --signal=TERM --kill-after=2s "${timeout_seconds}s" \
        "$@" >"$log" 2>&1; then
        return 0
    else
        result=$?
    fi
    if [[ "$result" == 124 || "$result" == 137 ]]; then
        printf 'LAN_BROWSER_NSS_FAILURE %s timeout\n' "$label" >&2
    else
        printf 'LAN_BROWSER_NSS_FAILURE %s exit_%s\n' "$label" "$result" >&2
    fi
    return 1
}

as_runner chmod 700 "$home"
for directory in "$home/.pki" "$home/.pki/nssdb" \
    "$home/.local" "$home/.local/share" "$home/.local/share/pki" "$home/.local/share/pki/nssdb"; do
    as_runner mkdir -p -- "$directory"
    as_runner chmod 700 "$directory"
    as_runner test -O "$directory" && as_runner test -r "$directory" && \
        as_runner test -w "$directory" && as_runner test -x "$directory" || {
            echo "LAN_BROWSER_NSS_FAILURE preflight directory_permissions" >&2
            exit 1
        }
done

for database in "$home/.pki/nssdb" "$home/.local/share/pki/nssdb"; do
    if [[ -f "$database/cert9.db" || -f "$database/cert8.db" ]]; then
        run_nss database_check certutil -L -d "sql:$database"
    else
        run_nss database_init certutil -N -d "sql:$database" --empty-password
    fi
    run_nss certificate_import certutil -A -d "sql:$database" \
        -n "Comma Mirror disposable browser smoke CA" -t 'C,,' -a -i "$certificate" -f /dev/null
    run_nss certificate_verify certutil -L -d "sql:$database" \
        -n "Comma Mirror disposable browser smoke CA"
    as_runner find "$database" -maxdepth 1 -type f \
        \( -name 'cert*.db' -o -name 'key*.db' -o -name 'pkcs11.txt' \) \
        -exec chmod 600 {} +
done

echo "LAN_BROWSER_NSS_CA_READY"
