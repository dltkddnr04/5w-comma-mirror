"""Verify the self-contained unsigned sender bundle before any installer action."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys


PRODUCT = "5w-comma-mirror-webrtc"
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
SOURCE_SHA = re.compile(r"[0-9a-f]{40,64}\Z")
SUPPORT_FILES = (
    "install.sh",
    "scripts/install_webrtc_sender.py",
    "scripts/stage_webrtc_sender.py",
    "scripts/verify_webrtc_sender_bundle.py",
    "scripts/capture_hook_transaction.py",
    "scripts/parked_sender_flow.py",
    "scripts/collect_webrtc_target_evidence.py",
    "docs/webrtc-sender-installation.md",
    "comma/__init__.py",
    "comma/media_contract.py",
    "comma/media_ipc_v3.py",
    "zoompilot/capture_hook.py",
    "zoompilot/install_capture.py",
    "zoompilot/lan_supervisor.py",
    "zoompilot/tls_identity.py",
    "zoompilot/ui_source.py",
    "zoompilot/mici_control.py",
    "zoompilot/mici_panel.py",
)
REQUIRED_MODES = {name: (0o755 if name == "install.sh" else 0o644)
                  for name in SUPPORT_FILES}
REQUIRED_DIRECTORY_MODES = {name: 0o755 for name in
                            ("scripts", "docs", "comma", "zoompilot", "payload")}


class BundleError(ValueError):
    pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise BundleError("duplicate JSON key")
        result[key] = value
    return result


def _safe_relative(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if not name or path.is_absolute() or "\\" in name or any(part in {"", ".", ".."} for part in path.parts):
        raise BundleError("bundle contains an unsafe relative path")
    return path


def _tree(root: Path) -> tuple[dict, dict]:
    files, directories = {}, {}
    for base, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(base)
        for name in tuple(dirnames):
            path = current / name
            rel = path.relative_to(root).as_posix()
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise BundleError("bundle contains a symlink or non-directory path")
            directories[rel] = stat.S_IMODE(info.st_mode)
        for name in filenames:
            path = current / name
            rel = path.relative_to(root).as_posix()
            _safe_relative(rel)
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise BundleError("bundle contains a symlink, hardlink, or special file")
            files[rel] = {"mode": stat.S_IMODE(info.st_mode), "size": info.st_size,
                          "sha256": _sha256(path)}
    return files, directories


def _checksums(root: Path, expected_names: set[str]) -> None:
    path = root / "SHA256SUMS"
    if path.is_symlink() or not path.is_file() or stat.S_IMODE(path.stat().st_mode) != 0o644:
        raise BundleError("SHA256SUMS is missing or has unsafe permissions")
    try:
        lines = path.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError) as exc:
        raise BundleError("SHA256SUMS is unreadable") from exc
    observed = {}
    for line in lines:
        if len(line) < 67 or line[64:66] != "  ":
            raise BundleError("SHA256SUMS has a malformed line")
        digest, name = line[:64], line[66:]
        _safe_relative(name)
        if not DIGEST.fullmatch(digest) or name in observed:
            raise BundleError("SHA256SUMS has a duplicate or invalid entry")
        observed[name] = digest
    if set(observed) != expected_names:
        raise BundleError("SHA256SUMS inventory differs from the package")
    for name, digest in observed.items():
        target = root.joinpath(*_safe_relative(name).parts)
        if target.is_symlink() or not target.is_file() or _sha256(target) != digest:
            raise BundleError(f"bundle checksum mismatch: {name}")


def verify(root: Path, expected_manifest_sha256: str) -> dict:
    if not DIGEST.fullmatch(expected_manifest_sha256 or ""):
        raise BundleError("an independently reviewed bundle-manifest SHA-256 is required")
    root = Path(root)
    if root.is_symlink() or not root.is_dir() or stat.S_IMODE(root.stat().st_mode) != 0o755:
        raise BundleError("bundle root is missing or unsafe")
    manifest_path = root / "bundle-manifest.json"
    if manifest_path.is_symlink() or not manifest_path.is_file() or manifest_path.stat().st_size > MAX_MANIFEST_BYTES:
        raise BundleError("bundle manifest is missing or oversized")
    raw_manifest = manifest_path.read_bytes()
    if _sha256(manifest_path) != expected_manifest_sha256:
        raise BundleError("external bundle-manifest digest mismatch")
    try:
        manifest = json.loads(raw_manifest.decode("utf-8"), object_pairs_hook=_pairs)
    except (UnicodeError, json.JSONDecodeError, BundleError) as exc:
        raise BundleError("bundle manifest is invalid JSON") from exc
    expected_keys = {"schema", "product", "classification", "source_sha", "stage_manifest_sha256",
                     "files", "directories"}
    if (not isinstance(manifest, dict) or set(manifest) != expected_keys
            or type(manifest.get("schema")) is not int or manifest["schema"] != 1
            or manifest.get("product") != PRODUCT
            or manifest.get("classification") != "unsigned-inactive-bundle"
            or not SOURCE_SHA.fullmatch(str(manifest.get("source_sha", "")))
            or not DIGEST.fullmatch(str(manifest.get("stage_manifest_sha256", "")))
            or not isinstance(manifest.get("files"), dict)
            or not isinstance(manifest.get("directories"), dict)
            or raw_manifest != (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()):
        raise BundleError("bundle manifest does not match the fixed unsigned package contract")
    expected_files = manifest.get("files")
    expected_directories = manifest.get("directories")
    if not isinstance(expected_files, dict) or not isinstance(expected_directories, dict):
        raise BundleError("bundle inventory is malformed")
    if not set(SUPPORT_FILES) <= set(expected_files):
        raise BundleError("bundle omits a required install entry point or runtime dependency")
    files, directories = _tree(root)
    if set(files) != set(expected_files) | {"bundle-manifest.json", "BUNDLE-MANIFEST-SHA256", "SHA256SUMS"}:
        raise BundleError("bundle file inventory differs from its manifest")
    if set(directories) != set(expected_directories):
        raise BundleError("bundle directory inventory differs from its manifest")
    if stat.S_IMODE(manifest_path.stat().st_mode) != 0o644:
        raise BundleError("bundle manifest permissions are unsafe")
    sidecar = root / "BUNDLE-MANIFEST-SHA256"
    if sidecar.is_symlink() or not sidecar.is_file() or sidecar.read_text(encoding="ascii") != expected_manifest_sha256 + "\n":
        raise BundleError("bundle manifest digest sidecar differs")
    for name, record in expected_files.items():
        _safe_relative(name)
        if (not isinstance(record, dict) or set(record) != {"mode", "size", "sha256"}
                or type(record["mode"]) is not int or type(record["size"]) is not int
                or not isinstance(record["sha256"], str) or not DIGEST.fullmatch(record["sha256"])
                or files.get(name) != record):
            raise BundleError(f"bundle file differs from its manifest: {name}")
    if any(files[name]["mode"] != mode for name, mode in REQUIRED_MODES.items()):
        raise BundleError("bundle entry point or support-file permissions differ from the fixed contract")
    for name, mode in expected_directories.items():
        _safe_relative(name)
        if type(mode) is not int or directories.get(name) != mode:
            raise BundleError(f"bundle directory differs from its manifest: {name}")
    if any(directories.get(name) != mode for name, mode in REQUIRED_DIRECTORY_MODES.items()):
        raise BundleError("bundle support directories differ from the fixed permission contract")
    checksum_names = set(expected_files) | {"bundle-manifest.json", "BUNDLE-MANIFEST-SHA256"}
    _checksums(root, checksum_names)

    sys.path.insert(0, str(root))
    try:
        from scripts import stage_webrtc_sender as stager
        stage_root = root / "payload" / PRODUCT
        stage_status = stager.status(stage_root)
    except (ImportError, OSError, ValueError) as exc:
        raise BundleError("bundled stage failed its own manifest validation") from exc
    if (stage_status.get("activation_default") is not False
            or not stage_status.get("private_directory_empty")
            or _sha256(stage_root / stager.MANIFEST) != manifest["stage_manifest_sha256"]):
        raise BundleError("sender payload is not the exact inactive staged tree")
    return {"verified": True, "classification": manifest["classification"],
            "source_sha": manifest["source_sha"],
            "stage_manifest_sha256": manifest["stage_manifest_sha256"],
            "activation_default": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--expected-manifest-sha256", required=True)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(verify(args.root, args.expected_manifest_sha256), sort_keys=True))
    except (BundleError, OSError, ValueError) as exc:
        print(f"sender bundle refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
