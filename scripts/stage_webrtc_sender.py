"""Create or remove a reviewable WebRTC sender tree without invoking systemd."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


REPO = Path(__file__).resolve().parents[1]
NAME = "5w-comma-mirror-webrtc"
DEVICE_PATH = f"/data/{NAME}"
MARKER = ".staged-webrtc-sender"
BUILD_PATH = "github.com/dltkddnr04/5w-comma-mirror/webrtc/cmd/mirror-integration"
SOURCES = (
    "comma/media_contract.py", "comma/media_ipc_v3.py",
    "zoompilot/feed_dispatcher.py", "zoompilot/ffmpeg_backend.py", "zoompilot/lan_supervisor.py",
    "zoompilot/feed_coordinator.py", "zoompilot/passive_encoded.py",
    "zoompilot/road_source.py", "zoompilot/ui_source.py", "zoompilot/driver_source.py",
)
UNIT = f"""[Unit]
Description=Comma Mirror opt-in WebRTC sender
After=network-online.target
ConditionPathExists={DEVICE_PATH}/private/approved
ConditionPathExists={DEVICE_PATH}/private/lan.json

[Service]
Type=simple
User=comma
WorkingDirectory={DEVICE_PATH}
UMask=0077
Environment=PYTHONDONTWRITEBYTECODE=1
NoNewPrivileges=true
Restart=no
TimeoutStopSec=15s
ExecStart=/usr/local/venv/bin/python -m zoompilot.feed_dispatcher --go-binary {DEVICE_PATH}/bin/mirror-integration --go-workdir {DEVICE_PATH} --ui-socket {DEVICE_PATH}/private/ui.sock --lan-config {DEVICE_PATH}/private/lan.json --approval-marker {DEVICE_PATH}/private/approved
"""


def validate_binary(binary):
    if binary.is_symlink() or not binary.is_file():
        raise ValueError("a regular Go sender binary is required")
    result = subprocess.run(["go", "version", "-m", str(binary)], check=True,
                            capture_output=True, text=True, timeout=10)
    records = {line.strip() for line in result.stdout.splitlines()[1:]}
    required = {f"path\t{BUILD_PATH}", "build\tGOOS=linux", "build\tGOARCH=arm64", "build\tCGO_ENABLED=0"}
    if not required <= records:
        raise ValueError("expected the Linux ARM64 static mirror-integration build")


def stage(root, binary):
    validate_binary(binary)
    if root.exists() or root.is_symlink():
        staged = status(root)
        if (root / f"{NAME}.service").read_text(encoding="utf-8") != UNIT:
            raise ValueError("staged sender unit was changed; refusing to reuse it")
        if (root / MARKER).read_text(encoding="utf-8") != NAME + "\n":
            raise ValueError("staged sender marker was changed")
        for source in SOURCES:
            if (root / source).read_bytes() != (REPO / source).read_bytes():
                raise ValueError(f"staged source changed: {source}")
        if (root / "bin/mirror-integration").read_bytes() != binary.read_bytes():
            raise ValueError("staged sender binary differs; refusing to overwrite")
        # A retry with the same reviewed bundle is a no-op and preserves private
        # operator configuration. Changed or unrecognized files fail closed.
        return staged
    with tempfile.TemporaryDirectory(prefix=".webrtc-stage-", dir=root.parent) as temporary:
        work = Path(temporary)
        payload = work / "payload"
        payload.mkdir(mode=0o755)
        for directory in ("bin", "comma", "zoompilot", "private"):
            (payload / directory).mkdir(mode=0o700 if directory == "private" else 0o755)
        for source in SOURCES:
            target = payload / source
            shutil.copyfile(REPO / source, target)
            target.chmod(0o644)
        target = payload / "bin/mirror-integration"
        shutil.copyfile(binary, target)
        target.chmod(0o755)
        (payload / f"{NAME}.service").write_text(UNIT, encoding="utf-8")
        (payload / MARKER).write_text(NAME + "\n", encoding="utf-8")
        (payload / MARKER).chmod(0o644)
        (payload / f"{NAME}.service").chmod(0o644)
        # mkdir reserves the destination without replacing even an empty directory.
        root.mkdir(mode=0o755)
        try:
            for item in payload.iterdir():
                item.rename(root / item.name)
        except BaseException:
            shutil.rmtree(root)
            raise


def status(root):
    if root.is_symlink() or not root.is_dir():
        raise ValueError("expected a staged sender directory")
    marker = root / MARKER
    if marker.is_symlink() or not marker.is_file() or marker.read_text() != NAME + "\n":
        raise ValueError("directory is not managed by this staging tool")
    private = root / "private"
    if private.is_symlink() or not private.is_dir():
        raise ValueError("invalid private staging directory")
    expected = set(SOURCES) | {
        "bin", "bin/mirror-integration", "comma", "zoompilot", "private",
        MARKER, f"{NAME}.service",
    }
    observed = {path.relative_to(root).as_posix() for path in root.rglob("*")
                if not path.relative_to(root).as_posix().startswith("private/")}
    if any(path.is_symlink() for path in root.rglob("*")) or observed != expected:
        raise ValueError("staged inventory changed; refusing to report managed status")
    if (root / f"{NAME}.service").read_text(encoding="utf-8") != UNIT:
        raise ValueError("staged sender unit was changed")
    return {"staged": True, "private_directory_empty": not any(private.iterdir()),
            "service": f"{NAME}.service"}


def remove(root):
    if root.is_symlink():
        raise ValueError("refusing removal through a symlink")
    if not root.exists():
        return
    if not status(root)["private_directory_empty"]:
        raise ValueError("remove private configuration from the staging tree first")
    expected = set(SOURCES) | {
        "bin", "bin/mirror-integration", "comma", "zoompilot", "private",
        MARKER, f"{NAME}.service",
    }
    if {path.relative_to(root).as_posix() for path in root.rglob("*")} != expected:
        raise ValueError("staged inventory changed; refusing recursive removal")
    shutil.rmtree(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("stage", "status", "remove"))
    parser.add_argument("root", type=Path)
    parser.add_argument("--binary", type=Path)
    args = parser.parse_args()
    if args.action == "stage" and args.binary is None:
        parser.error("stage requires --binary")
    try:
        if args.action == "stage":
            stage(args.root, args.binary)
        elif args.action == "remove":
            remove(args.root)
            return 0
        print(json.dumps(status(args.root)))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"WebRTC staging failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
