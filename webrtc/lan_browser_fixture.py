"""Publish only three FFmpeg-generated test colors into localhost CMIP."""
from pathlib import Path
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


if __name__ == "__main__":
    publish(Path(sys.argv[1]))
