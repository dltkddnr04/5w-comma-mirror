"""Run product UI instrumentation in an explicit disposable API19 x86 QEMU guest."""

import argparse
from pathlib import Path
import re
import time
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "receiver-surface"))
from lan_guest_fixture import build, run
from lan_fixture import EncodedEnvelope
from comma.media_contract import PRIMARY, SECONDARY


def color_fixture(stage, feed, color, profile=PRIMARY):
    encoded = subprocess.check_output([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        f"color=c={color}:s=64x48:r=1", "-frames:v", "1", "-pix_fmt", "yuv420p",
        "-threads", "1", "-c:v", "libx264", "-profile:v", "baseline", "-level:v", "3.1",
        "-preset", "ultrafast", "-tune", "zerolatency", "-x264-params", "repeat-headers=1",
        "-f", "h264", "pipe:1",
    ], timeout=10)
    units = [unit for unit in re.split(rb"\x00\x00(?:\x00)?\x01", encoded) if unit]
    config = b"".join(b"\x00\x00\x00\x01" + unit for unit in units if unit[0] & 31 in {7, 8})
    idr = b"".join(b"\x00\x00\x00\x01" + unit for unit in units if unit[0] & 31 == 5)
    if not config or not idr:
        raise ValueError("Missing synthetic H.264 configuration or keyframe")
    value = EncodedEnvelope(feed, profile, "idr", "monotonic_ns", "synthetic-lan",
                            1, time.monotonic_ns(), config, idr).encode()
    if profile == PRIMARY:
        filename = "fixture.cmip" if feed == "ui" else f"fixture-{feed}.cmip"
    elif profile == SECONDARY:
        filename = f"fixture-secondary-{feed}.cmip"
    else:
        raise ValueError("Unsupported fixture profile")
    (stage / filename).write_bytes(value)



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serial", required=True)
    parser.add_argument("--apk", required=True)
    parser.add_argument("--sdk", required=True)
    parser.add_argument("--legacy-qemu-eth0", action="store_true")
    parser.add_argument("--simultaneous-thumbnails", action="store_true",
                        help="opt into the isolated three-Surface decoder-capacity test")
    args = parser.parse_args()
    if not re.fullmatch(r"emulator-[0-9]+", args.serial):
        parser.error("Only an explicit emulator serial is accepted")
    try:
        with tempfile.TemporaryDirectory(prefix="comma-product-ui-") as directory:
            stage = Path(directory)
            build(stage)
            color_fixture(stage, "ui", "red")
            color_fixture(stage, "wide", "lime")
            color_fixture(stage, "narrow", "blue")
            color_fixture(stage, "ui", "red", SECONDARY)
            color_fixture(stage, "wide", "lime", SECONDARY)
            color_fixture(stage, "narrow", "blue", SECONDARY)
            run(args, stage, product_ui=True, three_feeds=True,
                simultaneous_thumbnails=args.simultaneous_thumbnails)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Product UI guest fixture failed: {error}")


if __name__ == "__main__":
    main()
