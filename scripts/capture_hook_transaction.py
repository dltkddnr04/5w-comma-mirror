#!/usr/bin/env python3
"""Plan/apply only the exact pinned optional ZoomPilot renderer hook."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import install_webrtc_sender as sender
from scripts import verify_webrtc_sender_bundle as bundle_verifier
from zoompilot import install_capture


def _canonical(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read(root: Path, relative: Path, *, maximum: int = 16 * 1024 * 1024) -> bytes:
    path = root
    for component in relative.parts:
        path = path / component
        if path.is_symlink():
            raise sender.InstallError(f"pinned hook path traverses a symlink: {relative.as_posix()}")
    if not path.is_file():
        raise sender.InstallError(f"pinned hook path is missing or unsafe: {relative.as_posix()}")
    info = path.stat()
    if info.st_nlink != 1 or info.st_size > maximum:
        raise sender.InstallError(f"pinned hook path exceeds safe file bounds: {relative.as_posix()}")
    return path.read_bytes()


def _inspect(root: Path) -> tuple[str, dict]:
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise sender.InstallError("ZoomPilot checkout root is missing or unsafe")
    renderer = _read(root, install_capture.RENDERER_RELATIVE)
    settings = _read(root, install_capture.SETTINGS_RELATIVE)
    helpers = {}
    for relative, expected_source in install_capture.managed_helpers():
        target = root / relative
        if target.is_symlink():
            raise sender.InstallError(f"managed capture helper is a symlink: {relative.as_posix()}")
        if target.exists():
            helpers[relative.as_posix()] = _sha(_read(root, relative))
        else:
            helpers[relative.as_posix()] = None

    call, hook_import = install_capture.CALL.encode(), install_capture.IMPORT.encode()
    panel_tile = install_capture.SETTINGS_TILE.encode()
    panel_import = install_capture.SETTINGS_IMPORT.encode()
    if (call not in renderer and hook_import not in renderer
            and panel_tile not in settings and panel_import not in settings
            and not any(helpers.values())):
        if (install_capture.blob_sha(renderer) != install_capture.UPSTREAM_BLOB
                or install_capture.blob_sha(settings) != install_capture.SETTINGS_UPSTREAM_BLOB):
            raise sender.InstallError("renderer or MICI Settings is not the exact pinned upstream source")
        return "absent", {"renderer_sha256": _sha(renderer), "settings_sha256": _sha(settings), "helpers": helpers}

    if renderer.count(call) != 1 or renderer.count(hook_import) != 1:
        raise sender.InstallError("renderer has a partial or duplicate capture hook")
    pristine = renderer.replace(call, b"", 1).replace(hook_import, b"", 1)
    if (install_capture.blob_sha(pristine) != install_capture.UPSTREAM_BLOB
            or renderer != install_capture.modified_source(pristine)):
        raise sender.InstallError("renderer hook differs from the exact pinned patch")
    settings_text = settings.decode("utf-8")
    if settings_text.count(install_capture.SETTINGS_TILE) != 1 or settings_text.count(install_capture.SETTINGS_IMPORT) != 1:
        raise sender.InstallError("MICI Settings panel patch is missing or differs from the pinned patch")
    pristine_settings = settings_text.replace(install_capture.SETTINGS_TILE, "\n", 1).replace(
        install_capture.SETTINGS_IMPORT, "", 1).encode("utf-8")
    if (install_capture.blob_sha(pristine_settings) != install_capture.SETTINGS_UPSTREAM_BLOB
            or settings != install_capture.modified_settings_source(pristine_settings)):
        raise sender.InstallError("MICI Settings patch differs from the exact pinned patch")
    expected_helpers = {relative.as_posix(): data for relative, data in install_capture.managed_helpers()}
    for name, expected_source in expected_helpers.items():
        target = root / name
        if not target.is_file() or target.is_symlink() or _read(root, Path(name)) != expected_source.read_bytes():
            raise sender.InstallError(f"capture helper is missing or changed: {name}")
    return "installed", {"renderer_sha256": _sha(renderer), "settings_sha256": _sha(settings), "helpers": helpers}


def _rollback_partial_remove(root: Path, renderer_before: bytes, settings_before: bytes,
                              helper_snapshots: list[tuple[Path, bytes, os.stat_result]]) -> None:
    """Restore the exact installed hook only while every observed path is known."""
    renderer = root / install_capture.RENDERER_RELATIVE
    settings = root / install_capture.SETTINGS_RELATIVE
    pristine = renderer_before.replace(install_capture.CALL.encode(), b"", 1).replace(
        install_capture.IMPORT.encode(), b"", 1)
    if renderer.is_symlink() or not renderer.is_file():
        raise sender.InstallError("cannot safely restore capture hook after removal failure")
    current_renderer = renderer.read_bytes()
    if settings.is_symlink() or not settings.is_file():
        raise sender.InstallError("cannot safely restore MICI Settings after removal failure")
    current_settings = settings.read_bytes()
    if current_renderer not in (renderer_before, pristine):
        raise sender.InstallError("renderer changed during failed hook removal; left for review")
    pristine_settings = settings_before.replace(install_capture.SETTINGS_TILE.encode(), b"\n", 1).replace(
        install_capture.SETTINGS_IMPORT.encode(), b"", 1)
    if current_settings not in (settings_before, pristine_settings):
        raise sender.InstallError("MICI Settings changed during failed hook removal; left for review")

    for path, expected, original in helper_snapshots:
        if path.is_symlink():
            raise sender.InstallError("helper path changed during failed hook removal; left for review")
        if path.exists():
            observed = path.stat()
            if (not stat.S_ISREG(observed.st_mode) or not os.path.samestat(original, observed)
                    or path.read_bytes() != expected):
                raise sender.InstallError("helper changed during failed hook removal; left for review")

    # Recreate only helper inodes the preflight saw and the failed exact removal
    # has since unlinked. Restore helpers before making the renderer reference them.
    for path, expected, original in helper_snapshots:
        if path.exists():
            continue
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        try:
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(expected)
                stream.flush()
                install_capture.preserve_metadata(fd, original)
                os.fsync(fd)
        finally:
            os.close(fd)
    if current_renderer == pristine:
        install_capture.replace_if_unchanged(renderer, pristine, renderer_before)
    if current_settings == pristine_settings:
        install_capture.replace_if_unchanged(settings, pristine_settings, settings_before)
    state, _ = _inspect(root)
    if state != "installed":
        raise sender.InstallError("capture hook removal failed and exact prior state could not be restored")


def make_plan(root: Path, action: str, *, display_root: str = "/data/openpilot",
              bundle_manifest_sha256: str, target_evidence_sha256: str) -> tuple[dict, str]:
    if action not in {"install", "remove"}:
        raise sender.InstallError("capture-hook action is unsupported")
    if (re.fullmatch(r"[0-9a-f]{64}", bundle_manifest_sha256 or "") is None
            or re.fullmatch(r"[0-9a-f]{64}", target_evidence_sha256 or "") is None):
        raise sender.InstallError("capture-hook plan requires exact bundle and target-evidence digests")
    state, observed = _inspect(root)
    if action == "install":
        operation = "no-op" if state == "installed" else "install-exact-pinned-hook"
    else:
        operation = "no-op" if state == "absent" else "remove-exact-pinned-hook"
    plan = {
        "schema": 1, "product": sender.PRODUCT, "operation": operation,
        "root": display_root, "zoompilot_commit": install_capture.UPSTREAM_COMMIT,
        "renderer": install_capture.RENDERER_RELATIVE.as_posix(),
        "settings": install_capture.SETTINGS_RELATIVE.as_posix(),
        "bundle_manifest_sha256": bundle_manifest_sha256,
        "target_evidence_sha256": target_evidence_sha256,
        "state": state, **observed,
    }
    return plan, _sha(_canonical(plan))


def apply(root: Path, action: str, approved_plan_sha256: str, *, display_root: str = "/data/openpilot",
          bundle_manifest_sha256: str, target_evidence_sha256: str) -> str:
    plan, plan_sha = make_plan(root, action, display_root=display_root,
                               bundle_manifest_sha256=bundle_manifest_sha256,
                               target_evidence_sha256=target_evidence_sha256)
    if approved_plan_sha256 != plan_sha:
        raise sender.InstallError("approval digest does not match the current capture-hook plan")
    if plan["operation"] == "no-op":
        return "already-installed" if action == "install" else "already-absent"
    if action == "install":
        install_capture.install(Path(root))
    else:
        renderer = Path(root) / install_capture.RENDERER_RELATIVE
        settings = Path(root) / install_capture.SETTINGS_RELATIVE
        renderer_before = _read(Path(root), install_capture.RENDERER_RELATIVE)
        settings_before = _read(Path(root), install_capture.SETTINGS_RELATIVE)
        helper_snapshots = []
        for relative, _expected_source in install_capture.managed_helpers():
            path = Path(root) / relative
            data = _read(Path(root), relative)
            helper_snapshots.append((path, data, path.stat()))
        try:
            install_capture.uninstall(Path(root))
        except Exception as exc:
            try:
                _rollback_partial_remove(Path(root), renderer_before, settings_before, helper_snapshots)
            except Exception as rollback_exc:
                raise sender.InstallError(
                    f"capture hook removal failed; rollback also refused: {rollback_exc}") from exc
            raise sender.InstallError("capture hook removal failed; prior installed state was restored") from exc
    final_state, _ = _inspect(root)
    expected = "installed" if action == "install" else "absent"
    if final_state != expected:
        raise sender.InstallError("capture-hook operation did not reach its planned final state")
    return expected


def _cli(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan-install", "install", "plan-remove", "remove", "status"))
    parser.add_argument("--target-evidence", type=Path)
    parser.add_argument("--target-evidence-sha256")
    parser.add_argument("--bundle-manifest-sha256", required=True)
    parser.add_argument("--approve-plan-sha256")
    args = parser.parse_args(argv)
    mutating = args.action in {"install", "remove"}
    if not args.target_evidence or not args.target_evidence_sha256:
        parser.error("reviewed target evidence and its digest are required")
    if mutating and (os.geteuid() != 0 or not args.approve_plan_sha256):
        parser.error("hook changes require root and the exact reviewed plan digest")
    if sys.platform != "linux":
        parser.error("target hook operations are supported only on Linux AGNOS")
    try:
        evidence, evidence_sha = sender._read_evidence_cli(
            args.target_evidence, args.target_evidence_sha256)
        sender.validate_runtime_identity(evidence)
        bundle_root = Path(__file__).resolve().parents[1]
        bundle_verifier.verify(bundle_root, args.bundle_manifest_sha256)
        root = Path(evidence["openpilot_root"])
        if root != Path("/data/openpilot"):
            raise sender.InstallError("capture hook is restricted to the pinned /data/openpilot checkout")
        operation = "remove" if args.action in {"plan-remove", "remove"} else "install"
        plan, plan_sha = make_plan(root, operation,
                                   bundle_manifest_sha256=args.bundle_manifest_sha256,
                                   target_evidence_sha256=evidence_sha)
        if args.action == "status":
            print(json.dumps({"state": plan["state"], "renderer_sha256": plan["renderer_sha256"],
                              "settings_sha256": plan["settings_sha256"],
                              "zoompilot_commit": plan["zoompilot_commit"]}, sort_keys=True))
        elif mutating:
            result = apply(root, operation, args.approve_plan_sha256,
                           bundle_manifest_sha256=args.bundle_manifest_sha256,
                           target_evidence_sha256=evidence_sha)
            print(json.dumps({"result": result, "target_evidence_sha256": evidence_sha}, sort_keys=True))
        else:
            print(json.dumps({"plan": plan, "approval_sha256": plan_sha,
                              "target_evidence_sha256": evidence_sha}, sort_keys=True))
    except (sender.InstallError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"capture-hook operation refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
