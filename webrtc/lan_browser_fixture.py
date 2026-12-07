"""Publish only three FFmpeg-generated test colors into localhost CMIP."""
from pathlib import Path
import json
import os
from contextlib import ExitStack
import socket
import subprocess
import sys
import time

from comma.media_contract import PRIMARY, SECONDARY
from comma.media_ipc_v3 import EncodedEnvelope
from zoompilot.h264_access_unit import parse_annex_b_units


def fixture(color):
    stream = subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=160x96:r=20",
        "-frames:v", "1", "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.1", "-preset", "ultrafast",
        "-tune", "zerolatency", "-f", "h264", "pipe:1",
    ], check=True, capture_output=True, timeout=8).stdout
    units = parse_annex_b_units(stream)
    config = b"".join(nal for kind, nal in units if kind in (7, 8))
    picture = b"".join(nal for kind, nal in units if kind == 5)
    if not config or not picture:
        raise ValueError("missing synthetic AVC config or IDR")
    return config, picture


def mici_request(stage, request):
    """Use only the fixture's owner-local control socket; never log credentials."""
    socket_path = stage / "private" / "mici.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2)
        connection.connect(str(socket_path))
        connection.sendall((json.dumps(request, sort_keys=True, separators=(",", ":")) + "\n").encode())
        stream = connection.makefile("rb")
        raw = stream.readline(4097)
        stream.close()
    if not raw or len(raw) > 4096 or not raw.endswith(b"\n"):
        raise RuntimeError("synthetic MICI response was invalid")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise RuntimeError("synthetic MICI response was invalid")
    return value


def grant_synthetic_road_scope(stage):
    """Grant road viewing only to the fixture's single newly paired device."""
    status = mici_request(stage, {"schema": 2, "action": "status"})
    devices = status.get("devices")
    if (status.get("ok") is not True or not isinstance(devices, list) or len(devices) != 1
            or not isinstance(devices[0], dict)):
        raise RuntimeError("expected exactly one synthetic paired viewer")
    device = devices[0]
    device_id = device.get("id")
    revision = device.get("policy_revision")
    if (not isinstance(device_id, str) or len(device_id) != 22
            or device.get("scope") != "ui" or type(revision) is not int or revision < 0):
        raise RuntimeError("synthetic viewer was not at the expected UI-only revision")
    granted = mici_request(stage, {
        "schema": 2, "action": "set_device_scope", "device_id": device_id,
        "expected_scope": "ui", "expected_revision": revision, "scope": "road",
    })
    updated = granted.get("devices")
    if (granted.get("ok") is not True or not isinstance(updated, list) or len(updated) != 1
            or updated[0].get("id") != device_id or updated[0].get("scope") != "road"
            or updated[0].get("policy_revision") != revision + 1):
        raise RuntimeError("owner-local synthetic road permission update was rejected")
    fd = os.open(stage / "road-granted", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)


def publish(stage):
    issue_local_pin(stage)
    frames = {feed: fixture(color) for feed, color in
              (("ui", "red"), ("wide", "green"), ("narrow", "blue"))}
    with ExitStack() as stack:
        lanes = {
            (feed, profile): stack.enter_context(
                socket.create_connection(("127.0.0.1", 8768), timeout=5))
            for feed in frames for profile in (PRIMARY, SECONDARY)
        }
        started = time.monotonic()
        sequence = 0
        road_grant_handled = False
        while time.monotonic() - started < 180:
            # The browser first proves that a new UI-only device cannot read
            # road feeds while its UI session remains live. Only its explicit
            # test signal reaches this owner-local compare-and-set grant path.
            if not road_grant_handled and (stage / "grant-road").exists():
                road_grant_handled = True
                grant_synthetic_road_scope(stage)
            sequence += 1
            now = time.monotonic_ns()
            for feed, (config, payload) in frames.items():
                if feed == "wide" and (stage / "pause-wide").exists():
                    continue
                for profile in (PRIMARY, SECONDARY):
                    if profile == SECONDARY and sequence % 4 != 1:
                        continue
                    lanes[feed, profile].sendall(EncodedEnvelope(
                        feed_id=feed, profile=profile, kind="idr", clock_domain="monotonic_ns",
                        epoch="lan-browser-fixture", sequence=sequence, captured_at_ns=now,
                        config=config, payload=payload,
                    ).encode())
            time.sleep(0.05)


def issue_local_pin(stage):
    """Issue one synthetic-only PIN through the owner-local MICI socket."""
    response = mici_request(stage, {"schema": 2, "action": "set_enabled", "enabled": True})
    if response.get("ok") is not True or response.get("enabled") is not True:
        raise RuntimeError("synthetic MICI media admission failed")
    response = mici_request(stage, {"schema": 2, "action": "issue_pairing", "target": "browser"})
    code, ttl = response.get("pair_code"), response.get("pair_expires_seconds")
    if (response.get("ok") is not True or not isinstance(code, str) or
            len(code) != 8 or not code.isdigit() or not isinstance(ttl, int) or ttl <= 0):
        raise RuntimeError("synthetic MICI pairing PIN was unavailable")
    fd = os.open(stage / "pair_pin", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as output:
        output.write(code)


if __name__ == "__main__":
    publish(Path(sys.argv[1]))
