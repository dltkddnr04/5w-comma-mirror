"""Assemble one source-bound, unsigned sender installer bundle."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import stage_webrtc_sender as stager
from scripts import verify_webrtc_sender_bundle as verifier


SHA = re.compile(r"[0-9a-f]{40,64}\Z")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _copy_regular(source: Path, destination: Path, mode: int):
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError(f"bundle source is not a private regular file: {source}")
    destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    shutil.copyfile(source, destination)
    destination.chmod(mode)


def _inventory(root: Path):
    files, directories = {}, {}
    for base, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(base)
        for name in dirnames:
            path = current / name
            info = path.lstat()
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("output bundle contains a symlink or special directory")
            directories[path.relative_to(root).as_posix()] = stat.S_IMODE(info.st_mode)
        for name in filenames:
            path = current / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("output bundle contains a symlink, hardlink, or special file")
            files[path.relative_to(root).as_posix()] = {
                "mode": stat.S_IMODE(info.st_mode), "size": info.st_size, "sha256": _sha(path.read_bytes())
            }
    return files, directories


def build(stage: Path, source_sha: str, output: Path) -> str:
    if not SHA.fullmatch(source_sha):
        raise ValueError("an exact source commit SHA is required")
    stage = Path(stage).resolve(strict=True)
    if stage.is_symlink() or stager.status(stage).get("activation_default") is not False:
        raise ValueError("input must be an inactive, integrity-checked sender stage")
    if not stager.status(stage).get("private_directory_empty"):
        raise ValueError("sender stage must not contain private configuration")
    output = Path(output)
    if output.exists() or output.is_symlink():
        raise ValueError("bundle output must not already exist")
    output.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".webrtc-bundle-", dir=output.parent) as temporary:
        temp_root = Path(temporary)
        root = temp_root / "bundle"
        root.mkdir(mode=0o755)
        root.chmod(0o755)
        for relative in verifier.SUPPORT_FILES:
            source = stager.REPO / relative if relative == "install.sh" else stager.REPO / relative
            if relative == "install.sh":
                source = stager.REPO / "scripts/webrtc_sender_install.sh"
            mode = 0o755 if relative == "install.sh" else 0o644
            _copy_regular(source, root / relative, mode)
        payload = root / "payload" / stager.NAME
        shutil.copytree(stage, payload, symlinks=False)
        for name in ("scripts", "docs", "comma", "zoompilot", "payload"):
            (root / name).chmod(0o755)
        for path in (payload, *payload.rglob("*")):
            if path.is_symlink():
                raise ValueError("staged payload contains a symlink")
        files, directories = _inventory(root)
        stage_manifest_sha = _sha((payload / stager.MANIFEST).read_bytes())
        manifest = {
            "schema": 1,
            "product": stager.NAME,
            "classification": "unsigned-inactive-bundle",
            "source_sha": source_sha,
            "stage_manifest_sha256": stage_manifest_sha,
            "files": files,
            "directories": directories,
        }
        manifest_bytes = _canonical(manifest)
        (root / "bundle-manifest.json").write_bytes(manifest_bytes)
        (root / "bundle-manifest.json").chmod(0o644)
        manifest_sha = _sha(manifest_bytes)
        (root / "BUNDLE-MANIFEST-SHA256").write_text(manifest_sha + "\n", encoding="ascii")
        (root / "BUNDLE-MANIFEST-SHA256").chmod(0o644)
        sums = []
        for relative in sorted((*files.keys(), "bundle-manifest.json", "BUNDLE-MANIFEST-SHA256")):
            sums.append(f"{_sha((root / relative).read_bytes())}  {relative}\n")
        (root / "SHA256SUMS").write_text("".join(sums), encoding="ascii")
        (root / "SHA256SUMS").chmod(0o644)
        result = verifier.verify(root, manifest_sha)
        if result["source_sha"] != source_sha:
            raise ValueError("bundle source provenance changed during assembly")
        os.rename(root, output)
    return manifest_sha


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        manifest_sha = build(args.stage, args.source_sha, args.output)
        print(json.dumps({"bundle": str(args.output), "bundle_manifest_sha256": manifest_sha,
                          "activation_default": False, "classification": "unsigned-inactive-bundle"},
                         sort_keys=True))
    except (OSError, ValueError) as exc:
        print(f"sender bundle build failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
