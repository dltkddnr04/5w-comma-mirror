"""Bounded same-user IPC client for the optional native MICI panel.

Only the already-running sender can change media admission. This client cannot
start services or change approval, boot, encoder, hardware, or LAN settings.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
import json
import math
import os
import socket
import stat
import struct
import threading
import time


SOCKET_PATH = "/data/5w-comma-mirror-webrtc/private/mici.sock"
MAX_MESSAGE = 4096
IO_TIMEOUT_SECONDS = 0.20
POLL_INTERVAL_SECONDS = 1.0
MICI_SCHEMA = 2
_RESPONSE_KEYS = {
    "schema", "ok", "enabled", "service_ready", "publisher_connected",
    "active_viewers", "interface", "bind_address", "feed_ingress", "last_error",
    "pairing_active", "pairing_target", "devices",
    "pair_code", "pair_expires_seconds",
}


class ControlError(ValueError):
    pass


def _remaining(deadline: float) -> float:
    value = deadline - time.monotonic()
    if value <= 0:
        raise ControlError("sender control request timed out")
    return value


def _peer_uid(connection: socket.socket) -> int:
    if hasattr(socket, "SO_PEERCRED"):
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("3i", raw)
        return uid
    if hasattr(connection, "getpeereid"):
        return connection.getpeereid()[0]
    raise ControlError("peer credentials are unavailable")


def _validate_endpoint(path: str) -> None:
    parent = os.path.dirname(path)
    parent_info = os.lstat(parent)
    if (not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != os.getuid()
            or stat.S_IMODE(parent_info.st_mode) != 0o700):
        raise ControlError("sender control directory ownership or mode is invalid")
    info = os.lstat(path)
    if (not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600):
        raise ControlError("sender control socket ownership or mode is invalid")


def _read_response(connection: socket.socket, deadline: float) -> dict:
    chunks = bytearray()
    while len(chunks) <= MAX_MESSAGE:
        connection.settimeout(_remaining(deadline))
        piece = connection.recv(min(512, MAX_MESSAGE + 1 - len(chunks)))
        if not piece:
            break
        newline = piece.find(b"\n")
        if newline >= 0:
            if newline != len(piece) - 1:
                raise ControlError("sender response contains trailing data")
            chunks.extend(piece[:newline])
            chunks.append(10)
            break
        chunks.extend(piece)
    if len(chunks) > MAX_MESSAGE:
        raise ControlError("sender response exceeds its size limit")
    if not chunks or not chunks.endswith(b"\n"):
        raise ControlError("sender response is incomplete")
    chunks = chunks[:-1]
    try:
        value = json.loads(bytes(chunks).decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ControlError("sender response is invalid") from exc
    return _validate_response(value)


def _validate_response(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != _RESPONSE_KEYS:
        raise ControlError("sender response schema is invalid")
    if type(value["schema"]) is not int or value["schema"] != MICI_SCHEMA or type(value["ok"]) is not bool:
        raise ControlError("sender response version is invalid")
    for key in ("enabled", "service_ready", "publisher_connected"):
        if value[key] is not None and type(value[key]) is not bool:
            raise ControlError("sender state field is invalid")
    if type(value["active_viewers"]) is not int or not 0 <= value["active_viewers"] <= 128:
        raise ControlError("sender viewer count is invalid")
    for key in ("interface", "bind_address", "last_error"):
        item = value[key]
        if item is not None and (not isinstance(item, str) or len(item) > 128
                                 or any(ord(char) < 32 for char in item)):
            raise ControlError("sender text field is invalid")
    if type(value["pairing_active"]) is not bool:
        raise ControlError("sender pairing state is invalid")
    target = value["pairing_target"]
    if (not isinstance(target, str) or target not in {"", "browser", "gen5w"}
            or value["pairing_active"] != bool(target)):
        raise ControlError("sender pairing target is invalid")
    devices = value["devices"]
    if not isinstance(devices, list) or len(devices) > 16:
        raise ControlError("sender device list is invalid")
    seen = set()
    for device in devices:
        if (not isinstance(device, dict) or set(device) != {"id", "created_at", "label", "scope", "policy_revision", "client_type"}
                or not isinstance(device["id"], str) or len(device["id"]) != 22
                or not device["id"].isascii() or type(device["created_at"]) is not int
                or type(device["policy_revision"]) is not int
                or not 0 <= device["policy_revision"] <= (1 << 64) - 1
                or device["created_at"] <= 0 or device["id"] in seen
                or not isinstance(device["label"], str) or not 1 <= len(device["label"]) <= 24
                or not device["label"].isascii()
                or any(not (char.isalnum() or char in " ._-") for char in device["label"])
                or device["label"].strip() != device["label"]
                or not isinstance(device["scope"], str) or device["scope"] not in {"ui", "road"}
                or not isinstance(device["client_type"], str)
                or device["client_type"] not in {"browser", "gen5w", "unclassified"}):
            raise ControlError("sender device entry is invalid")
        seen.add(device["id"])
    code = value["pair_code"]
    ttl = value["pair_expires_seconds"]
    if (not isinstance(code, str) or (code and (len(code) != 8 or not code.isascii() or not code.isdigit()))
            or type(ttl) is not int or not 0 <= ttl <= 120 or bool(code) != (ttl > 0)
            or bool(code) and (not value["pairing_active"] or target not in {"browser", "gen5w"})):
        raise ControlError("sender pairing code is invalid")
    feeds = value["feed_ingress"]
    if not isinstance(feeds, list) or len(feeds) != 3:
        raise ControlError("sender feed ingress is invalid")
    for row, feed in zip(feeds, ("ui", "wide", "narrow")):
        if not isinstance(row, dict) or set(row) != {
            "feed", "primary_ingress_fps", "primary_frame_age_ms",
            "secondary_ingress_fps", "secondary_frame_age_ms",
        } or row["feed"] != feed:
            raise ControlError("sender feed ingress order or schema is invalid")
        for profile in ("primary", "secondary"):
            fps = row[profile + "_ingress_fps"]
            age = row[profile + "_frame_age_ms"]
            if fps is not None and (isinstance(fps, bool) or not isinstance(fps, (int, float))
                                    or not math.isfinite(fps) or not 0 <= fps <= 120):
                raise ControlError("sender feed ingress rate is invalid")
            if age is not None and (type(age) is not int or not 0 <= age <= (1 << 63) - 1):
                raise ControlError("sender feed age is invalid")
            if fps is not None and age is None:
                raise ControlError("sender feed rate has no observed frame age")
    return value


def _exchange(action: str, enabled: bool | None = None, device_id: str | None = None,
              label: str | None = None, scope: str | None = None, expected_scope: str | None = None,
              expected_revision: int | None = None, target: str | None = None,
              *, path: str = SOCKET_PATH) -> dict:
    deadline = time.monotonic() + IO_TIMEOUT_SECONDS
    if action not in {"status", "set_enabled", "issue_pairing", "revoke_pairing", "revoke_device",
                      "set_device_label", "set_device_scope"}:
        raise ControlError("sender action is not supported")
    _validate_endpoint(path)
    request = {"schema": MICI_SCHEMA, "action": action}
    if action == "set_enabled":
        if type(enabled) is not bool:
            raise ControlError("media enable value must be boolean")
        request["enabled"] = enabled
    elif action == "issue_pairing":
        if target not in {"browser", "gen5w"}:
            raise ControlError("pairing target is invalid")
        request["target"] = target
    elif target is not None:
        raise ControlError("pairing target is only valid for PIN issuance")
    elif action == "revoke_device":
        if not isinstance(device_id, str) or len(device_id) != 22 or not device_id.isascii():
            raise ControlError("device identifier is invalid")
        request["device_id"] = device_id
    elif action in {"set_device_label", "set_device_scope"}:
        if not isinstance(device_id, str) or len(device_id) != 22 or not device_id.isascii():
            raise ControlError("device identifier is invalid")
        request["device_id"] = device_id
        if action == "set_device_label":
            if (not isinstance(label, str) or not 1 <= len(label) <= 24 or not label.isascii()
                    or any(not (char.isalnum() or char in " ._-") for char in label)
                    or label.strip() != label):
                raise ControlError("viewer label is invalid")
            request["label"] = label
        else:
            if (not isinstance(scope, str) or scope not in {"ui", "road"}
                    or not isinstance(expected_scope, str) or expected_scope not in {"ui", "road"}
                    or type(expected_revision) is not int or not 0 <= expected_revision <= (1 << 64) - 1):
                raise ControlError("viewer permission revision is invalid")
            request.update(scope=scope, expected_scope=expected_scope, expected_revision=expected_revision)
    encoded = (json.dumps(request, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(encoded) > 256:
        raise ControlError("sender request exceeds its size limit")
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(_remaining(deadline))
        connection.connect(path)
        if _peer_uid(connection) != os.getuid():
            raise ControlError("sender control peer has a different user")
        connection.settimeout(_remaining(deadline))
        connection.sendall(encoded)
        return _read_response(connection, deadline)
    finally:
        connection.close()


class MiciControlClient:
    """At most one bounded IPC operation; UI callers never wait for the socket."""

    def __init__(self, path: str = SOCKET_PATH, *, clock=time.monotonic):
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mici-control")
        self._future: Future | None = None
        self._future_kind: str | None = None
        self._next_poll = 0.0
        self._closed = False
        self._state: dict | None = None
        self._error: str | None = None
        self._pair_code: str | None = None
        self._pair_expires = 0.0

    @property
    def state(self) -> dict | None:
        with self._lock:
            return None if self._state is None else dict(self._state)

    @property
    def error(self) -> str | None:
        with self._lock:
            return self._error

    @property
    def pending(self) -> bool:
        with self._lock:
            return self._future_kind not in (None, "status")

    @property
    def pair_code(self) -> str | None:
        with self._lock:
            if self._pair_code is not None and self._clock() >= self._pair_expires:
                self._pair_code = None
            return self._pair_code

    @property
    def pair_expires_seconds(self) -> int:
        with self._lock:
            if self._pair_code is None:
                return 0
            return max(0, int(self._pair_expires - self._clock() + 0.999))

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._future is not None

    def poll(self) -> dict | None:
        with self._lock:
            if self._closed:
                return None
            self._collect_locked()
            if self._future is None and self._clock() >= self._next_poll:
                self._future = self._executor.submit(_exchange, "status", path=self._path)
                self._future_kind = "status"
                self._next_poll = self._clock() + POLL_INTERVAL_SECONDS
            return None if self._state is None else dict(self._state)

    def set_enabled(self, enabled: bool) -> bool:
        if type(enabled) is not bool:
            return False
        with self._lock:
            self._collect_locked()
            if (self._closed or self._future is not None or self._state is None
                    or self._state["ok"] is not True or self._state["service_ready"] is not True):
                return False
            return self._submit_locked("set_enabled", enabled=enabled)

    def issue_pairing(self, target: str) -> bool:
        if target not in {"browser", "gen5w"}:
            return False
        with self._lock:
            self._collect_locked()
            if (self._closed or self._future is not None or self._state is None
                    or self._state["ok"] is not True or self._state["service_ready"] is not True):
                return False
            return self._submit_locked("issue_pairing", target=target)

    def revoke_pairing(self) -> bool:
        with self._lock:
            self._collect_locked()
            if self._closed or self._future is not None or self._state is None or self._state["ok"] is not True:
                return False
            self._pair_code = None
            return self._submit_locked("revoke_pairing")

    def revoke_device(self, device_id: str) -> bool:
        with self._lock:
            self._collect_locked()
            if self._closed or self._future is not None or self._state is None or self._state["ok"] is not True:
                return False
            return self._submit_locked("revoke_device", device_id=device_id)

    def set_device_label(self, device_id: str, label: str) -> bool:
        if (not isinstance(device_id, str) or len(device_id) != 22 or not device_id.isascii()
                or not isinstance(label, str) or not 1 <= len(label) <= 24 or not label.isascii()
                or any(not (char.isalnum() or char in " ._-") for char in label) or label.strip() != label):
            return False
        with self._lock:
            self._collect_locked()
            if self._closed or self._future is not None or self._state is None or self._state["ok"] is not True:
                return False
            return self._submit_locked("set_device_label", device_id=device_id, label=label)

    def set_device_scope(self, device_id: str, expected_scope: str, expected_revision: int, scope: str) -> bool:
        if (not isinstance(device_id, str) or len(device_id) != 22 or not device_id.isascii()
                or not isinstance(expected_scope, str) or expected_scope not in {"ui", "road"}
                or type(expected_revision) is not int or not 0 <= expected_revision <= (1 << 64) - 1
                or not isinstance(scope, str) or scope not in {"ui", "road"}):
            return False
        with self._lock:
            self._collect_locked()
            if self._closed or self._future is not None or self._state is None or self._state["ok"] is not True:
                return False
            return self._submit_locked("set_device_scope", device_id=device_id,
                                       expected_scope=expected_scope, expected_revision=expected_revision, scope=scope)

    def _submit_locked(self, action: str, *, enabled=None, device_id=None, label=None, target=None,
                       scope=None, expected_scope=None, expected_revision=None) -> bool:
        request = {"enabled": enabled, "device_id": device_id, "target": target, "path": self._path}
        if action == "set_device_label":
            request.update(label=label)
        elif action == "set_device_scope":
            request.update(scope=scope, expected_scope=expected_scope, expected_revision=expected_revision)
        self._future = self._executor.submit(_exchange, action, **request)
        self._future_kind = action
        self._next_poll = self._clock() + POLL_INTERVAL_SECONDS
        return True

    def _collect_locked(self) -> None:
        future = self._future
        if future is None or not future.done():
            return
        action = self._future_kind
        self._future = None
        self._future_kind = None
        try:
            state = future.result()
        except Exception:
            self._error = "Sender unavailable"
            self._state = None
            self._pair_code = None
            return
        self._state = state
        if action == "issue_pairing" and state.get("pair_code"):
            self._pair_code = state["pair_code"]
            self._pair_expires = self._clock() + state["pair_expires_seconds"]
        elif action == "revoke_pairing":
            self._pair_code = None
        self._error = None if state["ok"] else "Sender rejected request"

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            future, self._future = self._future, None
            self._future_kind = None
            self._state = None
            self._pair_code = None
        if future is not None:
            future.cancel()
        self._executor.shutdown(wait=False, cancel_futures=True)
