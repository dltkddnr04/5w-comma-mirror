"""Create or remove a reviewable WebRTC sender tree without invoking systemd."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile


REPO = Path(__file__).resolve().parents[1]
NAME = "5w-comma-mirror-webrtc"
DEVICE_PATH = f"/data/{NAME}"
MARKER = ".staged-webrtc-sender"
MANIFEST = "manifest.json"
MAX_MANIFEST_BYTES = 64 * 1024
MAX_BINARY_BYTES = 64 * 1024 * 1024
MAX_ENCODER_BYTES = 32 * 1024 * 1024
BUILD_PATH = "github.com/dltkddnr04/5w-comma-mirror/webrtc/cmd/mirror-integration"
ENCODER_PATH = "bin/msm-v4l2-encoder-helper"
OPENPILOT_IMPORT_ROOT = "/data/openpilot"
SOURCES = (
    "comma/media_contract.py", "comma/media_ipc_v3.py",
    "zoompilot/feed_dispatcher.py", "zoompilot/h264_access_unit.py", "zoompilot/h264_profile.py",
    "zoompilot/native_v4l2_backend.py",
    "zoompilot/lan_supervisor.py",
    "zoompilot/tls_identity.py",
    "zoompilot/feed_coordinator.py", "zoompilot/passive_encoded.py",
    "zoompilot/road_source.py", "zoompilot/ui_source.py", "zoompilot/driver_source.py",
    "zoompilot/mici_control.py", "zoompilot/mici_panel.py",
)
UNIT = f"""[Unit]
Description=Comma Mirror opt-in WebRTC sender
After=network-online.target
RequiresMountsFor=/data
ConditionPathExists={DEVICE_PATH}/private/approved
ConditionPathExists={DEVICE_PATH}/private/lan.json
StartLimitIntervalSec=300s
StartLimitBurst=5

[Service]
Type=simple
User=comma
WorkingDirectory={DEVICE_PATH}
UMask=0077
Environment=PYTHONDONTWRITEBYTECODE=1
Environment=PYTHONPATH={OPENPILOT_IMPORT_ROOT}
NoNewPrivileges=true
Restart=on-failure
RestartSec=3s
TimeoutStopSec=15s
ExecStart=/usr/local/venv/bin/python -s -m zoompilot.feed_dispatcher --go-binary {DEVICE_PATH}/bin/mirror-integration --go-workdir {DEVICE_PATH} --ui-socket {DEVICE_PATH}/private/ui.sock --mici-socket {DEVICE_PATH}/private/mici.sock --lan-config {DEVICE_PATH}/private/lan.json --approval-marker {DEVICE_PATH}/private/approved --encoder-backend native-v4l2 --encoder-binary {DEVICE_PATH}/{ENCODER_PATH}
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


def validate_encoder_bytes(data):
    """Validate ELF target ABI without executing or trusting the target binary."""
    if not 64 <= len(data) <= MAX_ENCODER_BYTES:
        raise ValueError("native encoder helper has an invalid size")
    header = data[:64]
    # ELF64, little-endian, current version, Linux/SYSV ABI, AArch64. This is
    # only a package preflight: the approved build provenance and the target's
    # runtime V4L2 capability gate remain separate acceptance requirements.
    if (len(header) != 64 or header[:4] != b"\x7fELF" or header[4] != 2
            or header[5] != 1 or header[6] != 1 or header[7] not in (0, 3)
            or int.from_bytes(header[18:20], "little") != 183
            or int.from_bytes(header[16:18], "little") not in (2, 3)):
        raise ValueError("native encoder helper is not a Linux-compatible ELF64/AArch64 binary")


def validate_encoder_binary(binary):
    """Validate a regular target ELF without attempting to execute ARM64 code."""
    if binary.is_symlink() or not binary.is_file():
        raise ValueError("a regular native V4L2 encoder helper is required")
    if not 64 <= binary.stat().st_size <= MAX_ENCODER_BYTES:
        raise ValueError("native encoder helper has an invalid size")
    validate_encoder_bytes(binary.read_bytes())


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inventory(root):
    """Hash only fixed project paths; private operator state is never inventoried."""
    inventory = {}
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        relative = path.relative_to(root).as_posix()
        if relative == MANIFEST or relative.startswith("private/"):
            continue
        if path.is_symlink():
            raise ValueError("staged inventory contains a symlink")
        mode = stat.S_IMODE(path.stat().st_mode)
        if path.is_dir():
            expected_mode = 0o700 if relative == "private" else 0o755
            if mode != expected_mode:
                raise ValueError("staged directory permissions are invalid")
            inventory[relative] = {"mode": mode, "sha256": None}
        elif path.is_file():
            expected_mode = 0o755 if relative in {"bin/mirror-integration", ENCODER_PATH} else 0o644
            if mode != expected_mode:
                raise ValueError("staged file permissions are invalid")
            if relative == "bin/mirror-integration" and path.stat().st_size > MAX_BINARY_BYTES:
                raise ValueError("staged sender binary exceeds the size limit")
            if relative == ENCODER_PATH and path.stat().st_size > MAX_ENCODER_BYTES:
                raise ValueError("staged native encoder helper exceeds the size limit")
            inventory[relative] = {"mode": mode, "sha256": _sha256(path)}
        else:
            raise ValueError("staged inventory contains an unsupported file type")
    return inventory


