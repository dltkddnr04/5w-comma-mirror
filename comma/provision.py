"""Transactional install, status, and removal for the parked Comma viewer.

The installer owns only its managed data directory, its dedicated systemd unit,
and the inverseable capture hook installed by ``zoompilot/install_capture.py``.
It never edits the UI's existing capture configuration.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import signal
import shutil
import stat
import subprocess
import sys
import fcntl
import http.client
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import provision_system

APP_NAME = "5w-comma-mirror"
STATE_NAME = APP_NAME
UNIT_NAME = f"{APP_NAME}.service"
DEFAULT_STATE_DIR = Path("/data") / STATE_NAME
CAPTURE_CONFIG_RELATIVE = Path(".config/zoompilot/capture.json")
MANIFEST = "state.json"
ENV_FILE = "secrets.env"
CAPTURE_FILE = "capture.json"
PACKAGE_DIR = "comma"
PACKAGE_FILES = ("__init__.py", "frame_sender.py", "discovery.py", "web_viewer.py", "feeds.py")
MANIFEST_VERSION = 3
PREVIEW3_MANIFEST_VERSION = 2
LEGACY_MANIFEST_VERSION = 1

Runner = Callable[..., Any]


class ProvisionError(RuntimeError):
  """A provisioning operation could not safely complete."""


@contextmanager
def _provision_lock():
  descriptor = os.open("/run/5w-comma-mirror-provision.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
  try:
    info = os.fstat(descriptor)
    if info.st_uid != 0 or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
      raise ProvisionError("unsafe provisioning lock file")
    fcntl.flock(descriptor, fcntl.LOCK_EX)
    yield
  finally:
    os.close(descriptor)


@contextmanager
def _unit_mount(unit_dir: Path | None):
  if unit_dir is not None:
    yield
  else:
    with provision_system.writable_unit_mount():
      yield


def _capture_paths(root: Path) -> tuple[Path, Path]:
  renderer = root / "openpilot/system/ui/lib/application.py"
  helper = root / "openpilot/system/ui/lib/zoompilot_capture.py"
  return renderer, helper


def _remove_capture_hook_pinned(root: Path, helper_blob: str) -> tuple[bytes, os.stat_result]:
  """Remove a pinned older helper after verifying both local artifacts."""
  from zoompilot import install_capture as installer
  renderer, helper = _capture_paths(root)
  _preflight_capture(root, installed=True, expected_helper_blob=helper_blob)
  source = renderer.read_bytes()
  helper_info = helper.stat()
  helper_bytes = helper.read_bytes()
  restored = source.decode("utf-8")
  if restored.count(installer.CALL) != 1 or restored.count(installer.IMPORT) != 1:
    raise ProvisionError("refusing legacy hook removal because renderer markers changed")
  restored = restored.replace(installer.CALL, "", 1).replace(installer.IMPORT, "", 1).encode("utf-8")
  if installer.blob_sha(restored) != installer.UPSTREAM_BLOB:
    raise ProvisionError("refusing legacy hook removal because it does not restore pinned renderer bytes")
  installer.replace_if_unchanged(renderer, source, restored)
  try:
    helper.unlink()
  except OSError:
    installer.replace_if_unchanged(renderer, restored, source)
    raise
  return helper_bytes, helper_info


def _restore_capture_hook_pinned(root: Path, helper_bytes: bytes, helper_info: os.stat_result) -> None:
  from zoompilot import install_capture as installer
  renderer, helper = _capture_paths(root)
  pristine = renderer.read_bytes()
  if installer.blob_sha(pristine) != installer.UPSTREAM_BLOB or helper.exists():
    raise ProvisionError("cannot restore preview.2 capture hook over changed files")
  _atomic_write(helper, helper_bytes, stat.S_IMODE(helper_info.st_mode))
  os.chown(helper, helper_info.st_uid, helper_info.st_gid)
  try:
    installer.replace_if_unchanged(renderer, pristine, installer.modified_source(pristine))
  except Exception:
    helper.unlink(missing_ok=True)
    raise


def _preflight_capture(root: Path, *, installed: bool = False, legacy_helper: bool = False,
                      expected_helper_blob: str | None = None) -> None:
  try:
    from zoompilot import install_capture as installer
  except ImportError as exc:
    raise ProvisionError("pinned ZoomPilot capture installer is missing from the source bundle") from exc
  renderer, helper = _capture_paths(root)
  if renderer.parent.resolve() != renderer.parent or renderer.is_symlink() or not renderer.is_file():
    raise ProvisionError(f"renderer is missing or unsafe: {renderer}")
  if helper.is_symlink():
    raise ProvisionError(f"capture helper is a symlink: {helper}")
  source = renderer.read_bytes()
  if installed:
    expected = source.replace(installer.CALL.encode(), b"", 1).replace(installer.IMPORT.encode(), b"", 1)
    if installer.blob_sha(expected) != installer.UPSTREAM_BLOB:
      raise ProvisionError("installed renderer hook is missing or was changed")
    if not helper.is_file():
      raise ProvisionError("installed capture helper is missing")
    helper_bytes = helper.read_bytes()
    if expected_helper_blob is not None:
      valid_helper = _git_blob_sha(helper_bytes) == expected_helper_blob
    elif legacy_helper:
      valid_helper = _git_blob_sha(helper_bytes) == provision_system.PREVIEW2_CAPTURE_HELPER_BLOB
    else:
      valid_helper = helper_bytes == installer.hook_path().read_bytes()
    if not valid_helper:
      raise ProvisionError("installed capture helper is missing or was changed")
    return
  if installer.blob_sha(source) != installer.UPSTREAM_BLOB:
    raise ProvisionError(f"refusing install: renderer is not pinned upstream blob {installer.UPSTREAM_BLOB}")
  if helper.exists():
    raise ProvisionError(f"refusing install: unowned capture helper already exists: {helper}")


def _wait_for_sender(address: str, timeout: float = 15.0) -> bool:
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    # Probe the same private interface address that clients will use. The
    # service intentionally does not expose its viewer API on loopback.
    connection = http.client.HTTPConnection(address, 8765, timeout=1.0)
    try:
      connection.request("GET", "/v1/status")
      response = connection.getresponse()
      if response.status == 200:
        import json
        body = response.read(65537)
        if len(body) <= 65536:
          payload = json.loads(body)
          if isinstance(payload, dict) and payload.get("status") == "ready":
            return True
    except (OSError, http.client.HTTPException, ValueError):
      pass
    finally:
      connection.close()
    time.sleep(0.25)
  return False


def _wait_for_preview2_sender(publisher_token: str, timeout: float = 10.0) -> bool:
  deadline = time.monotonic() + timeout
  while time.monotonic() < deadline:
    connection = http.client.HTTPConnection("127.0.0.1", 8766, timeout=1.0)
    try:
      connection.request("GET", "/v1/capture/interest", headers={"Authorization": f"Bearer {publisher_token}"})
      response = connection.getresponse()
      if response.status == 200:
        response.read(256)
        return True
    except (OSError, http.client.HTTPException):
      pass
    finally:
      connection.close()
    time.sleep(0.25)
  return False


def _ready_or_raise(readiness_check: Callable[[str], bool] | None, address: str) -> None:
  ready = readiness_check(address) if readiness_check else _wait_for_sender(address)
  if not ready:
    raise ProvisionError("sender service did not become ready; installation was rolled back")


def _state_dir(home: Path | None = None, state_dir: Path | None = None) -> Path:
  if state_dir is not None:
    return Path(state_dir)
  # A home override is a test seam; on AGNOS /home is volatile and the durable
  # default is deliberately /data.
  if home is not None:
    return Path(home) / ".local" / "share" / APP_NAME
  return DEFAULT_STATE_DIR


def _unit_path(unit_dir: Path | None = None) -> Path:
  return (Path(unit_dir) / UNIT_NAME) if unit_dir is not None else provision_system.sender_unit_path()


def _run(runner: Runner, command: list[str]) -> Any:
  try:
    return runner(command, check=False, capture_output=True, text=True)
  except OSError as exc:
    raise ProvisionError(f"could not run {command[0]}: {exc}") from exc


def _run_ok(runner: Runner, command: list[str], operation: str) -> Any:
  result = _run(runner, command)
  if getattr(result, "returncode", 1) != 0:
    detail = (getattr(result, "stderr", "") or getattr(result, "stdout", "") or "").strip()
    suffix = f": {detail}" if detail else ""
    raise ProvisionError(f"{operation} failed{suffix}")
  return result


def _atomic_write(path: Path, data: bytes, mode: int) -> None:
  path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  if path.parent.is_symlink():
    raise ProvisionError(f"refusing to write through symlink directory: {path.parent}")
  fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
  temp = Path(name)
  try:
    with os.fdopen(fd, "wb") as output:
      output.write(data)
      output.flush()
      os.fsync(output.fileno())
    os.chmod(temp, mode)
    os.replace(temp, path)
  finally:
    try:
      temp.unlink()
    except FileNotFoundError:
      pass


def _check_secure_file(path: Path) -> bytes:
  if path.is_symlink() or not path.is_file():
    raise ProvisionError(f"refusing to read non-regular capture config: {path}")
  info = path.stat()
  if stat.S_IMODE(info.st_mode) & 0o077:
    raise ProvisionError(f"capture config must have mode 0600: {path}")
  return path.read_bytes()


def _reuse_publisher_token(home: Path, uid: int) -> str | None:
  """Read a valid legacy token without changing its config file."""
  path = home / CAPTURE_CONFIG_RELATIVE
  if not path.exists() and not path.is_symlink():
    return None
  if path.is_symlink() or not path.is_file() or path.stat().st_uid != uid:
    raise ProvisionError(f"existing ZoomPilot capture config is not a regular UI-owned file: {path}")
  try:
    payload = json.loads(_check_secure_file(path))
  except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
    raise ProvisionError(f"existing ZoomPilot capture config is unreadable: {exc}") from exc
  if not isinstance(payload, dict):
    raise ProvisionError(f"existing ZoomPilot capture config is invalid: {path}")
  token = payload.get("token")
  url = payload.get("url")
  if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,256}", token):
    raise ProvisionError(f"existing ZoomPilot capture config has no valid token: {path}")
  if not isinstance(url, str):
    raise ProvisionError(f"existing ZoomPilot capture config has no valid URL: {path}")
  parsed = urlsplit(url)
  if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
    raise ProvisionError(f"existing ZoomPilot capture config URL is not loopback: {path}")
  return token


def _capture_config(token: str) -> bytes:
  return (json.dumps({"url": "http://127.0.0.1:8766", "token": token}, separators=(",", ":")) + "\n").encode()


def _manifest(root: Path, unit: Path, user: str, uid: int, interface: str, viewer_host: str | None,
              publisher_token: str) -> bytes:
  data = {
    "version": MANIFEST_VERSION,
    "openpilot_root": str(root),
    "unit_path": str(unit),
    "user": user,
    "uid": uid,
    "interface": interface,
    "viewer_host": viewer_host,
    "publisher_token": publisher_token,
  }
  return (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _read_manifest(state_dir: Path) -> dict[str, Any] | None:
  path = state_dir / MANIFEST
  if not path.exists():
    return None
  if path.is_symlink() or not path.is_file():
    raise ProvisionError(f"managed state manifest is not a regular file: {path}")
  try:
    data = json.loads(path.read_text(encoding="utf-8"))
  except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
    raise ProvisionError(f"managed state manifest is invalid: {exc}") from exc
  if not isinstance(data, dict) or data.get("version") not in (
      LEGACY_MANIFEST_VERSION, PREVIEW3_MANIFEST_VERSION, MANIFEST_VERSION):
    raise ProvisionError("managed state manifest has an unsupported version")
  return data


def _prepare_source(state_dir: Path) -> None:
  dest = state_dir / PACKAGE_DIR
  source = Path(__file__).resolve().parent
  dest.mkdir(mode=0o700)
  for name in PACKAGE_FILES:
    src = source / name
    if src.is_symlink() or not src.is_file():
      raise ProvisionError(f"required sender module is missing: {src}")
    shutil.copyfile(src, dest / name)
    os.chmod(dest / name, 0o644)


def _set_owner(path: Path, uid: int, mode: int) -> None:
  if os.geteuid() == 0:
    os.chown(path, uid, -1)
  elif path.stat().st_uid != uid:
    raise ProvisionError(f"managed file is not owned by the UI user: {path}")
  os.chmod(path, mode)


def _secure_state(state_dir: Path, uid: int) -> None:
  """Keep the manifest root-owned while allowing the UI account to run code."""
  if os.geteuid() == 0:
    os.chown(state_dir, 0, -1)
  os.chmod(state_dir, 0o755)
  package = state_dir / PACKAGE_DIR
  if package.is_symlink():
    raise ProvisionError(f"refusing symlink in managed state: {package}")
  if os.geteuid() == 0:
    os.chown(package, uid, -1)
  os.chmod(package, 0o755)
  for name in PACKAGE_FILES:
    _set_owner(package / name, uid, 0o644)
  _set_owner(state_dir / ENV_FILE, uid, 0o600)
  _set_owner(state_dir / CAPTURE_FILE, uid, 0o600)
  if os.geteuid() == 0:
    os.chown(state_dir / MANIFEST, 0, -1)
  os.chmod(state_dir / MANIFEST, 0o600)


def _git_blob_sha(data: bytes) -> str:
  import hashlib
  return hashlib.sha1(b"blob " + str(len(data)).encode("ascii") + b"\0" + data).hexdigest()


def _secure_owned_regular(path: Path, expected_mode: int | None = None,
                          expected_uid: int | None = None) -> os.stat_result:
  if path.is_symlink() or not path.is_file():
    raise ProvisionError(f"refusing to migrate unsafe managed file: {path}")
  info = path.stat()
  if expected_mode is not None and stat.S_IMODE(info.st_mode) != expected_mode:
    raise ProvisionError(f"managed file has unexpected permissions: {path}")
  expected_owner = expected_uid if expected_uid is not None else (0 if os.geteuid() == 0 else os.getuid())
  if info.st_uid != expected_owner:
    raise ProvisionError(f"managed file has an unexpected owner: {path}")
  return info


def _restore_file(path: Path, data: bytes, info: os.stat_result) -> None:
  _atomic_write(path, data, stat.S_IMODE(info.st_mode))
  os.chown(path, info.st_uid, info.st_gid)


def _preview2_tokens(state: Path, manifest: dict[str, Any], uid: int) -> tuple[str, str]:
  if manifest.get("version") != LEGACY_MANIFEST_VERSION:
    raise ProvisionError("state is not a preview.2 installation")
  publisher = manifest.get("publisher_token")
  viewer = manifest.get("viewer_token")
  if not isinstance(publisher, str) or not publisher or not isinstance(viewer, str) or not viewer:
    raise ProvisionError("preview.2 manifest is missing its legacy credentials")
  env_path = state / ENV_FILE
  _secure_owned_regular(env_path, 0o600, uid)
  expected_env = f"COMMA_VIEWER_TOKEN={viewer}\nCOMMA_PUBLISHER_TOKEN={publisher}\n"
  if env_path.read_text(encoding="utf-8") != expected_env:
    raise ProvisionError("preview.2 service credentials do not match the managed manifest")
  capture_path = state / CAPTURE_FILE
  _secure_owned_regular(capture_path, 0o600, uid)
  if capture_path.read_bytes() != _capture_config(publisher):
    raise ProvisionError("preview.2 capture config does not match the managed publisher token")
  return viewer, publisher


def _validate_preview2_source(state: Path, uid: int) -> None:
  package = state / PACKAGE_DIR
  if package.is_symlink() or not package.is_dir():
    raise ProvisionError("preview.2 sender source is missing or unsafe")
  if package.stat().st_uid != uid or stat.S_IMODE(package.stat().st_mode) != 0o755:
    raise ProvisionError("preview.2 sender source directory ownership or mode changed")
  if {path.name for path in package.iterdir()} != set(provision_system.PREVIEW2_MODULE_BLOBS):
    raise ProvisionError("preview.2 sender source has unrecognized files")
  for name, blob in provision_system.PREVIEW2_MODULE_BLOBS.items():
    path = package / name
    if (path.is_symlink() or not path.is_file() or path.stat().st_uid != uid
        or stat.S_IMODE(path.stat().st_mode) != 0o644 or _git_blob_sha(path.read_bytes()) != blob):
      raise ProvisionError(f"preview.2 sender source was modified: {name}")


def _migration_journal(runner: Runner, tokens: tuple[str, ...]) -> str:
  if runner is not subprocess.run:
    return ""
  result = _run(runner, ["journalctl", "-u", UNIT_NAME, "-n", "24", "--no-pager", "-o", "cat"])
  raw = (getattr(result, "stdout", "") or "").strip()
  if not raw:
    return ""
  safe = _sanitize_diagnostics(raw, tokens)
  lines = [line for line in safe.splitlines() if line.strip()][-12:]
  return "\n".join(lines)[:1600]


def _sanitize_diagnostics(text: str, tokens: tuple[str, ...]) -> str:
  safe = text
  for token in tokens:
    if token:
      safe = safe.replace(token, "[redacted]")
  safe = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1[redacted]", safe)
  safe = re.sub(r"(?i)(COMMA_[A-Z_]*TOKEN\s*[=:]\s*)\S+", r"\1[redacted]", safe)
  return "".join(char if char in "\n\t" or char.isprintable() else " " for char in safe)


def _run_preview2_migration(state: Path, unit: Path, manifest: dict[str, Any], *,
                            root: Path, user: str, uid: int, python: str, runner: Runner,
                            readiness_check: Callable[[str], bool] | None, address: str,
                            unit_dir: Path | None) -> dict[str, str]:
  old_mode = stat.S_IMODE(state.stat().st_mode)
  if old_mode not in (0o711, 0o755):
    raise ProvisionError(f"preview.2 managed directory mode is unsupported: {old_mode:04o}")
  state_owner = state.stat().st_uid
  if state_owner != (0 if os.geteuid() == 0 else os.getuid()):
    raise ProvisionError("preview.2 managed directory has an unexpected owner")
  _secure_owned_regular(state / MANIFEST, 0o600)
  old_viewer_token, publisher = _preview2_tokens(state, manifest, uid)
  _validate_preview2_source(state, uid)
  _preflight_capture(root, installed=True, legacy_helper=True)
  renderer_path, helper_path = _capture_paths(root)
  helper_info = _secure_owned_regular(helper_path, expected_uid=renderer_path.stat().st_uid)
  old_helper = helper_path.read_bytes()
  from zoompilot import install_capture as capture_installer
  new_helper = capture_installer.hook_path().read_bytes()
  unit_info = _secure_owned_regular(unit, 0o644)
  legacy_unit = provision_system.sender_unit_text_preview2(
    python=python, user=user, state_dir=state, interface=manifest.get("interface", ""),
    viewer_host=manifest.get("viewer_host"),
  ).encode()
  old_unit_bytes = unit.read_bytes()
  if old_unit_bytes != legacy_unit:
    raise ProvisionError("preview.2 service unit was changed; refusing migration")
  env_path, manifest_path, package_path = state / ENV_FILE, state / MANIFEST, state / PACKAGE_DIR
  env_info, manifest_info = env_path.stat(), (state / MANIFEST).stat()
  old_env, old_manifest = env_path.read_bytes(), manifest_path.read_bytes()
  active = _run(runner, ["systemctl", "is-active", UNIT_NAME])
  was_active = getattr(active, "returncode", 1) == 0
  enabled = _run(runner, ["systemctl", "is-enabled", UNIT_NAME])
  was_enabled = getattr(enabled, "returncode", 1) == 0

  stage = Path(tempfile.mkdtemp(prefix=".preview3-stage-", dir=state))
  os.chmod(stage, 0o700)
  backup = state / (".preview2-source-" + secrets.token_hex(6))
  new_env = f"COMMA_PUBLISHER_TOKEN={publisher}\n".encode("utf-8")
  new_manifest = _manifest(root, unit, user, uid, manifest.get("interface", ""),
                           manifest.get("viewer_host"), publisher)
  new_unit = provision_system.sender_unit_text(
    python=python, user=user, state_dir=state, interface=manifest.get("interface", ""),
    viewer_host=manifest.get("viewer_host"),
  ).encode("utf-8")
  unit_swapped = source_swapped = env_swapped = manifest_swapped = helper_swapped = False
  service_stopped = False
  try:
    _prepare_source(stage)
    _secure_source(stage / PACKAGE_DIR, uid)
    staged_package = stage / PACKAGE_DIR
    _run_ok(runner, ["systemctl", "stop", UNIT_NAME], "preview.2 service stop")
    service_stopped = True
    helper_swapped = True
    _atomic_write(helper_path, new_helper, stat.S_IMODE(helper_info.st_mode))
    os.chown(helper_path, helper_info.st_uid, helper_info.st_gid)
    os.replace(package_path, backup)
    source_swapped = True
    os.replace(staged_package, package_path)
    env_swapped = True
    manifest_swapped = True
    _write_ui_file(env_path, new_env, uid, 0o600)
    _write_root_file(manifest_path, new_manifest, 0o600)
    os.chmod(state, 0o755)
    _preflight_capture(root, installed=True)
    with _unit_mount(unit_dir):
      _atomic_write(unit, new_unit, 0o644)
      unit_swapped = True
      _run_ok(runner, ["systemctl", "daemon-reload"], "preview.3 systemd reload")
      if was_enabled:
        _run_ok(runner, ["systemctl", "enable", "--now", UNIT_NAME], "preview.3 service start")
      else:
        _run_ok(runner, ["systemctl", "start", UNIT_NAME], "preview.3 service start")
    _ready_or_raise(readiness_check, address)
  except (Exception, KeyboardInterrupt) as exc:
    journal = _migration_journal(runner, (old_viewer_token, publisher))
    failures: list[str] = []
    if service_stopped:
      try:
        _run_ok(runner, ["systemctl", "stop", UNIT_NAME], "preview.3 service stop for rollback")
      except Exception as rollback_exc:
        failures.append(f"stop new service: {rollback_exc}")
    if unit_swapped:
      try:
        with _unit_mount(unit_dir):
          _restore_file(unit, old_unit_bytes, unit_info)
          _run_ok(runner, ["systemctl", "daemon-reload"], "preview.2 service restore reload")
      except Exception as rollback_exc:
        failures.append(f"restore preview.2 unit: {rollback_exc}")
    if helper_swapped:
      try:
        _restore_file(helper_path, old_helper, helper_info)
      except Exception as rollback_exc:
        failures.append(f"restore preview.2 capture helper: {rollback_exc}")
    if manifest_swapped:
      try:
        _restore_file(manifest_path, old_manifest, manifest_info)
      except Exception as rollback_exc:
        failures.append(f"restore preview.2 manifest: {rollback_exc}")
    if env_swapped:
      try:
        _restore_file(env_path, old_env, env_info)
      except Exception as rollback_exc:
        failures.append(f"restore preview.2 credentials: {rollback_exc}")
    if source_swapped:
      try:
        if package_path.exists():
          shutil.rmtree(package_path)
        os.replace(backup, package_path)
      except Exception as rollback_exc:
        failures.append(f"restore preview.2 source: {rollback_exc}")
    try:
      os.chmod(state, old_mode)
    except Exception as rollback_exc:
      failures.append(f"restore preview.2 directory mode: {rollback_exc}")
    if was_active and (not failures):
      try:
        with _unit_mount(unit_dir):
          command = ["systemctl", "enable", "--now", UNIT_NAME] if was_enabled else ["systemctl", "start", UNIT_NAME]
          _run_ok(runner, command, "preview.2 service restart")
      except Exception as rollback_exc:
        failures.append(f"restart preview.2 service: {rollback_exc}")
    if failures:
      detail = "; ".join(failures)
      raise ProvisionError(f"preview.3 migration failed and rollback is incomplete: {detail}; state retained at {state}") from exc
    suffix = f"\nSanitized service journal:\n{journal}" if journal else ""
    raise ProvisionError(f"preview.3 migration rolled back: {exc}{suffix}") from exc
  else:
    shutil.rmtree(backup, ignore_errors=True)
  finally:
    shutil.rmtree(stage, ignore_errors=True)
  return {"address": address, "port": "8765", "service": UNIT_NAME}


def _validate_preview3_source(state: Path, uid: int) -> None:
  package = state / PACKAGE_DIR
  expected_files = set(provision_system.PREVIEW3_MODULE_BLOBS)
  if package.is_symlink() or not package.is_dir():
    raise ProvisionError("preview.3 sender source is missing or unsafe")
  if package.stat().st_uid != uid or stat.S_IMODE(package.stat().st_mode) != 0o755:
    raise ProvisionError("preview.3 sender source directory ownership or mode changed")
  if {path.name for path in package.iterdir()} != expected_files:
    raise ProvisionError("preview.3 sender source has unrecognized files")
  for name, blob in provision_system.PREVIEW3_MODULE_BLOBS.items():
    path = package / name
    if (path.is_symlink() or not path.is_file() or path.stat().st_uid != uid
        or stat.S_IMODE(path.stat().st_mode) != 0o644
        or _git_blob_sha(path.read_bytes()) != blob):
      raise ProvisionError(f"preview.3 sender source was changed: {name}")


def _run_preview3_migration(state: Path, unit: Path, manifest: dict[str, Any], *,
                            root: Path, user: str, uid: int, python: str, runner: Runner,
                            readiness_check: Callable[[str], bool] | None, address: str) -> dict[str, str]:
  """Replace the pinned preview.3 sender package with the current source."""
  old_mode = stat.S_IMODE(state.stat().st_mode)
  if old_mode not in (0o711, 0o755):
    raise ProvisionError(f"preview.3 managed directory mode is unsupported: {old_mode:04o}")
  state_owner = 0 if os.geteuid() == 0 else os.getuid()
  if state.stat().st_uid != state_owner:
    raise ProvisionError("preview.3 managed directory has an unexpected owner")
  if manifest.get("version") != PREVIEW3_MANIFEST_VERSION or "viewer_token" in manifest:
    raise ProvisionError("preview.3 manifest fields are invalid")
  if manifest.get("user") != user or manifest.get("uid") != uid:
    raise ProvisionError("preview.3 UI account does not match the current comma service account")
  publisher = manifest.get("publisher_token")
  if not isinstance(publisher, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]{1,256}", publisher):
    raise ProvisionError("preview.3 manifest does not contain a valid publisher token")

  manifest_path = state / MANIFEST
  env_path = state / ENV_FILE
  capture_path = state / CAPTURE_FILE
  manifest_info = _secure_owned_regular(manifest_path, 0o600)
  env_info = _secure_owned_regular(env_path, 0o600, uid)
  capture_info = _secure_owned_regular(capture_path, 0o600, uid)
  old_manifest = manifest_path.read_bytes()
  old_env = env_path.read_bytes()
  old_capture = capture_path.read_bytes()
  expected_env = f"COMMA_PUBLISHER_TOKEN={publisher}\n".encode("utf-8")
  if old_env != expected_env:
    raise ProvisionError("preview.3 service credentials do not match the managed manifest")
  if old_capture != _capture_config(publisher):
    raise ProvisionError("preview.3 capture config does not match its publisher token")

  _validate_preview3_source(state, uid)
  _preflight_capture(root, installed=True, expected_helper_blob=provision_system.PREVIEW3_CAPTURE_HELPER_BLOB)
  _renderer, helper_path = _capture_paths(root)
  helper_info = _secure_owned_regular(helper_path, expected_uid=_renderer.stat().st_uid)
  old_helper = helper_path.read_bytes()
  from zoompilot import install_capture as capture_installer
  new_helper = capture_installer.hook_path().read_bytes()
  unit_info = _secure_owned_regular(unit, 0o644)
  expected_unit = provision_system.sender_unit_text(
    python=python, user=user, state_dir=state, interface=manifest.get("interface", ""),
    viewer_host=manifest.get("viewer_host"),
  ).encode("utf-8")
  old_unit = unit.read_bytes()
  if old_unit != expected_unit:
    raise ProvisionError("preview.3 service unit changed; refusing to alter its paths or settings")

  package_path = state / PACKAGE_DIR
  active = _run(runner, ["systemctl", "is-active", UNIT_NAME])
  was_active = getattr(active, "returncode", 1) == 0
  enabled = _run(runner, ["systemctl", "is-enabled", UNIT_NAME])
  was_enabled = getattr(enabled, "returncode", 1) == 0
  stage = Path(tempfile.mkdtemp(prefix=".preview4-stage-", dir=state))
  os.chmod(stage, 0o700)
  backup = state / (".preview3-source-" + secrets.token_hex(6))
  new_manifest = _manifest(root, unit, user, uid, manifest["interface"], manifest.get("viewer_host"), publisher)
  source_swapped = manifest_swapped = helper_swapped = False
  stopped = started = False
  try:
    _prepare_source(stage)
    _secure_source(stage / PACKAGE_DIR, uid)
    if was_active:
      _run_ok(runner, ["systemctl", "stop", UNIT_NAME], "preview.3 service stop")
      stopped = True
    helper_swapped = True
    _atomic_write(helper_path, new_helper, stat.S_IMODE(helper_info.st_mode))
    os.chown(helper_path, helper_info.st_uid, helper_info.st_gid)
    os.replace(package_path, backup)
    source_swapped = True
    os.replace(stage / PACKAGE_DIR, package_path)
    manifest_swapped = True
    _write_root_file(manifest_path, new_manifest, 0o600)
    os.chmod(state, 0o755)
    _preflight_capture(root, installed=True)
    if was_active or was_enabled:
      _run_ok(runner, ["systemctl", "start", UNIT_NAME], "preview.4 service start")
      started = True
      _ready_or_raise(readiness_check, address)
  except (Exception, KeyboardInterrupt) as exc:
    journal = _migration_journal(runner, (publisher,))
    failures: list[str] = []
    if started or stopped:
      try:
        _run_ok(runner, ["systemctl", "stop", UNIT_NAME], "preview.4 service stop for rollback")
      except Exception as rollback_exc:
        failures.append(f"stop preview.4 service: {rollback_exc}")
    if manifest_swapped:
      try:
        _restore_file(manifest_path, old_manifest, manifest_info)
      except Exception as rollback_exc:
        failures.append(f"restore preview.3 manifest: {rollback_exc}")
    if helper_swapped:
      try:
        _restore_file(helper_path, old_helper, helper_info)
      except Exception as rollback_exc:
        failures.append(f"restore preview.3 capture helper: {rollback_exc}")
    if source_swapped:
      try:
        if package_path.exists():
          shutil.rmtree(package_path)
        os.replace(backup, package_path)
      except Exception as rollback_exc:
        failures.append(f"restore preview.3 source: {rollback_exc}")
    try:
      os.chmod(state, old_mode)
    except Exception as rollback_exc:
      failures.append(f"restore preview.3 directory mode: {rollback_exc}")
    if was_active and not failures:
      try:
        _run_ok(runner, ["systemctl", "start", UNIT_NAME], "preview.3 service restart")
      except Exception as rollback_exc:
        failures.append(f"restart preview.3 service: {rollback_exc}")
    if failures:
      detail = _sanitize_diagnostics("; ".join(failures), (publisher,))
      raise ProvisionError(f"preview.4 update failed and rollback is incomplete: {detail}; state retained at {state}") from exc
    detail = _sanitize_diagnostics(str(exc), (publisher,))
    suffix = f"\nSanitized service journal:\n{journal}" if journal else ""
    raise ProvisionError(f"preview.4 update rolled back: {detail}{suffix}") from exc
  else:
    # Old source is owned by this managed directory and is removed only after
    # the replacement starts successfully.
    shutil.rmtree(backup, ignore_errors=True)
  finally:
    shutil.rmtree(stage, ignore_errors=True)

  # Capture token/config and unit bytes are intentionally unchanged.
  if env_path.read_bytes() != old_env or capture_path.read_bytes() != old_capture:
    raise ProvisionError("preview.4 migration unexpectedly changed capture credentials")
  if unit.read_bytes() != old_unit or stat.S_IMODE(unit.stat().st_mode) != stat.S_IMODE(unit_info.st_mode):
    raise ProvisionError("preview.4 migration unexpectedly changed the service unit")
  return {"address": address, "port": "8765", "service": UNIT_NAME}


def _secure_source(package: Path, uid: int) -> None:
  if package.is_symlink() or not package.is_dir():
    raise ProvisionError(f"sender source is unsafe: {package}")
  if os.geteuid() == 0:
    os.chown(package, uid, -1)
  os.chmod(package, 0o755)
  for path in package.iterdir():
    if path.is_symlink() or not path.is_file():
      raise ProvisionError(f"sender source contains an unsafe entry: {path.name}")
    _set_owner(path, uid, 0o644)


def _write_ui_file(path: Path, data: bytes, uid: int, mode: int) -> None:
  _atomic_write(path, data, mode)
  _set_owner(path, uid, mode)


def _write_root_file(path: Path, data: bytes, mode: int) -> None:
  _atomic_write(path, data, mode)
  if os.geteuid() == 0:
    os.chown(path, 0, -1)
  os.chmod(path, mode)


def _existing_install(state_dir: Path, unit: Path) -> dict[str, Any] | None:
  if not state_dir.exists():
    return None
  if state_dir.is_symlink() or not state_dir.is_dir():
    raise ProvisionError(f"managed state path is not a directory: {state_dir}")
  manifest = _read_manifest(state_dir)
  if manifest is None:
    if any(state_dir.iterdir()):
      raise ProvisionError(f"managed state path already contains unowned files: {state_dir}")
    raise ProvisionError(f"managed state directory exists without an install manifest: {state_dir}")
  if manifest.get("unit_path") != str(unit):
    raise ProvisionError("installed state belongs to a different service unit path")
  if unit.is_symlink() or not unit.is_file():
    raise ProvisionError(f"installed service unit is missing or unsafe: {unit}")
  return manifest


def install(openpilot_root: Path | None = None, *, runner: Runner = subprocess.run,
            home: Path | None = None, interface: str | None = None,
            viewer_host: str | None = None, state_dir: Path | None = None,
            unit_dir: Path | None = None, ui_user: tuple[str, int, Path] | None = None,
            readiness_check: Callable[[str], bool] | None = None) -> dict[str, str]:
  """Install atomically and return connection details after service startup."""
  state = _state_dir(home, state_dir)
  unit = _unit_path(unit_dir)
  root = provision_system.discover_openpilot_root(openpilot_root)
  user, uid, user_home = ui_user or provision_system.get_ui_user(root)
  python = provision_system.resolve_python(root, user)
  deps = provision_system.check_capture_dependencies(python, user)
  missing = [name for name, present in deps.items() if not present]
  if missing:
    raise ProvisionError("UI Python is missing capture dependencies: " + ", ".join(missing))
  if viewer_host:
    interface = None
    address = viewer_host
  else:
    found = provision_system.detect_wifi_interface(interface)
    interface = found["name"]
    address = found["ipv4"]
  if unit_dir is None:
    provision_system.check_systemd_ready()
  if unit.exists() or unit.is_symlink():
    existing = _existing_install(state, unit)
    if existing is None:
      raise ProvisionError(f"refusing to replace an unowned service unit: {unit}")
  else:
    existing = _existing_install(state, unit)

  if existing:
    if Path(existing.get("openpilot_root", "")) != root:
      raise ProvisionError("installed capture hook targets a different OpenPilot checkout")
    if existing.get("version") == LEGACY_MANIFEST_VERSION:
      return _run_preview2_migration(
        state, unit, existing, root=root, user=user, uid=uid, python=python,
        runner=runner, readiness_check=readiness_check, address=address,
        unit_dir=unit_dir,
      )
    if existing.get("version") == PREVIEW3_MANIFEST_VERSION:
      return _run_preview3_migration(
        state, unit, existing, root=root, user=user, uid=uid, python=python,
        runner=runner, readiness_check=readiness_check, address=address,
      )
    if "viewer_token" in existing:
      raise ProvisionError("preview.3 state unexpectedly contains a viewer token")
    _preflight_capture(root, installed=True)
    if (existing["interface"], existing.get("viewer_host")) != (interface or "", viewer_host):
      raise ProvisionError("the installed sender uses a different bind setting; remove it before changing the setting")
    expected_unit = provision_system.sender_unit_text(
      python=python, user=user, state_dir=state, interface=existing["interface"],
      viewer_host=existing.get("viewer_host"),
    ).encode()
    if unit.read_bytes() != expected_unit:
      raise ProvisionError("installed service unit was changed; refusing to overwrite it")
    capture_path = state / CAPTURE_FILE
    if capture_path.is_symlink() or not capture_path.is_file() or capture_path.read_bytes() != _capture_config(existing["publisher_token"]):
      raise ProvisionError("managed capture config was changed; refusing to overwrite it")
    secrets_path = state / ENV_FILE
    expected_env = f"COMMA_PUBLISHER_TOKEN={existing['publisher_token']}\n"
    if secrets_path.is_symlink() or not secrets_path.is_file() or secrets_path.read_text() != expected_env:
      raise ProvisionError("managed service credentials were changed; refusing to overwrite them")
    with _unit_mount(unit_dir):
      _run_ok(runner, ["systemctl", "daemon-reload"], "systemd reload")
      _run_ok(runner, ["systemctl", "enable", "--now", UNIT_NAME], "service start")
    _ready_or_raise(readiness_check, address)
    return {"address": address,
            "port": "8765", "service": UNIT_NAME}

  if state.exists():
    raise ProvisionError(f"managed state path already exists: {state}")
  if unit.parent.exists() and (unit.parent.is_symlink() or not unit.parent.is_dir()):
    raise ProvisionError(f"service unit directory is unsafe: {unit.parent}")
  if unit_dir is not None and unit.parent.is_dir() and not os.access(unit.parent, os.W_OK):
    raise ProvisionError(f"service unit directory is not writable: {unit.parent}")
  if not unit.parent.exists():
    raise ProvisionError(f"service unit directory does not exist: {unit.parent}")

  publisher = _reuse_publisher_token(user_home, uid) or secrets.token_urlsafe(32)
  unit_text = provision_system.sender_unit_text(
    python=python, user=user, state_dir=state, interface=interface or "",
    viewer_host=viewer_host,
  )
  unit_bytes = unit_text.encode("utf-8")
  _preflight_capture(root)
  hook_installed = False
  unit_written = False
  service_attempted = False
  state_created = False
  hook_script = Path(__file__).resolve().parents[1] / "zoompilot" / "install_capture.py"
  try:
    state.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    state.mkdir(mode=0o711, parents=False)
    state_created = True
    if os.geteuid() == 0:
      os.chown(state, 0, -1)
    os.chmod(state, 0o711)
    _prepare_source(state)
    _atomic_write(state / ENV_FILE,
                  f"COMMA_PUBLISHER_TOKEN={publisher}\n".encode(), 0o600)
    _atomic_write(state / CAPTURE_FILE, _capture_config(publisher), 0o600)
    _atomic_write(state / MANIFEST,
                  _manifest(root, unit, user, uid, interface or "", viewer_host, publisher), 0o600)
    _secure_state(state, uid)
    _run_ok(runner, [sys.executable, str(hook_script), "install", str(root)], "capture hook install")
    hook_installed = True
    _preflight_capture(root, installed=True)
    with _unit_mount(unit_dir):
      _atomic_write(unit, unit_bytes, 0o644)
      unit_written = True
      _run_ok(runner, ["systemctl", "daemon-reload"], "systemd reload")
      service_attempted = True
      _run_ok(runner, ["systemctl", "enable", "--now", UNIT_NAME], "service start")
    _ready_or_raise(readiness_check, address)
  except (Exception, KeyboardInterrupt) as exc:
    rollback_errors: list[str] = []
    if service_attempted:
      try:
        with _unit_mount(unit_dir):
          _run_ok(runner, ["systemctl", "disable", "--now", UNIT_NAME], "service rollback")
      except Exception as rollback_exc:
        rollback_errors.append(str(rollback_exc))
    if hook_installed:
      try:
        _run_ok(runner, [sys.executable, str(hook_script), "uninstall", str(root)], "capture rollback")
      except Exception as rollback_exc:
        rollback_errors.append(str(rollback_exc))
    if unit_written:
      try:
        with _unit_mount(unit_dir):
          unit.unlink()
          _run_ok(runner, ["systemctl", "daemon-reload"], "systemd rollback reload")
      except Exception as rollback_exc:
        rollback_errors.append(str(rollback_exc))
    if state_created and not rollback_errors:
      shutil.rmtree(state, ignore_errors=True)
    if isinstance(exc, ProvisionError):
      if rollback_errors:
        raise ProvisionError(f"{exc}; rollback incomplete, retained managed state at {state}: {'; '.join(rollback_errors)}") from exc
      raise
    detail = f"; rollback incomplete, retained managed state at {state}: {'; '.join(rollback_errors)}" if rollback_errors else ""
    raise ProvisionError(f"installation rolled back: {exc}{detail}") from exc
  return {"address": address, "port": "8765", "service": UNIT_NAME}


def status(*, runner: Runner = subprocess.run, home: Path | None = None,
           state_dir: Path | None = None, unit_dir: Path | None = None) -> dict[str, str]:
  state = _state_dir(home, state_dir)
  unit = _unit_path(unit_dir)
  manifest = _read_manifest(state) if state.exists() else None
  if not manifest:
    return {"installed": "no", "active": "unknown", "managed_state": str(state)}
  if manifest.get("unit_path") != str(unit) or unit.is_symlink() or not unit.is_file():
    return {"installed": "incomplete", "active": "unknown", "managed_state": str(state)}
  result = _run(runner, ["systemctl", "is-active", UNIT_NAME])
  active = "yes" if getattr(result, "returncode", 1) == 0 else "no"
  enabled_result = _run(runner, ["systemctl", "is-enabled", UNIT_NAME])
  enabled = "yes" if enabled_result.returncode == 0 else "no"
  root = Path(manifest["openpilot_root"])
  try:
    version = manifest.get("version")
    _preflight_capture(
      root, installed=True, legacy_helper=(version == LEGACY_MANIFEST_VERSION),
      expected_helper_blob=(provision_system.PREVIEW3_CAPTURE_HELPER_BLOB
                            if version == PREVIEW3_MANIFEST_VERSION else None),
    )
    hook = "verified"
  except (OSError, ProvisionError):
    hook = "changed or missing"
  interface = manifest["interface"]
  try:
    address = manifest.get("viewer_host") or provision_system.detect_wifi_interface(interface)["ipv4"]
    endpoint = f"{address}:8765"
  except (OSError, ValueError):
    address = None
    endpoint = "no private Wi-Fi address"
  if active == "yes":
    ready = (_wait_for_preview2_sender(manifest["publisher_token"], 1.0)
             if manifest.get("version") == LEGACY_MANIFEST_VERSION
             else bool(address and _wait_for_sender(address, 1.0)))
  else:
    ready = False
  result = {"installed": "yes", "active": active, "managed_state": str(state),
            "service": UNIT_NAME, "openpilot_root": str(root), "enabled": enabled,
            "hook": hook, "endpoint": endpoint, "publisher": "ready" if ready else "unavailable"}
  if active != "yes":
    journal = _migration_journal(runner, (manifest.get("viewer_token", ""), manifest.get("publisher_token", "")))
    if journal:
      result["journal"] = journal
  return result


def uninstall(*, runner: Runner = subprocess.run, home: Path | None = None,
              openpilot_root: Path | None = None, state_dir: Path | None = None,
              unit_dir: Path | None = None) -> dict[str, str]:
  state = _state_dir(home, state_dir)
  unit = _unit_path(unit_dir)
  manifest = _read_manifest(state) if state.exists() else None
  if manifest is None:
    if unit.exists() or unit.is_symlink():
      raise ProvisionError(f"service unit exists without managed state; refusing removal: {unit}")
    return {"removed": "no", "message": "No managed install found"}
  if manifest.get("unit_path") != str(unit):
    raise ProvisionError("managed state names a different service unit path")
  root = Path(manifest["openpilot_root"]).resolve()
  if openpilot_root is not None and Path(openpilot_root).resolve() != root:
    raise ProvisionError("requested OpenPilot checkout does not match the installed capture hook")
  if unit.is_symlink() or not unit.is_file():
    raise ProvisionError(f"service unit is missing or unsafe: {unit}")
  unit_renderer = (provision_system.sender_unit_text_preview2
                  if manifest.get("version") == LEGACY_MANIFEST_VERSION
                  else provision_system.sender_unit_text)
  expected = unit_renderer(
    python=provision_system.resolve_python(root, manifest["user"]), user=manifest["user"], state_dir=state,
    interface=manifest.get("interface", ""), viewer_host=manifest.get("viewer_host"),
  ).encode("utf-8")
  if unit.read_bytes() != expected:
    raise ProvisionError("service unit was changed; refusing removal")
  capture_path = state / CAPTURE_FILE
  if capture_path.is_symlink() or not capture_path.is_file():
    raise ProvisionError("managed capture config is missing or unsafe")
  if capture_path.read_bytes() != _capture_config(manifest["publisher_token"]):
    raise ProvisionError("managed capture config was changed; refusing removal")
  secrets_path = state / ENV_FILE
  expected_env = (
    f"COMMA_VIEWER_TOKEN={manifest['viewer_token']}\nCOMMA_PUBLISHER_TOKEN={manifest['publisher_token']}\n"
    if manifest.get("version") == LEGACY_MANIFEST_VERSION
    else f"COMMA_PUBLISHER_TOKEN={manifest['publisher_token']}\n"
  )
  if secrets_path.is_symlink() or not secrets_path.is_file() or secrets_path.read_text() != expected_env:
    raise ProvisionError("managed service credentials were changed; refusing removal")
  version = manifest.get("version")
  _preflight_capture(
    root, installed=True, legacy_helper=(version == LEGACY_MANIFEST_VERSION),
    expected_helper_blob=(provision_system.PREVIEW3_CAPTURE_HELPER_BLOB
                          if version == PREVIEW3_MANIFEST_VERSION else None),
  )
  hook_script = Path(__file__).resolve().parents[1] / "zoompilot" / "install_capture.py"
  disabled = False
  hook_removed = False
  unit_removed = False
  old_helper_bytes = None
  old_helper_info = None
  old_helper_blob = (
    provision_system.PREVIEW2_CAPTURE_HELPER_BLOB
    if version == LEGACY_MANIFEST_VERSION
    else provision_system.PREVIEW3_CAPTURE_HELPER_BLOB
    if version == PREVIEW3_MANIFEST_VERSION else None
  )
  try:
    with _unit_mount(unit_dir):
      _run_ok(runner, ["systemctl", "disable", "--now", UNIT_NAME], "service stop")
      disabled = True
    if old_helper_blob is not None:
      old_helper_bytes, old_helper_info = _remove_capture_hook_pinned(root, old_helper_blob)
    else:
      _run_ok(runner, [sys.executable, str(hook_script), "uninstall", str(root)], "capture hook removal")
    hook_removed = True
    with _unit_mount(unit_dir):
      unit.unlink()
      unit_removed = True
      _run_ok(runner, ["systemctl", "daemon-reload"], "systemd reload")
    shutil.rmtree(state)
  except (Exception, KeyboardInterrupt) as exc:
    recovery_errors: list[str] = []
    if hook_removed:
      try:
        if old_helper_blob is not None:
          _restore_capture_hook_pinned(root, old_helper_bytes, old_helper_info)
        else:
          _run_ok(runner, [sys.executable, str(hook_script), "install", str(root)], "capture recovery")
      except Exception as recovery_exc:
        recovery_errors.append(f"capture recovery failed: {recovery_exc}")
    if unit_removed:
      try:
        with _unit_mount(unit_dir):
          _atomic_write(unit, expected, 0o644)
          _run_ok(runner, ["systemctl", "daemon-reload"], "unit recovery reload")
      except Exception as recovery_exc:
        recovery_errors.append(f"unit recovery failed: {recovery_exc}")
    if disabled and unit.exists():
      try:
        with _unit_mount(unit_dir):
          _run_ok(runner, ["systemctl", "enable", "--now", UNIT_NAME], "service recovery")
      except Exception as recovery_exc:
        recovery_errors.append(f"service recovery failed: {recovery_exc}")
    tail = f"; recovery problems: {'; '.join(recovery_errors)}" if recovery_errors else "; install state retained for recovery"
    raise ProvisionError(f"uninstall did not finish: {exc}{tail}") from exc
  return {"removed": "yes", "message": "Managed service and capture hook removed"}


def main(argv: list[str] | None = None) -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  sub = parser.add_subparsers(dest="action", required=True)
  install_parser = sub.add_parser("install", help="install the parked viewer service")
  install_parser.add_argument("--openpilot-root", type=Path)
  bind = install_parser.add_mutually_exclusive_group()
  bind.add_argument("--interface")
  bind.add_argument("--viewer-host")
  sub.add_parser("status", help="show managed installation and service state")
  remove_parser = sub.add_parser("uninstall", help="remove the managed service and capture hook")
  remove_parser.add_argument("--openpilot-root", type=Path)
  args = parser.parse_args(argv)
  if os.geteuid() != 0:
    parser.error("run the provisioning command with sudo")

  def cancel(_signum, _frame):
    raise KeyboardInterrupt

  signal.signal(signal.SIGTERM, cancel)
  try:
    if args.action == "install":
      with _provision_lock():
        result = install(args.openpilot_root, interface=args.interface, viewer_host=args.viewer_host)
      print(f"Installed {result['service']} for parked evaluation.")
      print(f"Viewer address: {result['address']}:{result['port']}")
      print("Reboot the comma four while parked to load the capture hook.")
    elif args.action == "status":
      result = status()
      print(f"Installed: {result['installed']}")
      print(f"Service active: {result['active']}")
      print(f"Managed state: {result['managed_state']}")
      if result.get("openpilot_root"):
        print(f"OpenPilot checkout: {result['openpilot_root']}")
        print(f"Enabled after boot: {result['enabled']}")
        print(f"Capture hook: {result['hook']}")
        print(f"Viewer endpoint: {result['endpoint']}")
        print(f"Loopback publisher: {result['publisher']}")
        if result.get("journal"):
          print(f"Sanitized service journal:\n{result['journal']}")
    else:
      with _provision_lock():
        result = uninstall(openpilot_root=args.openpilot_root)
      print(result["message"])
  except KeyboardInterrupt:
    print("provisioning interrupted", file=sys.stderr)
    return 130
  except (OSError, ValueError, ProvisionError) as exc:
    print(f"error: {exc}", file=sys.stderr)
    return 2
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
