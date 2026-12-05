"""Publish only three FFmpeg-generated test colors into localhost CMIP."""
from pathlib import Path
import json
import os
import socket
import subprocess
import sys
import time

from comma.media_contract import PRIMARY, SECONDARY
from comma.media_ipc_v3 import EncodedEnvelope
from zoompilot.ffmpeg_backend import _annex_b_units


def fixture(color):
    stream = subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color=c={color}:s=160x96:r=20",
        "-frames:v", "1", "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.1", "-preset", "ultrafast",
        "-tune", "zerolatency", "-f", "h264", "pipe:1",
    ], check=True, capture_output=True, timeout=8).stdout
    units = _annex_b_units(stream)
    config = b"".join(nal for kind, nal in units if kind in (7, 8))
    picture = b"".join(nal for kind, nal in units if kind == 5)
    if not config or not picture:
        raise ValueError("missing synthetic AVC config or IDR")
    return config, picture


def publish(stage):
    issue_local_pin(stage)
    frames = {feed: fixture(color) for feed, color in
              (("ui", "red"), ("wide", "green"), ("narrow", "blue"))}
    with socket.create_connection(("127.0.0.1", 8768), timeout=5) as sender:
        started = time.monotonic()
        sequence = 0
        while time.monotonic() - started < 180:
            sequence += 1
            now = time.monotonic_ns()
            for feed, (config, payload) in frames.items():
                if feed == "wide" and (stage / "pause-wide").exists():
                    continue
                for profile in (PRIMARY, SECONDARY):
                    if profile == SECONDARY and sequence % 4 != 1:
                        continue
                    sender.sendall(EncodedEnvelope(
                        feed_id=feed, profile=profile, kind="idr", clock_domain="monotonic_ns",
                        epoch="lan-browser-fixture", sequence=sequence, captured_at_ns=now,
                        config=config, payload=payload,
                    ).encode())
            time.sleep(0.05)


def issue_local_pin(stage):
    """Issue one synthetic-only PIN through the owner-local MICI socket."""
    socket_path = stage / "private" / "mici.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2)
        connection.connect(str(socket_path))
        connection.sendall(b'{"schema":1,"action":"set_enabled","enabled":true}\n')
        stream = connection.makefile("rb")
        response = json.loads(stream.readline(4097))
        stream.close()
        if response.get("ok") is not True or response.get("enabled") is not True:
            raise RuntimeError("synthetic MICI media admission failed")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(2)
        connection.connect(str(socket_path))
        connection.sendall(b'{"schema":1,"action":"issue_pairing"}\n')
        stream = connection.makefile("rb")
        response = json.loads(stream.readline(4097))
        stream.close()
    code, ttl = response.get("pair_code"), response.get("pair_expires_seconds")
    if (response.get("ok") is not True or not isinstance(code, str) or
            len(code) != 8 or not code.isdigit() or not isinstance(ttl, int) or ttl <= 0):
        raise RuntimeError("synthetic MICI pairing PIN was unavailable")
    fd = os.open(stage / "pair_pin", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as output:
        output.write(code)


if __name__ == "__main__":
    publish(Path(sys.argv[1]))
