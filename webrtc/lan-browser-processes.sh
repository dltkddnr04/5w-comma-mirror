#!/usr/bin/env bash
# Reap a smoke workload and every descendant in its private process group.
# Call only for processes started with lan_session_exec/as_user_background.
lan_session_exec() {
    exec python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "$@" </dev/null
}

as_user_background() {
    local uid=$1 gid=$2 home=$3
    shift 3
    exec setpriv --reuid="$uid" --regid="$gid" --clear-groups --no-new-privs \
        env HOME="$home" XDG_CONFIG_HOME="$home/.config" XDG_DATA_HOME="$home/.local/share" \
        python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "$@" </dev/null
}

lan_reap_group() {
    local pid=$1
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 0

    # An immediate shutdown can arrive before the child calls setsid().
    if ! kill -TERM -- "-$pid" 2>/dev/null && jobs -pr | grep -qx "$pid"; then
        kill -TERM "$pid" 2>/dev/null || true
    fi
    local round
    for ((round=0; round<20; round++)); do
        if ! kill -0 -- "-$pid" 2>/dev/null; then
            break
        fi
        sleep 0.1
    done
    if ! kill -KILL -- "-$pid" 2>/dev/null && jobs -pr | grep -qx "$pid"; then
        kill -KILL "$pid" 2>/dev/null || true
    fi
    wait "$pid" 2>/dev/null || true
}