def _manifest(root):
    files = _inventory(root)
    return {
        "schema": 1,
        "product": NAME,
        "classification": "unsigned-stage-untrusted",
        "target": {"os": "linux", "architecture": "arm64", "cgo": False},
        "activation_default": False,
        "files": files,
        "binary_sha256": files["bin/mirror-integration"]["sha256"],
        "encoder_sha256": files[ENCODER_PATH]["sha256"],
    }


def _manifest_bytes(root):
    return (json.dumps(_manifest(root), sort_keys=True, separators=(",", ":")) + "\n").encode()


def stage(root, binary, encoder_binary):
    validate_binary(binary)
    validate_encoder_binary(encoder_binary)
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
        if (root / ENCODER_PATH).read_bytes() != encoder_binary.read_bytes():
            raise ValueError("staged native encoder helper differs; refusing to overwrite")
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
        target = payload / ENCODER_PATH
        shutil.copyfile(encoder_binary, target)
        target.chmod(0o755)
        (payload / f"{NAME}.service").write_text(UNIT, encoding="utf-8")
        (payload / MARKER).write_text(NAME + "\n", encoding="utf-8")
        (payload / MARKER).chmod(0o644)
        (payload / f"{NAME}.service").chmod(0o644)
        (payload / MANIFEST).write_bytes(_manifest_bytes(payload))
        (payload / MANIFEST).chmod(0o644)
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
    if stat.S_IMODE(root.stat().st_mode) != 0o755:
        raise ValueError("staged root directory permissions are invalid")
    marker = root / MARKER
    if marker.is_symlink() or not marker.is_file() or marker.read_text() != NAME + "\n":
        raise ValueError("directory is not managed by this staging tool")
    private = root / "private"
    if private.is_symlink() or not private.is_dir():
        raise ValueError("invalid private staging directory")
    expected = set(SOURCES) | {
        "bin", "bin/mirror-integration", ENCODER_PATH, "comma", "zoompilot", "private",
        MARKER, f"{NAME}.service", MANIFEST,
    }
    observed = {path.relative_to(root).as_posix() for path in root.rglob("*")
                if not path.relative_to(root).as_posix().startswith("private/")}
    if any(path.is_symlink() for path in root.rglob("*")) or observed != expected:
        raise ValueError("staged inventory changed; refusing to report managed status")
    if (root / f"{NAME}.service").read_text(encoding="utf-8") != UNIT:
        raise ValueError("staged sender unit was changed")
    manifest_path = root / MANIFEST
    if (manifest_path.is_symlink() or not manifest_path.is_file()
            or manifest_path.stat().st_size > MAX_MANIFEST_BYTES):
        raise ValueError("staged ownership manifest is missing or oversized")
    try:
        observed_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("staged ownership manifest is invalid") from error
    computed_manifest = _manifest(root)
    if observed_manifest != computed_manifest:
        if (isinstance(observed_manifest, dict)
                and observed_manifest.get("binary_sha256") != computed_manifest["binary_sha256"]):
            raise ValueError("staged sender binary digest differs from the ownership manifest")
        raise ValueError("staged files do not match the ownership manifest")
    validate_encoder_binary(root / ENCODER_PATH)
    if (manifest_path.read_bytes() != _manifest_bytes(root)
            or stat.S_IMODE(manifest_path.stat().st_mode) != 0o644):
        raise ValueError("staged ownership manifest is not canonical")
    return {"staged": True, "private_directory_empty": not any(private.iterdir()),
            "service": f"{NAME}.service", "activation_default": False,
            "manifest_sha256": _sha256(manifest_path),
            "binary_sha256": observed_manifest["binary_sha256"]}


def remove(root):
    if root.is_symlink():
        raise ValueError("refusing removal through a symlink")
    if not root.exists():
        return
    if not status(root)["private_directory_empty"]:
        raise ValueError("remove private configuration from the staging tree first")
    expected = set(SOURCES) | {
        "bin", "bin/mirror-integration", ENCODER_PATH, "comma", "zoompilot", "private",
        MARKER, f"{NAME}.service", MANIFEST,
    }
    if {path.relative_to(root).as_posix() for path in root.rglob("*")} != expected:
        raise ValueError("staged inventory changed; refusing recursive removal")
    shutil.rmtree(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("stage", "status", "remove"))
    parser.add_argument("root", type=Path)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--encoder-binary", type=Path)
    args = parser.parse_args()
    if args.action == "stage" and (args.binary is None or args.encoder_binary is None):
        parser.error("stage requires --binary and --encoder-binary")
    try:
        if args.action == "stage":
            stage(args.root, args.binary, args.encoder_binary)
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
