#!/usr/bin/env python3
"""Install/uninstall the experimental ZoomPilot capture hook safely.

The target renderer must be the exact upstream blob pinned below. Uninstall
also requires the installed renderer and helper to match this installer's
expected bytes, preventing removal over subsequent user edits.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import stat
import sys
import tempfile
from pathlib import Path

UPSTREAM_COMMIT = "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0"
UPSTREAM_BLOB = "0b3c774c82152b03f26c207a959e5562953b5363"
RENDERER_RELATIVE = Path("openpilot/system/ui/lib/application.py")
HOOK_RELATIVE = Path("openpilot/system/ui/lib/zoompilot_capture.py")
RAW_IPC_RELATIVE = Path("openpilot/system/ui/lib/zoompilot_raw_ipc.py")
CONTRACT_RELATIVE = Path("openpilot/system/ui/lib/zoompilot_media_contract.py")
MARKER = "# ZOOMPILOT_CAPTURE_HOOK"
CALL = (
  "        try:\n"
  "          if _zoompilot_capture is not None:\n"
  "            _zoompilot_capture(rl.cpu.screen)  # ZOOMPILOT_CAPTURE_HOOK\n"
  "        except Exception:\n"
  "          pass  # Optional capture cannot interrupt rendering.\n"
)
IMPORT = (
  "try:  # ZOOMPILOT_CAPTURE_HOOK\n"
  "  from .zoompilot_capture import capture as _zoompilot_capture\n"
  "except Exception:\n"
  "  _zoompilot_capture = None\n"
)


def blob_sha(data: bytes) -> str:
  return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


def hook_path() -> Path:
  return Path(__file__).with_name("capture_hook.py")


def managed_helpers() -> tuple[tuple[Path, Path], ...]:
  root = Path(__file__).resolve().parent.parent
  return (
    (HOOK_RELATIVE, hook_path()),
    (RAW_IPC_RELATIVE, root / "zoompilot/ui_source.py"),
    (CONTRACT_RELATIVE, root / "comma/media_contract.py"),
  )


def replace_if_unchanged(path: Path, expected: bytes, updated: bytes) -> None:
  """Atomically replace one regular file only if it still has expected bytes."""
  if path.is_symlink() or not path.is_file():
    raise ValueError(f"refusing to replace non-regular file: {path}")
  original = path.stat()
  fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.zoompilot-", dir=path.parent)
  temporary = Path(temporary_name)
  try:
    with os.fdopen(fd, "wb") as output:
      output.write(updated)
      output.flush()
      preserve_metadata(output.fileno(), original)
      os.fsync(output.fileno())
    if path.is_symlink() or not os.path.samestat(original, path.stat()) or path.read_bytes() != expected:
      raise ValueError(f"refusing to replace file changed during operation: {path}")
    os.replace(temporary, path)
  finally:
    try:
      temporary.unlink()
    except FileNotFoundError:
      pass


def preserve_metadata(fd: int, original: os.stat_result) -> None:
  current = os.fstat(fd)
  if (current.st_uid, current.st_gid) != (original.st_uid, original.st_gid):
    os.fchown(fd, original.st_uid, original.st_gid)
  os.fchmod(fd, stat.S_IMODE(original.st_mode))


def modified_source(pristine: bytes) -> bytes:
  source = pristine.decode("utf-8")
  if MARKER in source:
    raise ValueError("renderer already contains a ZoomPilot marker")
  # Insert import alongside imports and capture after overlays immediately
  # before end_drawing, as verified in the pinned upstream source.
  anchor_import = "import raylib_nb as rl\n"
  anchor_draw = "        rl.end_drawing()\n"
  if source.count(anchor_import) != 1 or source.count(anchor_draw) != 1:
    raise ValueError("renderer structure does not match the pinned hook anchors")
  source = source.replace(anchor_import, anchor_import + IMPORT, 1)
  source = source.replace(anchor_draw, CALL + anchor_draw, 1)
  return source.encode("utf-8")


def install(root: Path) -> None:
  renderer = root / RENDERER_RELATIVE
  helpers = tuple((root / relative, source.read_bytes())
                  for relative, source in managed_helpers())
  if renderer.is_symlink():
    raise ValueError(f"refusing install through renderer symlink: {renderer}")
  source = renderer.read_bytes()
  # Repeating the same install must never create another hook or overwrite edits.
  pristine = source.replace(CALL.encode(), b"", 1).replace(IMPORT.encode(), b"", 1)
  if (pristine != source and blob_sha(pristine) == UPSTREAM_BLOB
      and source == modified_source(pristine)
      and all(not path.is_symlink() and path.is_file() and path.read_bytes() == data
              for path, data in helpers)):
    print("Capture hook already installed")
    return
  if blob_sha(source) != UPSTREAM_BLOB:
    raise ValueError(f"refusing install: {renderer} is not pinned upstream blob {UPSTREAM_BLOB}")
  for path, _ in helpers:
    if path.exists() or path.is_symlink():
      raise ValueError(f"refusing install: helper already exists: {path}")
  updated = modified_source(source)
  created_helpers = []
  try:
    # Establish ownership of every helper path before replacing renderer source.
    for helper, helper_bytes in helpers:
      with helper.open("xb") as output:
        created = os.fstat(output.fileno())
        created_helpers.append((helper, created, helper_bytes))
        output.write(helper_bytes)
        output.flush()
        preserve_metadata(output.fileno(), renderer.stat())
        os.fsync(output.fileno())
    replace_if_unchanged(renderer, source, updated)
  except Exception:
    # Remove only helper inodes created by this transaction with expected bytes.
    for helper, created, helper_bytes in reversed(created_helpers):
      try:
        if (helper.is_file() and not helper.is_symlink()
            and os.path.samestat(created, helper.stat())
            and helper.read_bytes() == helper_bytes):
          helper.unlink()
      except OSError:
        pass
    raise
  print(f"Installed optional capture hook for upstream {UPSTREAM_COMMIT} in {root}")


def uninstall(root: Path) -> None:
  renderer = root / RENDERER_RELATIVE
  helpers = tuple((root / relative, source.read_bytes())
                  for relative, source in managed_helpers())
  if renderer.is_symlink() or any(path.is_symlink() for path, _ in helpers):
    raise ValueError("refusing uninstall through symlinks")
  source = renderer.read_bytes()
  if blob_sha(source) == UPSTREAM_BLOB and not any(path.exists() for path, _ in helpers):
    print("Capture hook already absent")
    return
  pristine = source.decode("utf-8")
  if pristine.count(CALL) != 1 or pristine.count(IMPORT) != 1:
    raise ValueError("refusing uninstall: renderer hook is missing or was edited")
  restored = pristine.replace(CALL, "", 1).replace(IMPORT, "", 1).encode("utf-8")
  if blob_sha(restored) != UPSTREAM_BLOB:
    raise ValueError("refusing uninstall: removing hook would not restore pinned upstream bytes")
  for helper, helper_bytes in helpers:
    if not helper.is_file() or helper.read_bytes() != helper_bytes:
      raise ValueError(f"refusing uninstall: helper is missing or was edited: {helper}")
  replace_if_unchanged(renderer, source, restored)
  for helper, _ in helpers:
    helper.unlink()
  print(f"Removed optional capture hook from {root}")


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("action", choices=("install", "uninstall"))
  parser.add_argument("openpilot_root", type=Path, help="OpenPilot checkout root")
  args = parser.parse_args(argv)
  try:
    (install if args.action == "install" else uninstall)(args.openpilot_root.resolve())
  except (OSError, ValueError) as exc:
    print(f"error: {exc}", file=sys.stderr)
    return 2
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
