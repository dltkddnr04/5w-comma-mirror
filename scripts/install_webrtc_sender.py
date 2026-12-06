#!/usr/bin/env python3
"""Install an inactive sender tree and explicitly gate manual-only activation.

Placement never registers, enables, or starts systemd. A separate operator-
approved action can start only the exact project unit; boot enablement is not
implemented. Real mutations require reviewed bundle/evidence and plan hashes.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import grp
import hashlib
import http.client
import json
import os
import platform
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import time
import uuid

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import stage_webrtc_sender as stager


PRODUCT = stager.NAME
DEST = PRODUCT
TXN = f".{PRODUCT}.install-transaction"
PRIVATE = "private"
STATE = "install-state.json"
UNIT_NAME = f"{PRODUCT}.service"
SUPPORTED_AGNOS_RELEASE = "20.6"
MAX_EVIDENCE_BYTES = 64 * 1024
MAX_STATE_BYTES = 128 * 1024
MAX_FILE_BYTES = max(stager.MAX_BINARY_BYTES, stager.MAX_ENCODER_BYTES)
MAX_TOTAL_BYTES = 96 * 1024 * 1024
MAX_SYSTEMCTL_BYTES = 64 * 1024 * 1024
SYSTEMCTL_CANDIDATES = ("/usr/bin/systemctl", "/bin/systemctl")
SYSTEMD_UNIT_DIRECTORY = "/run/systemd/system"
SYSTEMD_RUN_DIRECTORY = "/run"
SENDER_READY_TIMEOUT_SECONDS = 30.0
SENDER_READY_POLL_SECONDS = 0.25
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
SAFE_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")
ROOT_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
APPROVAL_MARKER = "approved"
LAN_CONFIG = "lan.json"
SERVICE_UNIT_MODE = 0o644
MAX_LAN_CONFIG_BYTES = 16 * 1024
MAX_MARKER_BYTES = 4096
MIN_TARGET_ENCODER_SESSIONS = 1


class InstallError(RuntimeError):
    """Refused or failed an inactive sender installation transaction."""


def _mountinfo_unescape(value: str) -> str:
    return (value.replace("\\040", " ").replace("\\011", "\t")
            .replace("\\012", "\n").replace("\\134", "\\"))


def validate_volatile_systemd_path(mountinfo: str, run_device: int,
                                   unit_device: int) -> None:
    """Require writable tmpfs backing for /run and the transient unit directory."""
    mounts = []
    for line in mountinfo.splitlines():
        before, separator, after = line.partition(" - ")
        if not separator:
            continue
        left, right = before.split(), after.split()
        if len(left) < 6 or len(right) < 3:
            continue
        mountpoint = _mountinfo_unescape(left[4])
        mounts.append((mountpoint, right[0], set(left[5].split(",")),
                       set(right[2].split(","))))
    run_mounts = [mount for mount in mounts if mount[0] == SYSTEMD_RUN_DIRECTORY]
    if len(run_mounts) != 1 or run_mounts[0][1] != "tmpfs":
        raise InstallError("/run is not a single verified tmpfs mount; refusing systemd registration")
    if "rw" not in run_mounts[0][2] or "ro" in run_mounts[0][2]:
        raise InstallError("/run is read-only; refusing systemd registration")
    unit_mounts = [mount for mount in mounts
                   if SYSTEMD_UNIT_DIRECTORY == mount[0]
                   or SYSTEMD_UNIT_DIRECTORY.startswith(mount[0].rstrip("/") + "/")]
    if not unit_mounts:
        raise InstallError("systemd runtime unit directory is outside verified /run")
    unit_mount = max(unit_mounts, key=lambda mount: len(mount[0]))
    if "rw" not in unit_mount[2] or "ro" in unit_mount[2]:
        raise InstallError("systemd runtime unit directory is read-only")
    if run_device != unit_device:
        raise InstallError("systemd runtime unit directory is not on volatile /run")


def _verify_runtime_systemd_mount(unit_directory: Path) -> None:
    if unit_directory != Path(SYSTEMD_UNIT_DIRECTORY):
        return
    try:
        mountinfo = Path("/proc/self/mountinfo").read_text(encoding="ascii")
        run_device = Path(SYSTEMD_RUN_DIRECTORY).stat().st_dev
        unit_device = unit_directory.stat().st_dev
    except OSError as exc:
        raise InstallError("cannot verify the volatile systemd runtime mount") from exc
    validate_volatile_systemd_path(mountinfo, run_device, unit_device)


class SimulatedCrash(BaseException):
    """Test-only hard interruption that bypasses apply's exception rollback."""


class SimulatedServiceCrash(BaseException):
    """Test-only interruption that leaves a service transition for recovery."""


def _canonical(data: object) -> bytes:
    return (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _strict_json(data: bytes, label: str) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON field")
            result[key] = value
        return result
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
    except (UnicodeError, json.JSONDecodeError, ValueError) as exc:
        raise InstallError(f"{label} is not unambiguous UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise InstallError(f"{label} must be a JSON object")
    return value


def _relative(path: str) -> tuple[str, ...]:
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        raise InstallError("unsafe relative path")
    parts = tuple(path.split("/"))
    if any(part in ("", ".", "..") or "\x00" in part for part in parts):
        raise InstallError("unsafe relative path")
    return parts


class SafeRoot:
    """Directory-fd anchored filesystem; every child lookup rejects symlinks."""

    def __init__(self, path: Path, *, expected_uid: int | None = None,
                 expected_gid: int | None = None, max_mode_write: int = 0o022):
        resolved = Path(path).resolve(strict=True)
        if str(path) == "/data" and resolved != Path("/data"):
            raise InstallError("/data must be a real directory, not a symlink")
        self.path = resolved
        self.fd = os.open(str(resolved), ROOT_FLAGS | NOFOLLOW)
        info = os.fstat(self.fd)
        if not stat.S_ISDIR(info.st_mode):
            os.close(self.fd)
            raise InstallError("root is not a directory")
        if expected_uid is not None and info.st_uid != expected_uid:
            os.close(self.fd)
            raise InstallError("root directory owner is unexpected")
        if expected_gid is not None and info.st_gid != expected_gid:
            os.close(self.fd)
            raise InstallError("root directory group is unexpected")
        if stat.S_IMODE(info.st_mode) & max_mode_write:
            os.close(self.fd)
            raise InstallError("root directory is group/world writable")
        self.project_uid = os.geteuid()
        self.project_gid = os.getegid()

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @contextmanager
    def transaction_lock(self):
        """Fail-fast process and thread exclusion using a fresh /data directory FD."""
        lock_fd = os.open(str(self.path), ROOT_FLAGS | NOFOLLOW)
        try:
            current, locked = os.fstat(self.fd), os.fstat(lock_fd)
            if (current.st_dev, current.st_ino) != (locked.st_dev, locked.st_ino):
                raise InstallError("transaction root changed while acquiring lock")
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise InstallError("another sender install or recovery transaction is in progress") from exc
            except OSError as exc:
                raise InstallError("cannot safely lock sender transaction root") from exc
            try:
                yield
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

    def _dirfd(self, parts: tuple[str, ...], *, create: bool = False,
               mode: int = 0o755, uid: int | None = None, gid: int | None = None) -> int:
        current = os.dup(self.fd)
        try:
            for part in parts:
                try:
                    child = os.open(part, ROOT_FLAGS | NOFOLLOW, dir_fd=current)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(part, mode, dir_fd=current)
                    child = os.open(part, ROOT_FLAGS | NOFOLLOW, dir_fd=current)
                    self._set_owner_fd(child, self.project_uid if uid is None else uid,
                                       self.project_gid if gid is None else gid)
                    os.fchmod(child, mode)
                    os.fsync(current)
                info = os.fstat(child)
                if not stat.S_ISDIR(info.st_mode):
                    os.close(child)
                    raise InstallError("non-directory in managed path")
                os.close(current)
                current = child
            return current
        except BaseException:
            os.close(current)
            raise

    @staticmethod
    def _set_owner_fd(fd: int, uid: int, gid: int):
        info = os.fstat(fd)
        if (info.st_uid, info.st_gid) != (uid, gid):
            if os.geteuid() != 0:
                raise InstallError("cannot establish required file ownership")
            os.fchown(fd, uid, gid)

    def stat(self, relative: str) -> os.stat_result | None:
        parts = _relative(relative)
        parent = self._dirfd(parts[:-1])
        try:
            try:
                return os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                return None
        finally:
            os.close(parent)

    def listdir(self, relative: str = "") -> list[str]:
        parts = () if not relative else _relative(relative)
        directory = self._dirfd(parts)
        try:
            return sorted(os.listdir(directory))
        finally:
            os.close(directory)

    def read_file(self, relative: str, max_bytes: int = MAX_FILE_BYTES) -> tuple[bytes, os.stat_result]:
        parts = _relative(relative)
        parent = self._dirfd(parts[:-1])
        try:
            try:
                fd = os.open(parts[-1], os.O_RDONLY | NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
                             | getattr(os, "O_NONBLOCK", 0), dir_fd=parent)
            except OSError as exc:
                raise InstallError("could not safely open a managed file") from exc
        finally:
            os.close(parent)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
                raise InstallError("managed file is not regular or exceeds its size limit")
            chunks = []
            remaining = max_bytes + 1
            while remaining:
                chunk = os.read(fd, min(1024 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
            if len(data) > max_bytes:
                raise InstallError("managed file grew beyond its size limit")
            return data, info
        finally:
            os.close(fd)

    def mkdir(self, relative: str, mode: int, uid: int, gid: int):
        parts = _relative(relative)
        parent = self._dirfd(parts[:-1])
        try:
            os.mkdir(parts[-1], mode, dir_fd=parent)
            child = os.open(parts[-1], ROOT_FLAGS | NOFOLLOW, dir_fd=parent)
            try:
                self._set_owner_fd(child, uid, gid)
                os.fchmod(child, mode)
                os.fsync(child)
            finally:
                os.close(child)
            os.fsync(parent)
        finally:
            os.close(parent)

    def _write_temp(self, parent: int, name: str, data: bytes, mode: int, uid: int, gid: int):
        temp_name = f".{name}.{uuid.uuid4().hex}.tmp"
        fd = os.open(temp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | NOFOLLOW
                     | getattr(os, "O_CLOEXEC", 0), mode, dir_fd=parent)
        try:
            self._set_owner_fd(fd, uid, gid)
            os.fchmod(fd, mode)
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise InstallError("short write while preparing sender file")
                view = view[written:]
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            os.unlink(temp_name, dir_fd=parent)
            raise
        os.close(fd)
        return temp_name

    def write_new(self, relative: str, data: bytes, mode: int, uid: int, gid: int):
        parts = _relative(relative)
        parent = self._dirfd(parts[:-1])
        try:
            try:
                os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise InstallError("refusing to replace an existing managed file")
            temp = self._write_temp(parent, parts[-1], data, mode, uid, gid)
            try:
                os.rename(temp, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            except BaseException:
                os.unlink(temp, dir_fd=parent)
                raise
        finally:
            os.close(parent)

    def write_atomic(self, relative: str, data: bytes, mode: int, uid: int, gid: int):
        parts = _relative(relative)
        parent = self._dirfd(parts[:-1])
        try:
            existing = None
            try:
                existing = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            if existing is not None and not stat.S_ISREG(existing.st_mode):
                raise InstallError("refusing to replace a non-regular managed file")
            temp = self._write_temp(parent, parts[-1], data, mode, uid, gid)
            try:
                os.replace(temp, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
            except BaseException:
                os.unlink(temp, dir_fd=parent)
                raise
        finally:
            os.close(parent)

    def rename(self, source: str, destination: str):
        src_parts, dst_parts = _relative(source), _relative(destination)
        src_parent, dst_parent = self._dirfd(src_parts[:-1]), self._dirfd(dst_parts[:-1])
        try:
            try:
                os.stat(dst_parts[-1], dir_fd=dst_parent, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise InstallError("refusing to overwrite a managed destination")
            os.rename(src_parts[-1], dst_parts[-1], src_dir_fd=src_parent, dst_dir_fd=dst_parent)
            os.fsync(src_parent)
            if src_parent != dst_parent:
                os.fsync(dst_parent)
        finally:
            os.close(src_parent)
            os.close(dst_parent)

    def rmdir(self, relative: str):
        parts = _relative(relative)
        parent = self._dirfd(parts[:-1])
        try:
            os.rmdir(parts[-1], dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(parent)

    def unlink(self, relative: str):
        parts = _relative(relative)
        parent = self._dirfd(parts[:-1])
        try:
            os.unlink(parts[-1], dir_fd=parent)
            os.fsync(parent)
        finally:
            os.close(parent)


class FakeServiceBoundary:
    """In-memory test service manager; it never invokes host service tooling."""

    def __init__(self, active: bool = False, registered: bool = False,
                 *, fail_at: str | None = None):
        self.active = active
        self.registered = registered
        self.checks = 0
        self.mutations = 0
        self.unit_bytes: bytes | None = None
        self.boot_enabled = False
        self.events: list[str] = []
        self.fail_at = fail_at

    def assert_inactive_and_unregistered(self):
        self.checks += 1
        if self.active or self.registered:
            raise InstallError("sender service is active or registered")

    def inspect(self, expected_unit: bytes) -> dict:
        if self.registered and self.unit_bytes != expected_unit:
            raise InstallError("registered sender unit differs from the exact project-owned unit")
        if self.boot_enabled:
            raise InstallError("sender unit is enabled for boot; only manual activation is permitted")
        return {"registered": self.registered, "active": self.active,
                "boot_enabled": False,
                "state": "active" if self.active else ("inactive" if self.registered else "absent")}

    def activate(self, expected_unit: bytes) -> dict:
        state = self.inspect(expected_unit)
        if state["registered"]:
            if state["active"]:
                return state
            raise InstallError("sender unit is registered but inactive; recover or deactivate first")
        try:
            self.events.append("register")
            self.registered, self.unit_bytes = True, expected_unit
            self.mutations += 1
            self._inject("after-register")
            self.events.append("daemon-reload")
            self._inject("after-reload")
            self.events.append("start")
            self.active = True
            self._inject("after-start")
            result = self.inspect(expected_unit)
            if not result["active"] or result["boot_enabled"]:
                raise InstallError("sender service did not become active without boot enablement")
            self.wait_ready(SENDER_READY_TIMEOUT_SECONDS)
            return result
        except Exception:
            self.recover(expected_unit)
            raise

    def wait_ready(self, timeout: float) -> dict:
        self.events.append("readiness")
        if self.fail_at == "readiness":
            raise InstallError("synthetic sender readiness timeout")
        if timeout != SENDER_READY_TIMEOUT_SECONDS:
            raise InstallError("sender readiness timeout differs from the bounded contract")
        return {"ready": True, "publisher_connected": True}

    def deactivate(self, expected_unit: bytes) -> dict:
        return self.recover(expected_unit)

    def recover(self, expected_unit: bytes) -> dict:
        state = self.inspect(expected_unit)
        if self.active:
            self.events.append("stop")
            self.active = False
            self._inject("after-stop")
        if self.registered:
            if self.unit_bytes != expected_unit:
                raise InstallError("refusing to remove a non-project unit")
            self.events.append("unregister")
            self.registered, self.unit_bytes = False, None
            self.mutations += 1
            self._inject("after-unregister")
            self.events.append("daemon-reload")
        return self.inspect(expected_unit)

    def _inject(self, phase: str):
        if self.fail_at != phase:
            return
        self.fail_at = None
        if phase in {"after-register", "after-start", "after-stop", "after-unregister"}:
            raise SimulatedServiceCrash(phase)
        raise InstallError(f"simulated systemd failure at {phase}")


def _verified_systemctl_path(path_value: str, expected_sha256: str) -> Path:
    if (path_value not in SYSTEMCTL_CANDIDATES or not isinstance(expected_sha256, str)
            or not DIGEST.fullmatch(expected_sha256)):
        raise InstallError("systemctl path or digest is not explicitly approved")
    path = Path(path_value)
    try:
        resolved = path.resolve(strict=True)
        info = resolved.stat()
    except OSError as exc:
        raise InstallError("approved systemctl executable is unavailable") from exc
    if str(resolved) not in SYSTEMCTL_CANDIDATES:
        raise InstallError("systemctl resolved outside the fixed trusted locations")
    for parent in (resolved, *resolved.parents):
        parent_info = parent.stat()
        if parent_info.st_uid != 0 or stat.S_IMODE(parent_info.st_mode) & 0o022:
            raise InstallError("systemctl path has an untrusted owner or writable parent")
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) & 0o6022 or not info.st_mode & 0o111
            or info.st_size > MAX_SYSTEMCTL_BYTES):
        raise InstallError("systemctl executable is not a trusted root-owned binary")
    try:
        fd = os.open(resolved, os.O_RDONLY | NOFOLLOW | getattr(os, "O_CLOEXEC", 0))
    except OSError as exc:
        raise InstallError("cannot safely open trusted systemctl executable") from exc
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise InstallError("systemctl executable changed during verification")
        digest = hashlib.sha256()
        total = 0
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_SYSTEMCTL_BYTES:
                raise InstallError("systemctl executable exceeds its size limit")
            digest.update(chunk)
    finally:
        os.close(fd)
    if digest.hexdigest() != expected_sha256:
        raise InstallError("systemctl executable digest differs from target evidence")
    return resolved


class SystemdProjectBoundary:
    """Bounded project-unit operations; never enables or edits other services."""

    def __init__(self, systemctl_path: str, systemctl_sha256: str,
                 unit_directory: Path = Path(SYSTEMD_UNIT_DIRECTORY), *, path_verifier=None):
        self.unit_directory = Path(unit_directory)
        verifier = path_verifier or _verified_systemctl_path
        self.systemctl = verifier(systemctl_path, systemctl_sha256)

    def assert_inactive_and_unregistered(self):
        _verify_runtime_systemd_mount(self.unit_directory)
        if self.unit_directory.is_symlink() or not self.unit_directory.is_dir():
            raise InstallError("systemd unit directory is missing or unsafe")
        unit = self.unit_directory / UNIT_NAME
        if unit.is_symlink() or unit.exists():
            raise InstallError("sender unit is already registered; inactive placement refused")
        for prop, expected in (("LoadState", "not-found"), ("ActiveState", "inactive")):
            try:
                result = subprocess.run(
                    [str(self.systemctl), "show", UNIT_NAME, f"--property={prop}", "--value"],
                    check=False, capture_output=True, text=True, timeout=3,
                    env={"LANG": "C", "LC_ALL": "C"}, cwd="/", close_fds=True,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise InstallError("cannot verify systemd is inactive") from exc
            if result.returncode != 0 or result.stdout.strip() != expected:
                raise InstallError("sender unit is active, registered, or systemd state is unknown")

    def _unit_fs(self):
        path = self.unit_directory
        try:
            resolved = path.resolve(strict=True)
        except OSError as exc:
            raise InstallError("systemd unit directory is unavailable") from exc
        if (path != Path(SYSTEMD_UNIT_DIRECTORY) or resolved != path
                or path.is_symlink()):
            raise InstallError("systemd runtime unit directory differs from the fixed trusted target")
        _verify_runtime_systemd_mount(path)
        return SafeRoot(path, expected_uid=0, expected_gid=0)

    def _call(self, *args):
        try:
            result = subprocess.run(
                [str(self.systemctl), *args], check=False, capture_output=True, text=True,
                timeout=15, env={"LANG": "C", "LC_ALL": "C"}, cwd="/", close_fds=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise InstallError("fixed systemctl operation could not complete") from exc
        if result.returncode != 0:
            raise InstallError(f"fixed systemctl operation failed: {args[0]}")
        return result.stdout.strip()

    def _property(self, name: str) -> str:
        return self._call("show", UNIT_NAME, f"--property={name}", "--value")

    def inspect(self, expected_unit: bytes) -> dict:
        with self._unit_fs() as unit_fs:
            info = unit_fs.stat(UNIT_NAME)
            if info is None:
                load_state = self._property("LoadState")
                active_state = self._property("ActiveState")
                if load_state == "loaded" and active_state in {"inactive", "failed"}:
                    # A crash or transient daemon-reload failure can happen
                    # after unlinking our volatile unit but before systemd
                    # drops its cached fragment. Only reconcile that cache
                    # when systemd still names our exact runtime-owned path.
                    # A same-named unit loaded from any other location must
                    # remain untouched.
                    fragment = self._property("FragmentPath")
                    expected_path = str(self.unit_directory / UNIT_NAME)
                    if fragment == expected_path:
                        return {"registered": False, "active": False,
                                "boot_enabled": False, "state": "stale-cache"}
                if load_state != "not-found" or active_state not in {"inactive", "failed"}:
                    raise InstallError("sender is present in systemd without its owned unit file")
                return {"registered": False, "active": False, "boot_enabled": False,
                        "state": "absent"}
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != SERVICE_UNIT_MODE
                    or (info.st_uid, info.st_gid) != (0, 0)):
                raise InstallError("registered sender unit has unsafe type, owner, or mode")
            unit_data, _ = unit_fs.read_file(UNIT_NAME, 16 * 1024)
            if unit_data != expected_unit:
                raise InstallError("registered sender unit differs from the exact project-owned unit")
        load_state = self._property("LoadState")
        active_state = self._property("ActiveState")
        unit_state = self._property("UnitFileState")
        if unit_state not in {"static", "disabled"}:
            raise InstallError("sender unit is enabled or has an unknown boot state")
        if load_state not in {"loaded", "not-found"} or active_state not in {"active", "inactive", "failed"}:
            raise InstallError("sender systemd state is unknown")
        return {"registered": True, "active": active_state == "active",
                "boot_enabled": False,
                "state": ("needs-reload" if load_state == "not-found" else active_state)}

    def activate(self, expected_unit: bytes) -> dict:
        state = self.inspect(expected_unit)
        if state["registered"]:
            if state["active"]:
                return state
            raise InstallError("sender unit is registered but inactive; recover or deactivate first")
        if state["state"] == "stale-cache":
            self.recover(expected_unit)
        with self._unit_fs() as unit_fs:
            unit_fs.write_new(UNIT_NAME, expected_unit, SERVICE_UNIT_MODE, 0, 0)
        try:
            self._call("daemon-reload")
            self._call("start", UNIT_NAME)
            state = self.inspect(expected_unit)
            if not state["registered"] or not state["active"] or state["boot_enabled"]:
                raise InstallError("sender did not start as a manual-only project service")
            self.wait_ready(SENDER_READY_TIMEOUT_SECONDS)
            return state
        except Exception as exc:
            try:
                self.recover(expected_unit)
            except Exception as recovery_error:
                raise InstallError("sender activation failed; exact project unit remains for recover-service") from recovery_error
            raise InstallError("sender activation failed and the project unit was rolled back") from exc

    def wait_ready(self, timeout: float) -> dict:
        """Wait only on the fixed loopback readiness API and CMIP publisher link."""
        if timeout != SENDER_READY_TIMEOUT_SECONDS:
            raise InstallError("sender readiness timeout differs from the bounded contract")
        deadline = time.monotonic() + timeout
        last_failure = "loopback readiness endpoint unavailable"
        while time.monotonic() < deadline:
            connection = http.client.HTTPConnection("127.0.0.1", 8767, timeout=1.0)
            try:
                connection.request("GET", "/local/v1/readiness", headers={"Connection": "close"})
                response = connection.getresponse()
                if response.status != 200:
                    response.read(1024)
                    last_failure = "loopback readiness endpoint returned an unexpected status"
                else:
                    body = response.read(8193)
                    if len(body) > 8192:
                        raise InstallError("loopback readiness response exceeded its size bound")
                    value = _strict_json(body, "loopback sender readiness")
                    if (value.get("ready") is True and value.get("publisher_connected") is True
                            and value.get("http_address") == "127.0.0.1:8767"
                            and value.get("publisher_address") == "127.0.0.1:8768"):
                        return {"ready": True, "publisher_connected": True,
                                "scope": "loopback-process-and-CMIP-only"}
                    last_failure = "dispatcher or loopback CMIP publisher is not ready"
            except (OSError, http.client.HTTPException, InstallError):
                last_failure = "loopback readiness endpoint did not return valid bounded status"
            finally:
                connection.close()
            time.sleep(SENDER_READY_POLL_SECONDS)
        raise InstallError(f"sender readiness timed out after {int(timeout)} seconds: {last_failure}")

    def deactivate(self, expected_unit: bytes) -> dict:
        return self.recover(expected_unit)

    def recover(self, expected_unit: bytes) -> dict:
        state = self.inspect(expected_unit)
        if not state["registered"]:
            if state["state"] == "stale-cache":
                self._call("daemon-reload")
                final = self.inspect(expected_unit)
                if final["registered"] or final["active"] or final["state"] != "absent":
                    raise InstallError("stale project unit cache did not clear after daemon-reload")
                return final
            return state
        if state["state"] == "needs-reload":
            self._call("daemon-reload")
            state = self.inspect(expected_unit)
        if state["active"] or state["state"] == "failed":
            self._call("stop", UNIT_NAME)
            self._call("reset-failed", UNIT_NAME)
            if self._property("ActiveState") != "inactive":
                raise InstallError("project service did not stop; unit registration was preserved")
        with self._unit_fs() as unit_fs:
            unit_data, info = unit_fs.read_file(UNIT_NAME, 16 * 1024)
            if (unit_data != expected_unit or (info.st_uid, info.st_gid) != (0, 0)
                    or stat.S_IMODE(info.st_mode) != SERVICE_UNIT_MODE):
                raise InstallError("project unit changed; refusing unregister")
            unit_fs.unlink(UNIT_NAME)
        self._call("daemon-reload")
        final = self.inspect(expected_unit)
        if (final["registered"] or final["active"] or final["boot_enabled"]
                or final["state"] != "absent"):
            raise InstallError("project service removal did not finish cleanly")
        return final


def validate_target_evidence(evidence: dict, *, allow_synthetic: bool = False) -> dict:
    required = {
        "schema_version", "synthetic", "agnos_release", "architecture", "init_system",
        "openpilot_root", "zoompilot_commit", "service_account", "service_uid", "service_gid",
        "primary_group", "service_groups", "python_executable", "python_version", "python_imports",
        "data_mount", "unit_directory", "systemctl_path", "systemctl_sha256", "h264_encoder",
    }
    if set(evidence) != required or type(evidence.get("schema_version")) is not int or evidence["schema_version"] != 1:
        raise InstallError("target evidence has an unsupported or incomplete schema")
    if type(evidence["synthetic"]) is not bool or (evidence["synthetic"] and not allow_synthetic):
        raise InstallError("synthetic target evidence cannot authorize target placement")
    if evidence["agnos_release"] != SUPPORTED_AGNOS_RELEASE:
        raise InstallError("AGNOS release is not in the reviewed sender target set")
    if evidence["architecture"] != "aarch64" or evidence["init_system"] != "systemd":
        raise InstallError("target architecture or init system is incompatible")
    if evidence["openpilot_root"] != "/data/openpilot" or evidence["zoompilot_commit"] != "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0":
        raise InstallError("ZoomPilot path or source revision is not the pinned target")
    if evidence["service_account"] != "comma":
        raise InstallError("unit service account does not match the staged service")
    if not isinstance(evidence["primary_group"], str) or not evidence["primary_group"]:
        raise InstallError("target primary group name is missing")
    for field in ("service_uid", "service_gid"):
        if type(evidence[field]) is not int or evidence[field] <= 0:
            raise InstallError("target service UID/GID must be measured non-root integers")
    groups = evidence["service_groups"]
    if (not isinstance(groups, list) or not groups or any(not isinstance(group, str) for group in groups)
            or len(groups) != len(set(groups)) or evidence["primary_group"] not in groups):
        raise InstallError("target service groups are incomplete or ambiguous")
    if evidence["python_executable"] != "/usr/local/venv/bin/python":
        raise InstallError("target Python path differs from the staged unit")
    if (not isinstance(evidence["python_version"], str)
            or not re.fullmatch(r"3\.[0-9]+(?:\.[0-9]+)?", evidence["python_version"])):
        raise InstallError("target Python version is missing or malformed")
    required_imports = {"openpilot.cereal.messaging", "openpilot.cereal.visionipc", "msgq.visionipc"}
    imports = evidence["python_imports"]
    if (not isinstance(imports, list) or any(not isinstance(item, str) for item in imports)
            or not required_imports <= set(imports) or len(imports) != len(set(imports))):
        raise InstallError("target Python import probe is incomplete")
    mount = evidence["data_mount"]
    if (not isinstance(mount, dict) or set(mount) != {"path", "filesystem", "writable", "atomic_rename"}
            or mount["path"] != "/data" or not isinstance(mount["filesystem"], str)
            or not mount["filesystem"] or mount["writable"] is not True or mount["atomic_rename"] is not True):
        raise InstallError("target /data mount has not passed write and same-filesystem rename checks")
    if evidence["unit_directory"] != SYSTEMD_UNIT_DIRECTORY:
        raise InstallError("target systemd runtime unit path is not the reviewed path")
    if (evidence["systemctl_path"] not in SYSTEMCTL_CANDIDATES
            or not isinstance(evidence["systemctl_sha256"], str)
            or not DIGEST.fullmatch(evidence["systemctl_sha256"])):
        raise InstallError("fixed systemctl path and executable digest are required")
    encoder = evidence["h264_encoder"]
    expected_encoder = {
        "name": "msm-v4l2-helper",
        "device_path": "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1",
        "driver": "msm_vidc_driver", "card": "msm_vidc_venc",
        "input_format": "NV12", "output_format": "H264",
        "requested_profile": "ConstrainedBaseline", "requested_entropy": "CAVLC",
        "available": True, "service_access": True,
    }
    if (not isinstance(encoder, dict)
            or set(encoder) != set(expected_encoder) | {"max_sessions"}
            or any(encoder.get(key) != value for key, value in expected_encoder.items())
            or type(encoder.get("max_sessions")) is not int
            or encoder["max_sessions"] < MIN_TARGET_ENCODER_SESSIONS):
        raise InstallError("target MSM VIDC node, formats, requested baseline profile, or service access is missing")
    return evidence


PLACEMENT_EVIDENCE_KEYS = {
    "schema_version", "evidence_scope", "synthetic", "agnos_release", "agnos_release_source",
    "architecture", "init_system", "openpilot_root", "zoompilot_commit", "service_account",
    "service_uid", "service_gid", "primary_group", "unit_directory", "systemctl_path",
    "systemctl_sha256", "video_capability",
}


def validate_inactive_placement_evidence(evidence: dict, *, allow_synthetic: bool = False) -> dict:
    """Validate facts sufficient only for inactive payload placement/removal.

    The schema deliberately carries no encoder capability. It cannot authorize
    registration, service start, or media publication; those continue to require
    the complete v1 target evidence and its encoder gate.
    """
    if (not isinstance(evidence, dict) or set(evidence) != PLACEMENT_EVIDENCE_KEYS
            or type(evidence.get("schema_version")) is not int or evidence["schema_version"] != 2
            or evidence.get("evidence_scope") != "inactive-placement-only"):
        raise InstallError("target evidence is not the exact inactive-placement schema")
    if type(evidence["synthetic"]) is not bool or (evidence["synthetic"] and not allow_synthetic):
        raise InstallError("synthetic placement facts cannot authorize target changes")
    if (evidence["agnos_release"] != SUPPORTED_AGNOS_RELEASE
            or evidence["agnos_release_source"] != "operator-reviewed target identification"):
        raise InstallError("operator-reviewed AGNOS 20.6 identification is required")
    if (evidence["architecture"] != "aarch64" or evidence["init_system"] != "systemd"
            or evidence["openpilot_root"] != "/data/openpilot"
            or evidence["zoompilot_commit"] != "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0"):
        raise InstallError("observed target does not match the pinned inactive-placement scope")
    if (evidence["service_account"] != "comma" or type(evidence["service_uid"]) is not int
            or evidence["service_uid"] <= 0 or type(evidence["service_gid"]) is not int
            or evidence["service_gid"] <= 0 or not isinstance(evidence["primary_group"], str)
            or not evidence["primary_group"]):
        raise InstallError("observed comma account identity is incomplete")
    if (evidence["unit_directory"] != SYSTEMD_UNIT_DIRECTORY
            or evidence["systemctl_path"] not in SYSTEMCTL_CANDIDATES
            or not isinstance(evidence["systemctl_sha256"], str)
            or not DIGEST.fullmatch(evidence["systemctl_sha256"])):
        raise InstallError("fixed systemd runtime path and systemctl digest are required")
    if evidence["video_capability"] != "unknown":
        raise InstallError("inactive placement evidence cannot claim encoder or video capability")
    return evidence


def validate_install_evidence(evidence: dict, *, allow_synthetic: bool = False) -> dict:
    if isinstance(evidence, dict) and evidence.get("schema_version") == 2:
        return validate_inactive_placement_evidence(evidence, allow_synthetic=allow_synthetic)
    return validate_target_evidence(evidence, allow_synthetic=allow_synthetic)


def target_identity_sha256(evidence: dict) -> str:
    """Bind installed ownership to stable host identity across evidence phases."""
    fields = ("agnos_release", "architecture", "init_system", "openpilot_root", "zoompilot_commit",
              "service_account", "service_uid", "service_gid", "primary_group")
    return _sha(_canonical({name: evidence[name] for name in fields}))


def validate_runtime_identity(evidence: dict, *, system: str | None = None, machine: str | None = None,
                              account_lookup=None, group_lookup=None, group_ids=None):
    """Match reviewed evidence to this running Linux ARM64 target."""
    system = platform.system() if system is None else system
    machine = platform.machine() if machine is None else machine
    if system != "Linux" or machine not in {"aarch64", "arm64"}:
        raise InstallError("sender placement requires a Linux ARM64 target")
    account_lookup = account_lookup or pwd.getpwnam
    group_lookup = group_lookup or grp.getgrgid
    group_ids = group_ids or os.getgrouplist
    try:
        account = account_lookup(evidence["service_account"])
        primary_group = group_lookup(account.pw_gid).gr_name
        observed_groups = (None if evidence.get("schema_version") == 2 else
                           {group_lookup(gid).gr_name for gid in group_ids(account.pw_name, account.pw_gid)})
    except (KeyError, OSError, AttributeError) as exc:
        raise InstallError("cannot resolve the local comma account and groups") from exc
    if (account.pw_uid != evidence["service_uid"] or account.pw_gid != evidence["service_gid"]
            or primary_group != evidence["primary_group"]):
        raise InstallError("local comma UID/GID/groups differ from reviewed target evidence")
    if evidence.get("schema_version") == 2:
        # Placement evidence intentionally omits effective supplementary groups;
        # they are checked again by the full activation evidence gate.
        from scripts import collect_webrtc_target_evidence as collector
        if (collector.read_pid1_comm(Path("/")) != b"systemd\n"
                or collector._git_commit(Path("/"), evidence["openpilot_root"]) != evidence["zoompilot_commit"]):
            raise InstallError("local init manager or ZoomPilot checkout differs from placement evidence")
        return
    if observed_groups != set(evidence["service_groups"]):
        raise InstallError("local comma UID/GID/groups differ from reviewed target evidence")


def _load_bundle(stage_root: Path, expected_manifest_sha256: str) -> dict:
    if not isinstance(expected_manifest_sha256, str) or not DIGEST.fullmatch(expected_manifest_sha256):
        raise InstallError("independently reviewed sender-manifest SHA-256 is required")
    if stage_root.is_symlink() or not stage_root.is_dir():
        raise InstallError("sender stage is not a real directory")
    expected_files = set(stager.SOURCES) | {"bin/mirror-integration", stager.ENCODER_PATH, stager.MARKER, f"{PRODUCT}.service"}
    expected_dirs = {"bin", "comma", "zoompilot", "private"}
    expected_inventory = expected_files | expected_dirs
    with SafeRoot(stage_root) as source:
        if stat.S_IMODE(os.fstat(source.fd).st_mode) != 0o755:
            raise InstallError("sender stage root mode is invalid")
        manifest_bytes, manifest_info = source.read_file(stager.MANIFEST, stager.MAX_MANIFEST_BYTES)
        if stat.S_IMODE(manifest_info.st_mode) != 0o644 or _sha(manifest_bytes) != expected_manifest_sha256:
            raise InstallError("sender stage manifest digest or mode mismatch")
        manifest = _strict_json(manifest_bytes, "sender manifest")
        if (set(manifest) != {"schema", "product", "classification", "target", "activation_default", "files", "binary_sha256", "encoder_sha256"}
                or manifest.get("schema") != 1 or manifest.get("product") != PRODUCT
                or manifest.get("classification") != "unsigned-stage-untrusted"
                or manifest.get("target") != {"os": "linux", "architecture": "arm64", "cgo": False}
                or manifest.get("activation_default") is not False):
            raise InstallError("sender bundle is not the exact inactive Linux ARM64 stage")
        files = manifest.get("files")
        if not isinstance(files, dict) or set(files) != expected_inventory:
            raise InstallError("sender bundle manifest inventory is incomplete or contains extras")
        for directory in sorted(expected_dirs):
            info = source.stat(directory)
            if info is None or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != (0o700 if directory == "private" else 0o755):
                raise InstallError("sender bundle directory type or mode is invalid")
        if source.listdir("private"):
            raise InstallError("sender stage contains private configuration; refusing to copy secrets")
        allowed_top = {"bin", "comma", "zoompilot", "private", stager.MARKER,
                       f"{PRODUCT}.service", stager.MANIFEST}
        if set(source.listdir()) != allowed_top:
            raise InstallError("sender stage contains unknown top-level entries")
        if set(source.listdir("bin")) != {"mirror-integration", Path(stager.ENCODER_PATH).name}:
            raise InstallError("sender binary directory contains unknown entries")
        if set(source.listdir("comma")) != {"media_contract.py", "media_ipc_v3.py"}:
            raise InstallError("comma source directory contains unknown entries")
        if set(source.listdir("zoompilot")) != {Path(item).name for item in stager.SOURCES if item.startswith("zoompilot/")}:
            raise InstallError("ZoomPilot adapter directory contains unknown entries")
        payload: dict[str, bytes] = {}
        total = 0
        for path in sorted(expected_files):
            data, info = source.read_file(path)
            expected_mode = 0o755 if path in {"bin/mirror-integration", stager.ENCODER_PATH} else 0o644
            record = files[path]
            if (not isinstance(record, dict) or set(record) != {"mode", "sha256"}
                    or record["mode"] != expected_mode or stat.S_IMODE(info.st_mode) != expected_mode
                    or record["sha256"] != _sha(data)):
                raise InstallError(f"sender source or mode mismatch: {path}")
            total += len(data)
            if total > MAX_TOTAL_BYTES:
                raise InstallError("sender payload exceeds the aggregate size limit")
            payload[path] = data
        for directory in expected_dirs - {"private"}:
            record = files[directory]
            if not isinstance(record, dict) or record != {"mode": 0o755, "sha256": None}:
                raise InstallError("sender directory manifest mismatch")
        if files["private"] != {"mode": 0o700, "sha256": None}:
            raise InstallError("staged private directory manifest is invalid")
        if payload[f"{PRODUCT}.service"] != stager.UNIT.encode("utf-8"):
            raise InstallError("sender unit differs from the reviewed inactive template")
        if payload[stager.MARKER] != (PRODUCT + "\n").encode():
            raise InstallError("sender ownership marker is invalid")
        if manifest["binary_sha256"] != _sha(payload["bin/mirror-integration"]):
            raise InstallError("sender binary digest differs from manifest")
        if manifest["encoder_sha256"] != _sha(payload[stager.ENCODER_PATH]):
            raise InstallError("native encoder binary digest differs from manifest")
        try:
            stager.validate_encoder_bytes(payload[stager.ENCODER_PATH])
        except ValueError as exc:
            raise InstallError(str(exc)) from exc
        if total + len(manifest_bytes) > MAX_TOTAL_BYTES:
            raise InstallError("sender payload exceeds the aggregate size limit")
        # The manifest is outside its own inventory to avoid a hash cycle, but
        # it is still installed and separately owned by the target manifest.
        payload[stager.MANIFEST] = manifest_bytes
    return {"manifest": manifest, "manifest_sha256": expected_manifest_sha256, "payload": payload}


def _target_state_bytes(state: dict) -> bytes:
    encoded = _canonical(state)
    if len(encoded) > MAX_STATE_BYTES:
        raise InstallError("install manifest exceeds its size limit")
    return encoded


def _target_owned_entries(bundle: dict, fs: SafeRoot) -> dict:
    entries = {}
    for path, info in bundle["manifest"]["files"].items():
        if path == PRIVATE:
            continue
        entries[path] = {"mode": info["mode"], "uid": fs.project_uid,
                         "gid": fs.project_gid, "sha256": info["sha256"]}
    for path, data in bundle["payload"].items():
        entries[path] = {"mode": 0o755 if path in {"bin/mirror-integration", stager.ENCODER_PATH} else 0o644,
                         "uid": fs.project_uid, "gid": fs.project_gid, "sha256": _sha(data)}
    return entries


def _installed_capture_hook_matches(openpilot_root: Path) -> bool:
    """Require exact pinned renderer and Settings patches and helper bytes before activation."""
    try:
        from zoompilot import install_capture
        root = Path(openpilot_root)
        if root.is_symlink() or not root.is_dir():
            return False
        for relative in (install_capture.RENDERER_RELATIVE, install_capture.SETTINGS_RELATIVE,
                         *(item[0] for item in install_capture.managed_helpers())):
            current = root
            for component in relative.parts:
                current = current / component
                if current.is_symlink():
                    return False
        renderer = root / install_capture.RENDERER_RELATIVE
        settings = root / install_capture.SETTINGS_RELATIVE
        if (renderer.is_symlink() or not renderer.is_file()
                or settings.is_symlink() or not settings.is_file()):
            return False
        source = renderer.read_bytes()
        settings_source = settings.read_bytes()
        call, hook_import = install_capture.CALL.encode(), install_capture.IMPORT.encode()
        if source.count(call) != 1 or source.count(hook_import) != 1:
            return False
        pristine = source.replace(call, b"", 1).replace(hook_import, b"", 1)
        if (install_capture.blob_sha(pristine) != install_capture.UPSTREAM_BLOB
                or source != install_capture.modified_source(pristine)):
            return False
        settings_text = settings_source.decode("utf-8")
        if (settings_text.count(install_capture.SETTINGS_TILE) != 1
                or settings_text.count(install_capture.SETTINGS_IMPORT) != 1):
            return False
        pristine_settings = settings_text.replace(install_capture.SETTINGS_TILE, "\n", 1).replace(
            install_capture.SETTINGS_IMPORT, "", 1).encode("utf-8")
        if (install_capture.blob_sha(pristine_settings) != install_capture.SETTINGS_UPSTREAM_BLOB
                or settings_source != install_capture.modified_settings_source(pristine_settings)):
            return False
        for relative, expected_source in install_capture.managed_helpers():
            target = root / relative
            if target.is_symlink() or not target.is_file():
                return False
            if target.read_bytes() != expected_source.read_bytes():
                return False
        return True
    except (OSError, ValueError):
        return False


class SenderInstaller:
    """Inactive-only transaction logic shared by the real and fake boundaries."""

    def __init__(self, fs: SafeRoot, service_boundary, *, allow_synthetic: bool = False,
                 capture_hook_check=None):
        self.fs = fs
        self.service_boundary = service_boundary
        self.allow_synthetic = allow_synthetic
        self.capture_hook_check = capture_hook_check or _installed_capture_hook_matches

    def _read_state_at(self, root_name: str) -> tuple[dict, str]:
        data, info = self.fs.read_file(f"{root_name}/{STATE}", MAX_STATE_BYTES)
        if (stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != self.fs.project_uid
                or info.st_gid != self.fs.project_gid):
            raise InstallError("install manifest ownership or mode is invalid")
        state = _strict_json(data, "install manifest")
        if _canonical(state) != data:
            raise InstallError("install manifest is not canonical")
        return state, _sha(data)

    def _verify_root(self, root_name: str, evidence: dict, *,
                     allow_private_missing: bool = False) -> tuple[dict, str]:
        root_info = self.fs.stat(root_name)
        if (root_info is None or not stat.S_ISDIR(root_info.st_mode)
                or stat.S_IMODE(root_info.st_mode) != 0o755
                or (root_info.st_uid, root_info.st_gid) != (self.fs.project_uid, self.fs.project_gid)):
            raise InstallError("managed sender root is missing, non-directory, or unsafe")
        state, digest = self._read_state_at(root_name)
        base_keys = {"schema", "product", "status", "activation", "version_code", "source_manifest_sha256",
                     "target_evidence_sha256", "approved_plan_sha256", "service_account", "service_uid",
                     "service_gid", "private_directory", "owned_files"}
        state_schema = state.get("schema")
        schema2_keys = base_keys | {"target_identity_sha256", "evidence_schema_version"}
        if (not isinstance(state, dict) or type(state_schema) is not int
                or state_schema not in {1, 2} or set(state) != (base_keys if state_schema == 1 else schema2_keys)
                or state.get("product") != PRODUCT):
            raise InstallError("managed sender manifest schema is not recognized")
        for field in ("source_manifest_sha256", "target_evidence_sha256", "approved_plan_sha256"):
            if not isinstance(state[field], str) or not DIGEST.fullmatch(state[field]):
                raise InstallError("managed sender manifest contains an invalid digest")
        if state_schema == 1:
            if state["target_evidence_sha256"] != _sha(_canonical(evidence)):
                raise InstallError("target evidence changed since this sender tree was installed")
        elif (not isinstance(state["target_identity_sha256"], str)
              or not DIGEST.fullmatch(state["target_identity_sha256"])
              or type(state["evidence_schema_version"]) is not int
              or state["evidence_schema_version"] not in {1, 2}):
            raise InstallError("managed sender target identity declaration is invalid")
        elif state["evidence_schema_version"] == 1:
            if state["target_evidence_sha256"] != _sha(_canonical(evidence)):
                raise InstallError("full target evidence changed since this sender tree was installed")
        elif state["target_identity_sha256"] != target_identity_sha256(evidence):
            raise InstallError("target identity differs from the installed sender tree")
        if type(state.get("version_code")) is not int or state["version_code"] < 1:
            raise InstallError("managed sender version code is invalid")
        if state["activation"] != "inactive" or state["service_account"] != evidence["service_account"]:
            raise InstallError("managed sender is not in the expected inactive state")
        if (state["service_uid"], state["service_gid"]) != (evidence["service_uid"], evidence["service_gid"]):
            raise InstallError("service account identity changed; private state will not be re-owned")
        private = state["private_directory"]
        if private != {"path": PRIVATE, "mode": 0o700, "uid": evidence["service_uid"],
                       "gid": evidence["service_gid"]}:
            raise InstallError("private directory ownership declaration is invalid")
        private_info = self.fs.stat(f"{root_name}/{PRIVATE}")
        if private_info is None:
            if not allow_private_missing:
                raise InstallError("private state directory is missing")
        elif (not stat.S_ISDIR(private_info.st_mode)
              or stat.S_IMODE(private_info.st_mode) != 0o700
              or (private_info.st_uid, private_info.st_gid)
                  != (evidence["service_uid"], evidence["service_gid"])):
            raise InstallError("private state directory is missing or has changed ownership/mode")
        if state["status"] == "removed-private-retained":
            expected = {STATE} | ({PRIVATE} if private_info is not None else set())
            if (state["owned_files"] != {} or set(self.fs.listdir(root_name)) != expected
                    or (private_info is None and not allow_private_missing)):
                raise InstallError("retained-private tombstone contains unowned payload files")
            return state, digest
        if state["status"] != "installed" or not isinstance(state["owned_files"], dict):
            raise InstallError("managed sender manifest status is invalid")
        expected_owned = (set(stager.SOURCES) | {"bin/mirror-integration", stager.ENCODER_PATH, stager.MARKER,
                                                f"{PRODUCT}.service", stager.MANIFEST}
                          | {"bin", "comma", "zoompilot"})
        if set(state["owned_files"]) != expected_owned:
            raise InstallError("owned sender inventory is incomplete or contains unknown paths")
        expected_root = {"bin", "comma", "zoompilot", stager.MARKER,
                         f"{PRODUCT}.service", stager.MANIFEST, STATE}
        if private_info is not None:
            expected_root.add(PRIVATE)
        if set(self.fs.listdir(root_name)) != expected_root:
            raise InstallError("managed sender root contains unknown entries")
        for directory, expected_names in (("bin", {"mirror-integration", Path(stager.ENCODER_PATH).name}),
                                           ("comma", {"media_contract.py", "media_ipc_v3.py"}),
                                           ("zoompilot", {Path(item).name for item in stager.SOURCES if item.startswith("zoompilot/")})):
            info = self.fs.stat(f"{root_name}/{directory}")
            if (info is None or not stat.S_ISDIR(info.st_mode)
                    or stat.S_IMODE(info.st_mode) != 0o755
                    or (info.st_uid, info.st_gid) != (self.fs.project_uid, self.fs.project_gid)
                    or set(self.fs.listdir(f"{root_name}/{directory}")) != expected_names):
                raise InstallError("managed sender directory contains unowned entries")
        for path, record in state["owned_files"].items():
            _relative(path)
            if path.startswith(f"{PRIVATE}/") or path == PRIVATE or path == STATE:
                raise InstallError("private or state file cannot appear in owned payload inventory")
            info = self.fs.stat(f"{root_name}/{path}")
            if info is None:
                raise InstallError("owned sender file is missing")
            if stat.S_ISDIR(info.st_mode):
                actual_hash = None
                mode = stat.S_IMODE(info.st_mode)
            elif stat.S_ISREG(info.st_mode):
                data, info = self.fs.read_file(f"{root_name}/{path}")
                actual_hash = _sha(data)
                mode = stat.S_IMODE(info.st_mode)
            else:
                raise InstallError("owned sender path is not a regular file or directory")
            if (not isinstance(record, dict) or set(record) != {"mode", "uid", "gid", "sha256"}
                    or any(type(record[field]) is not int for field in ("mode", "uid", "gid"))
                    or (record["mode"], record["uid"], record["gid"], record["sha256"])
                    != (mode, self.fs.project_uid, self.fs.project_gid, actual_hash)
                    or (info.st_uid, info.st_gid) != (self.fs.project_uid, self.fs.project_gid)):
                raise InstallError("owned sender content, mode, or owner differs from manifest")
        return state, digest

    def _current(self, evidence: dict) -> tuple[dict | None, str | None]:
        info = self.fs.stat(DEST)
        if info is None:
            return None, None
        if not stat.S_ISDIR(info.st_mode):
            raise InstallError("destination exists but is not a directory")
        return self._verify_root(DEST, evidence)

    def plan_install(self, stage_root: Path, expected_manifest_sha256: str,
                     evidence: dict, expected_evidence_sha256: str, version_code: int) -> tuple[dict, str, dict]:
        validate_install_evidence(evidence, allow_synthetic=self.allow_synthetic)
        evidence_sha = _sha(_canonical(evidence))
        if evidence_sha != expected_evidence_sha256:
            raise InstallError("target-evidence digest mismatch")
        if type(version_code) is not int or not 1 <= version_code <= 2_147_483_647:
            raise InstallError("version code must be a positive externally reviewed integer")
        bundle = _load_bundle(stage_root, expected_manifest_sha256)
        self.service_boundary.assert_inactive_and_unregistered()
        current, current_sha = self._current(evidence)
        if current and current["status"] == "installed" and version_code <= current["version_code"]:
            raise InstallError("update version must be greater than the installed version")
        transaction = self.fs.stat(TXN)
        if transaction is not None:
            raise InstallError("pending sender transaction exists; recover it before planning")
        plan = {
            "schema": 1, "operation": "install" if current is None or current["status"] != "installed" else "update",
            "destination": DEST, "version_code": version_code,
            "current_manifest_sha256": current_sha,
            "source_manifest_sha256": expected_manifest_sha256,
            "target_evidence_sha256": evidence_sha,
            "activation": "inactive", "unit_registration": "none",
        }
        return plan, _sha(_canonical(plan)), bundle

    def plan_remove(self, evidence: dict, expected_evidence_sha256: str) -> tuple[dict, str]:
        validate_install_evidence(evidence, allow_synthetic=self.allow_synthetic)
        evidence_sha = _sha(_canonical(evidence))
        if evidence_sha != expected_evidence_sha256:
            raise InstallError("target-evidence digest mismatch")
        self.service_boundary.assert_inactive_and_unregistered()
        current, current_sha = self._current(evidence)
        if current is None or current["status"] == "removed-private-retained":
            operation = "no-op"
        else:
            operation = "remove-preserving-private"
        plan = {"schema": 1, "operation": operation, "destination": DEST,
                "current_manifest_sha256": current_sha, "target_evidence_sha256": evidence_sha,
                "activation": "inactive", "unit_registration": "none"}
        return plan, _sha(_canonical(plan))

    def _candidate_state(self, bundle: dict, evidence: dict, evidence_sha: str,
                         approved_sha: str, version_code: int) -> dict:
        owned = _target_owned_entries(bundle, self.fs)
        return {
            "schema": 2, "product": PRODUCT, "status": "installed", "activation": "inactive",
            "version_code": version_code, "source_manifest_sha256": bundle["manifest_sha256"],
            "target_evidence_sha256": evidence_sha, "approved_plan_sha256": approved_sha,
            "target_identity_sha256": target_identity_sha256(evidence),
            "evidence_schema_version": evidence["schema_version"],
            "service_account": evidence["service_account"], "service_uid": evidence["service_uid"],
            "service_gid": evidence["service_gid"],
            "private_directory": {"path": PRIVATE, "mode": 0o700,
                                  "uid": evidence["service_uid"], "gid": evidence["service_gid"]},
            "owned_files": owned,
        }

    def _write_candidate(self, candidate: str, bundle: dict, state: dict, evidence: dict):
        self.fs.mkdir(candidate, 0o755, self.fs.project_uid, self.fs.project_gid)
        for directory in ("bin", "comma", "zoompilot"):
            self.fs.mkdir(f"{candidate}/{directory}", 0o755, self.fs.project_uid, self.fs.project_gid)
        self.fs.mkdir(f"{candidate}/{PRIVATE}", 0o700, evidence["service_uid"], evidence["service_gid"])
        for path, data in bundle["payload"].items():
            mode = 0o755 if path in {"bin/mirror-integration", stager.ENCODER_PATH} else 0o644
            self.fs.write_new(f"{candidate}/{path}", data, mode, self.fs.project_uid, self.fs.project_gid)
        self.fs.write_new(f"{candidate}/{STATE}", _target_state_bytes(state), 0o600,
                          self.fs.project_uid, self.fs.project_gid)

    def apply_install(self, stage_root: Path, expected_manifest_sha256: str,
                      evidence: dict, expected_evidence_sha256: str, version_code: int,
                      approved_plan_sha256: str, *, fault_hook=None) -> str:
        plan, plan_sha, bundle = self.plan_install(stage_root, expected_manifest_sha256,
                                                   evidence, expected_evidence_sha256, version_code)
        if approved_plan_sha256 != plan_sha:
            raise InstallError("approval digest does not match the current sender plan")
        return self._apply("install", plan, plan_sha, bundle, evidence, version_code, fault_hook)

    def apply_remove(self, evidence: dict, expected_evidence_sha256: str,
                     approved_plan_sha256: str, *, fault_hook=None) -> str:
        plan, plan_sha = self.plan_remove(evidence, expected_evidence_sha256)
        if approved_plan_sha256 != plan_sha:
            raise InstallError("approval digest does not match the current removal plan")
        if plan["operation"] == "no-op":
            return "no-op"
        return self._apply("remove", plan, plan_sha, None, evidence, None, fault_hook)

    def _apply(self, operation: str, plan: dict, plan_sha: str, bundle: dict | None,
               evidence: dict, version_code: int | None, fault_hook=None) -> str:
        with self.fs.transaction_lock():
            return self._apply_locked(operation, plan, plan_sha, bundle, evidence,
                                      version_code, fault_hook)

    def _apply_locked(self, operation: str, plan: dict, plan_sha: str, bundle: dict | None,
                      evidence: dict, version_code: int | None, fault_hook=None) -> str:
        evidence_sha = plan["target_evidence_sha256"]
        current, current_sha = self._current(evidence)
        if current_sha != plan["current_manifest_sha256"]:
            raise InstallError("destination changed after plan approval")
        self.service_boundary.assert_inactive_and_unregistered()
        self.fs.mkdir(TXN, 0o700, self.fs.project_uid, self.fs.project_gid)
        candidate = f"{TXN}/candidate"
        backup = f"{TXN}/backup"
        try:
            if operation == "install":
                state = self._candidate_state(bundle, evidence, evidence_sha, plan_sha, version_code)
                self._write_candidate(candidate, bundle, state, evidence)
                new_state_sha = _sha(_target_state_bytes(state))
            else:
                state = {
                    "schema": 2, "product": PRODUCT, "status": "removed-private-retained",
                    "activation": "inactive", "version_code": current["version_code"],
                    "source_manifest_sha256": current["source_manifest_sha256"],
                    "target_evidence_sha256": evidence_sha, "approved_plan_sha256": plan_sha,
                    "target_identity_sha256": target_identity_sha256(evidence),
                    "evidence_schema_version": evidence["schema_version"],
                    "service_account": evidence["service_account"], "service_uid": evidence["service_uid"],
                    "service_gid": evidence["service_gid"],
                    "private_directory": {"path": PRIVATE, "mode": 0o700,
                                          "uid": evidence["service_uid"], "gid": evidence["service_gid"]},
                    "owned_files": {},
                }
                self.fs.mkdir(candidate, 0o755, self.fs.project_uid, self.fs.project_gid)
                self.fs.mkdir(f"{candidate}/{PRIVATE}", 0o700, evidence["service_uid"], evidence["service_gid"])
                self.fs.write_new(f"{candidate}/{STATE}", _target_state_bytes(state), 0o600,
                                  self.fs.project_uid, self.fs.project_gid)
                new_state_sha = _sha(_target_state_bytes(state))
            journal = {"schema": 1, "operation": operation, "phase": "prepared",
                       "old_state_sha256": current_sha, "new_state_sha256": new_state_sha,
                       "private_uid": evidence["service_uid"], "private_gid": evidence["service_gid"]}
            self.fs.write_new(f"{TXN}/journal.json", _canonical(journal), 0o600,
                              self.fs.project_uid, self.fs.project_gid)
            if fault_hook:
                fault_hook("prepared")
            if current is not None:
                self.fs.rename(DEST, backup)
                journal["phase"] = "backup_moved"
                self._write_journal(journal)
                if fault_hook:
                    fault_hook("backup_moved")
                self.fs.rmdir(f"{candidate}/{PRIVATE}")
                self.fs.rename(f"{backup}/{PRIVATE}", f"{candidate}/{PRIVATE}")
                journal["phase"] = "private_moved"
                self._write_journal(journal)
                if fault_hook:
                    fault_hook("private_moved")
            self.fs.rename(candidate, DEST)
            journal["phase"] = "published"
            self._write_journal(journal)
            if fault_hook:
                fault_hook("published")
            observed, observed_sha = self._verify_root(DEST, evidence)
            if observed_sha != new_state_sha or observed["status"] != state["status"]:
                raise InstallError("published sender tree differs from the approved manifest")
            journal["phase"] = "committed"
            self._write_journal(journal)
            if fault_hook:
                fault_hook("committed")
            self._finalize_transaction(evidence, journal)
            return "installed-inactive" if operation == "install" else "removed-private-retained"
        except Exception:
            self._recover_locked(evidence)
            raise

    def _write_journal(self, journal: dict):
        self.fs.write_atomic(f"{TXN}/journal.json", _canonical(journal), 0o600,
                             self.fs.project_uid, self.fs.project_gid)

    def _read_journal(self, evidence: dict) -> dict:
        txn_info = self.fs.stat(TXN)
        if (txn_info is None or not stat.S_ISDIR(txn_info.st_mode)
                or stat.S_IMODE(txn_info.st_mode) != 0o700
                or (txn_info.st_uid, txn_info.st_gid) != (self.fs.project_uid, self.fs.project_gid)):
            raise InstallError("pending transaction directory is missing or unsafe")
        names = set(self.fs.listdir(TXN))
        if "journal.json" not in names or names - {"journal.json", "backup", "candidate"}:
            raise InstallError("pending transaction has no journal or contains unknown entries")
        data, info = self.fs.read_file(f"{TXN}/journal.json", 16 * 1024)
        if (stat.S_IMODE(info.st_mode) != 0o600
                or (info.st_uid, info.st_gid) != (self.fs.project_uid, self.fs.project_gid)):
            raise InstallError("pending journal ownership or mode is unsafe")
        journal = _strict_json(data, "sender transaction journal")
        old_sha, new_sha = journal.get("old_state_sha256"), journal.get("new_state_sha256")
        if (set(journal) != {"schema", "operation", "phase", "old_state_sha256", "new_state_sha256", "private_uid", "private_gid"}
                or type(journal.get("schema")) is not int or journal.get("schema") != 1
                or not isinstance(journal.get("operation"), str)
                or journal.get("operation") not in {"install", "remove"}
                or not isinstance(journal.get("phase"), str)
                or journal.get("phase") not in {"prepared", "backup_moved", "private_moved", "published", "committed"}
                or not isinstance(new_sha, str) or not DIGEST.fullmatch(new_sha)
                or (old_sha is not None and (not isinstance(old_sha, str) or not DIGEST.fullmatch(old_sha)))
                or type(journal.get("private_uid")) is not int
                or type(journal.get("private_gid")) is not int
                or (journal["private_uid"], journal["private_gid"])
                    != (evidence["service_uid"], evidence["service_gid"])
                or (journal["operation"] == "remove" and old_sha is None)):
            raise InstallError("pending transaction journal is malformed")
        return journal

    def _verify_transaction_roots(self, journal: dict, evidence: dict) -> dict:
        """Read and validate every tree before recovery is allowed to mutate one."""
        roots = {}
        for name, path in (("active", DEST), ("backup", f"{TXN}/backup"),
                           ("candidate", f"{TXN}/candidate")):
            if self.fs.stat(path) is None:
                roots[name] = None
                continue
            state, digest = self._verify_root(path, evidence, allow_private_missing=True)
            roots[name] = {"state": state, "sha256": digest,
                           "private": self.fs.stat(f"{path}/{PRIVATE}") is not None}
        old_sha, new_sha = journal["old_state_sha256"], journal["new_state_sha256"]
        if roots["backup"] is not None and (old_sha is None or roots["backup"]["sha256"] != old_sha):
            raise InstallError("backup differs from the complete prior owned tree")
        if roots["candidate"] is not None and roots["candidate"]["sha256"] != new_sha:
            raise InstallError("candidate differs from the complete approved new tree")
        if roots["active"] is not None:
            active_sha = roots["active"]["sha256"]
            if active_sha != new_sha and (old_sha is None or active_sha != old_sha):
                raise InstallError("active destination differs from both journaled owned trees")
        if roots["active"] is not None and roots["candidate"] is not None:
            if (journal["phase"] != "prepared" or roots["backup"] is not None
                    or old_sha is None or roots["active"]["sha256"] != old_sha):
                raise InstallError("active and candidate trees coexist unexpectedly")
        if roots["backup"] is not None and roots["active"] is not None:
            if roots["active"]["sha256"] != new_sha:
                raise InstallError("prior tree is duplicated outside its backup during recovery")
        return roots

    def _remove_verified_payload(self, root_name: str, expected_sha: str, evidence: dict,
                                 *, private_must_be_absent: bool = False):
        state, digest = self._verify_root(root_name, evidence, allow_private_missing=True)
        if digest != expected_sha:
            raise InstallError("refusing to remove a tree outside the approved transaction")
        private_path = f"{root_name}/{PRIVATE}"
        if self.fs.stat(private_path) is not None:
            if private_must_be_absent:
                raise InstallError("private state remains in a tree scheduled for cleanup")
            self._require_empty_private(private_path)
            self.fs.rmdir(private_path)
        owned = state["owned_files"]
        for path, record in sorted(owned.items()):
            if record["sha256"] is not None:
                self.fs.unlink(f"{root_name}/{path}")
        for path, record in sorted(owned.items(), key=lambda item: item[0].count("/"), reverse=True):
            if record["sha256"] is None:
                self.fs.rmdir(f"{root_name}/{path}")
        self.fs.unlink(f"{root_name}/{STATE}")
        self.fs.rmdir(root_name)

    def _remove_transaction_journal(self):
        if set(self.fs.listdir(TXN)) != {"journal.json"}:
            raise InstallError("refusing to clean a transaction with unexpected entries")
        self.fs.unlink(f"{TXN}/journal.json")
        self.fs.rmdir(TXN)

    def recover(self, evidence: dict) -> str:
        validate_install_evidence(evidence, allow_synthetic=self.allow_synthetic)
        with self.fs.transaction_lock():
            return self._recover_locked(evidence)

    def _recover_locked(self, evidence: dict) -> str:
        validate_install_evidence(evidence, allow_synthetic=self.allow_synthetic)
        self.service_boundary.assert_inactive_and_unregistered()
        txn_info = self.fs.stat(TXN)
        if txn_info is None:
            return "no-pending-transaction"
        if (not stat.S_ISDIR(txn_info.st_mode) or stat.S_IMODE(txn_info.st_mode) != 0o700
                or (txn_info.st_uid, txn_info.st_gid) != (self.fs.project_uid, self.fs.project_gid)):
            raise InstallError("pending transaction path is unsafe")
        names = set(self.fs.listdir(TXN))
        if not names:
            self.fs.rmdir(TXN)
            return "discarded-empty-transaction"
        if "journal.json" not in names:
            raise InstallError("pending transaction lacks a trustworthy journal; left unchanged")
        journal = self._read_journal(evidence)
        roots = self._verify_transaction_roots(journal, evidence)
        old_sha, new_sha = journal["old_state_sha256"], journal["new_state_sha256"]
        if journal["phase"] == "committed":
            self._finalize_transaction(evidence, journal, preverified=roots)
            return "finalized-committed-transaction"

        if old_sha is None:
            if journal["operation"] != "install" or roots["backup"] is not None:
                raise InstallError("first-install transaction contains an unexpected backup")
            present = [name for name in ("active", "candidate") if roots[name] is not None]
            if len(present) != 1:
                raise InstallError("first-install transaction has an ambiguous published tree")
            for name in present:
                root_name = DEST if name == "active" else f"{TXN}/candidate"
                private_path = f"{root_name}/{PRIVATE}"
                if self.fs.stat(private_path) is None:
                    raise InstallError("first-install tree lost its private directory")
                self._require_empty_private(private_path)
            root_name = DEST if present[0] == "active" else f"{TXN}/candidate"
            self._remove_verified_payload(root_name, new_sha, evidence)
            self._remove_transaction_journal()
            return "rolled-back-first-install"

        if roots["backup"] is None:
            if roots["active"] is None or roots["active"]["sha256"] != old_sha:
                raise InstallError("prior owned tree is unavailable; recovery left unchanged")
            if not roots["active"]["private"]:
                raise InstallError("prior private state is unavailable; recovery left unchanged")
            if roots["candidate"] is not None:
                candidate_private = f"{TXN}/candidate/{PRIVATE}"
                if self.fs.stat(candidate_private) is not None:
                    self._require_empty_private(candidate_private)
                self._remove_verified_payload(f"{TXN}/candidate", new_sha, evidence)
            self._remove_transaction_journal()
            return "discarded-unpublished-update"

        backup_private = f"{TXN}/backup/{PRIVATE}"
        active_private = f"{DEST}/{PRIVATE}"
        candidate_private = f"{TXN}/candidate/{PRIVATE}"
        if roots["backup"]["private"]:
            for path, root in ((active_private, roots["active"]),
                               (candidate_private, roots["candidate"])):
                if root is not None and root["private"]:
                    self._require_empty_private(path)
            private_source = None
        else:
            sources = [(path, root) for path, root in ((active_private, roots["active"]),
                                                        (candidate_private, roots["candidate"]))
                       if root is not None and root["private"]]
            if len(sources) != 1:
                raise InstallError("private state source is ambiguous or missing; recovery left unchanged")
            private_source = sources[0][0]

        if private_source is not None:
            self.fs.rename(private_source, backup_private)
        if roots["active"] is not None:
            self._remove_verified_payload(DEST, new_sha, evidence)
        if roots["candidate"] is not None:
            self._remove_verified_payload(f"{TXN}/candidate", new_sha, evidence)
        if self.fs.stat(backup_private) is None:
            raise InstallError("private state was not restored to the prior tree")
        self.fs.rename(f"{TXN}/backup", DEST)
        self._remove_transaction_journal()
        return "restored-prior-install"

    def _require_empty_private(self, path: str):
        if self.fs.stat(path) is None:
            return
        info = self.fs.stat(path)
        if not stat.S_ISDIR(info.st_mode) or self.fs.listdir(path):
            raise InstallError("refusing to delete non-empty or unsafe private state")

    def _finalize_transaction(self, evidence: dict, journal: dict, *, preverified=None):
        roots = preverified or self._verify_transaction_roots(journal, evidence)
        names = set(self.fs.listdir(TXN))
        expected_names = {"journal.json"} | ({"backup"} if roots["backup"] is not None else set())
        if names != expected_names or roots["active"] is None or roots["active"]["sha256"] != journal["new_state_sha256"]:
            raise InstallError("committed transaction layout is not exact; cleanup refused")
        if roots["candidate"] is not None:
            raise InstallError("committed transaction unexpectedly retains a candidate")
        if not roots["active"]["private"]:
            raise InstallError("committed tree has no verified private directory; cleanup refused")
        if roots["backup"] is not None:
            if journal["old_state_sha256"] is None or roots["backup"]["sha256"] != journal["old_state_sha256"]:
                raise InstallError("committed backup does not match the prior owned tree")
            self._remove_verified_payload(f"{TXN}/backup", journal["old_state_sha256"],
                                          evidence, private_must_be_absent=True)
        self._remove_transaction_journal()

    def status(self, evidence: dict) -> dict:
        validate_target_evidence(evidence, allow_synthetic=self.allow_synthetic)
        if self.fs.stat(DEST) is None:
            return {"installed": False, "private_state": "absent", "activation": "inactive"}
        state, digest = self._verify_root(DEST, evidence)
        return {"installed": state["status"] == "installed", "private_state": "preserved",
                "activation": "inactive", "version_code": state["version_code"],
                "manifest_sha256": digest}

    def _service_marker(self, data: bytes, evidence: dict, evidence_sha: str) -> dict:
        marker, info = self.fs.read_file(f"{DEST}/{PRIVATE}/{APPROVAL_MARKER}", 4096)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or (info.st_uid, info.st_gid) != (evidence["service_uid"], evidence["service_gid"])):
            raise InstallError("operator admission marker has unsafe ownership or mode")
        value = _strict_json(marker, "operator admission marker")
        expected_keys = {"schema", "product", "activation_plan_sha256",
                         "target_evidence_sha256", "unit_sha256", "boot_enable"}
        if (set(value) != expected_keys or type(value.get("schema")) is not int
                or value.get("schema") != 1
                or value.get("product") != PRODUCT or value.get("boot_enable") is not False
                or value.get("target_evidence_sha256") != evidence_sha
                or value.get("unit_sha256") != _sha(data)
                or not isinstance(value.get("activation_plan_sha256"), str)
                or not DIGEST.fullmatch(value["activation_plan_sha256"])
                or _canonical(value) != marker):
            raise InstallError("operator admission marker does not match this target and unit")
        return value

    def _activation_prerequisites(self, evidence: dict, *, require_no_marker: bool) -> tuple[dict, str, dict]:
        current, current_sha = self._current(evidence)
        if current is None or current["status"] != "installed":
            raise InstallError("an intact installed sender tree is required before service activation")
        if self.fs.stat(TXN) is not None:
            raise InstallError("pending sender transaction exists; recover it before service activation")
        if evidence["h264_encoder"].get("max_sessions", 0) < MIN_TARGET_ENCODER_SESSIONS:
            raise InstallError("target MSM VIDC concurrent-session evidence is missing or below the safe minimum")
        if not self.capture_hook_check(Path(evidence["openpilot_root"])):
            raise InstallError("pinned raw UI capture hook is missing or changed; sender was not activated")
        private_info = self.fs.stat(f"{DEST}/{PRIVATE}")
        if (private_info is None or not stat.S_ISDIR(private_info.st_mode)
                or stat.S_IMODE(private_info.st_mode) != 0o700
                or (private_info.st_uid, private_info.st_gid)
                    != (evidence["service_uid"], evidence["service_gid"])):
            raise InstallError("private LAN configuration directory has unsafe ownership or mode")
        if require_no_marker and self.fs.stat(f"{DEST}/{PRIVATE}/{APPROVAL_MARKER}") is not None:
            raise InstallError("operator admission marker already exists; inspect or recover service state")
        try:
            config, config_info = self.fs.read_file(f"{DEST}/{PRIVATE}/{LAN_CONFIG}", MAX_LAN_CONFIG_BYTES)
        except InstallError as exc:
            raise InstallError("private lan.json enrollment is missing or unsafe") from exc
        if (stat.S_IMODE(config_info.st_mode) != 0o600
                or (config_info.st_uid, config_info.st_gid)
                    != (evidence["service_uid"], evidence["service_gid"])):
            raise InstallError("private LAN enrollment must be a mode-0600 service-owned file")
        fields = _strict_json(config, "private LAN enrollment")
        for name in ("certificate", "private_key"):
            value = fields.get(name)
            try:
                parts = _relative(value)
            except InstallError as exc:
                raise InstallError("LAN certificate and key must be relative paths under private/") from exc
            if len(parts) != 2 or parts[0] != PRIVATE:
                raise InstallError("LAN certificate and key must stay inside private/")
            _, info = self.fs.read_file(f"{DEST}/{value}", 128 * 1024)
            if (stat.S_IMODE(info.st_mode) != 0o600
                    or (info.st_uid, info.st_gid)
                        != (evidence["service_uid"], evidence["service_gid"])):
                raise InstallError("LAN certificate/key file has unsafe owner or mode")
        # Use the exact runtime parser; this validates schema, private IPv4 scope,
        # interface and certificate presence without opening a listener.
        try:
            from zoompilot.lan_supervisor import LANEnrollment
            LANEnrollment.load(self.fs.path / DEST / PRIVATE / LAN_CONFIG,
                               self.fs.path / DEST, None)
        except (OSError, ValueError) as exc:
            raise InstallError("private LAN enrollment failed its startup preflight") from exc
        return current, current_sha, fields

    @staticmethod
    def _service_plan(operation: str, current_sha: str | None, evidence_sha: str,
                      unit_bytes: bytes, service_state: dict) -> dict:
        return {"schema": 1, "product": PRODUCT, "operation": operation,
                "destination": DEST, "current_manifest_sha256": current_sha,
                "target_evidence_sha256": evidence_sha, "unit_sha256": _sha(unit_bytes),
                "service_state": service_state, "boot_enable": False}

    def plan_activate(self, evidence: dict, expected_evidence_sha256: str) -> tuple[dict, str]:
        validate_target_evidence(evidence, allow_synthetic=self.allow_synthetic)
        evidence_sha = _sha(_canonical(evidence))
        if evidence_sha != expected_evidence_sha256:
            raise InstallError("target-evidence digest mismatch")
        _, current_sha, _ = self._activation_prerequisites(evidence, require_no_marker=True)
        service_state = self.service_boundary.inspect(stager.UNIT.encode("utf-8"))
        if service_state["registered"] or service_state["active"] or service_state["boot_enabled"]:
            raise InstallError("sender unit is already registered or active")
        plan = self._service_plan("activate", current_sha, evidence_sha,
                                  stager.UNIT.encode("utf-8"), service_state)
        return plan, _sha(_canonical(plan))

    def plan_restore_service(self, evidence: dict,
                             expected_evidence_sha256: str) -> tuple[dict, str]:
        """Plan recovery of a previously approved volatile unit.

        A unit under /run disappears on reboot. The persistent approval marker
        is the authorization to reconstruct that exact unit for the current
        boot; it is never recreated from an unapproved or partial state.
        """
        validate_target_evidence(evidence, allow_synthetic=self.allow_synthetic)
        evidence_sha = _sha(_canonical(evidence))
        if evidence_sha != expected_evidence_sha256:
            raise InstallError("target-evidence digest mismatch")
        _, current_sha, _ = self._activation_prerequisites(evidence, require_no_marker=False)
        marker = self._read_marker_or_none(evidence, evidence_sha)
        if marker is None:
            raise InstallError("a valid prior sender approval is required to restore the service")
        service_state = self.service_boundary.inspect(stager.UNIT.encode("utf-8"))
        if service_state["boot_enabled"]:
            raise InstallError("unexpected boot-enabled sender state; refusing restoration")
        operation = "restore" if not service_state["active"] else "already-active"
        plan = self._service_plan(operation, current_sha, evidence_sha,
                                  stager.UNIT.encode("utf-8"), service_state)
        plan["activation_plan_sha256"] = marker["activation_plan_sha256"]
        marker_data, marker_info = self.fs.read_file(
            f"{DEST}/{PRIVATE}/{APPROVAL_MARKER}", MAX_MARKER_BYTES)
        if ((marker_info.st_uid, marker_info.st_gid) !=
                (evidence["service_uid"], evidence["service_gid"])):
            raise InstallError("operator admission marker ownership changed")
        plan["approval_marker_sha256"] = _sha(marker_data)
        return plan, _sha(_canonical(plan))

    def _read_marker_or_none(self, evidence: dict, evidence_sha: str) -> dict | None:
        info = self.fs.stat(f"{DEST}/{PRIVATE}/{APPROVAL_MARKER}")
        if info is None:
            return None
        return self._service_marker(stager.UNIT.encode("utf-8"), evidence, evidence_sha)

    def plan_deactivate(self, evidence: dict, expected_evidence_sha256: str,
                        *, recovery: bool = False) -> tuple[dict, str]:
        validate_target_evidence(evidence, allow_synthetic=self.allow_synthetic)
        evidence_sha = _sha(_canonical(evidence))
        if evidence_sha != expected_evidence_sha256:
            raise InstallError("target-evidence digest mismatch")
        current, current_sha = self._current(evidence)
        if current is None or current["status"] != "installed":
            raise InstallError("an intact installed sender tree is required to deactivate its service")
        marker = self._read_marker_or_none(evidence, evidence_sha)
        service_state = self.service_boundary.inspect(stager.UNIT.encode("utf-8"))
        if marker is None and not service_state["registered"]:
            if recovery:
                plan = self._service_plan("recover", current_sha, evidence_sha,
                                          stager.UNIT.encode("utf-8"), service_state)
                return plan, _sha(_canonical(plan))
            raise InstallError("sender has no approved activation to deactivate")
        if marker is None and not recovery:
            raise InstallError("registered sender has no approval marker; use explicit recovery")
        operation = "recover" if recovery else "deactivate"
        plan = self._service_plan(operation, current_sha, evidence_sha,
                                  stager.UNIT.encode("utf-8"), service_state)
        if marker is not None:
            plan["activation_plan_sha256"] = marker["activation_plan_sha256"]
        return plan, _sha(_canonical(plan))

    def _write_service_marker(self, plan_sha: str, evidence: dict, evidence_sha: str):
        marker = {"schema": 1, "product": PRODUCT,
                  "activation_plan_sha256": plan_sha,
                  "target_evidence_sha256": evidence_sha,
                  "unit_sha256": _sha(stager.UNIT.encode("utf-8")),
                  "boot_enable": False}
        self.fs.write_new(f"{DEST}/{PRIVATE}/{APPROVAL_MARKER}", _canonical(marker),
                          0o600, evidence["service_uid"], evidence["service_gid"])

    def _remove_service_marker(self, evidence: dict, evidence_sha: str):
        if self.fs.stat(f"{DEST}/{PRIVATE}/{APPROVAL_MARKER}") is None:
            return
        self._service_marker(stager.UNIT.encode("utf-8"), evidence, evidence_sha)
        self.fs.unlink(f"{DEST}/{PRIVATE}/{APPROVAL_MARKER}")

    def activate_service(self, evidence: dict, expected_evidence_sha256: str,
                         approved_plan_sha256: str) -> str:
        with self.fs.transaction_lock():
            plan, plan_sha = self.plan_activate(evidence, expected_evidence_sha256)
            if approved_plan_sha256 != plan_sha:
                raise InstallError("approval digest does not match the current service activation plan")
            evidence_sha = plan["target_evidence_sha256"]
            self._write_service_marker(plan_sha, evidence, evidence_sha)
            try:
                state = self.service_boundary.activate(stager.UNIT.encode("utf-8"))
                if not state["active"] or state["boot_enabled"]:
                    raise InstallError("service activation state is not manual-only and active")
            except Exception as exc:
                try:
                    self.service_boundary.recover(stager.UNIT.encode("utf-8"))
                    self._remove_service_marker(evidence, evidence_sha)
                except Exception as recovery_error:
                    raise InstallError("service activation failed; run recover-service with the exact target evidence") from recovery_error
                raise InstallError("service activation failed and project-only rollback completed") from exc
            return "active-manual-only"

    def restore_service(self, evidence: dict, expected_evidence_sha256: str,
                        approved_plan_sha256: str) -> str:
        """Re-register an already-approved unit after volatile /run loss.

        This is an explicit recovery operation, not a boot hook. It preserves
        the existing approval marker and private TLS enrollment on both success
        and failure so the operator can safely retry the same recovery.
        """
        with self.fs.transaction_lock():
            plan, plan_sha = self.plan_restore_service(evidence, expected_evidence_sha256)
            if approved_plan_sha256 != plan_sha:
                raise InstallError("approval digest does not match the current service restore plan")
            if plan["operation"] == "already-active":
                return "already-active-no-op"
            marker_data, _ = self.fs.read_file(
                f"{DEST}/{PRIVATE}/{APPROVAL_MARKER}", MAX_MARKER_BYTES)
            if _sha(marker_data) != plan["approval_marker_sha256"]:
                raise InstallError("operator approval changed after service restore review")
            expected_unit = stager.UNIT.encode("utf-8")
            state = self.service_boundary.inspect(expected_unit)
            if state["registered"]:
                # This only removes/reloads the exact project unit. The durable
                # approval marker and enrollment are deliberately untouched.
                self.service_boundary.recover(expected_unit)
            state = self.service_boundary.activate(expected_unit)
            if not state["registered"] or not state["active"] or state["boot_enabled"]:
                raise InstallError("approved sender service did not restore as current-boot-only")
            return "restored-current-boot-only"

    def deactivate_service(self, evidence: dict, expected_evidence_sha256: str,
                           approved_plan_sha256: str, *, recovery: bool = False) -> str:
        with self.fs.transaction_lock():
            plan, plan_sha = self.plan_deactivate(evidence, expected_evidence_sha256,
                                                  recovery=recovery)
            if approved_plan_sha256 != plan_sha:
                raise InstallError("approval digest does not match the current service removal plan")
            self.service_boundary.deactivate(stager.UNIT.encode("utf-8"))
            self._remove_service_marker(evidence, plan["target_evidence_sha256"])
            return "service-inactive-unregistered"

    def service_status(self, evidence: dict, expected_evidence_sha256: str) -> dict:
        validate_install_evidence(evidence, allow_synthetic=self.allow_synthetic)
        evidence_sha = _sha(_canonical(evidence))
        if evidence_sha != expected_evidence_sha256:
            raise InstallError("target-evidence digest mismatch")
        current, current_sha = self._current(evidence)
        if current is None or current["status"] != "installed":
            return {"installed": False, "service": "absent", "boot_enabled": False}
        marker = self._read_marker_or_none(evidence, evidence_sha)
        state = self.service_boundary.inspect(stager.UNIT.encode("utf-8"))
        recovery_action = None
        if state["registered"] and marker is None:
            service_state = "recovery-required"
            recovery_action = "plan-recover-service"
        elif marker is not None and (not state["registered"] or not state["active"]):
            service_state = "recovery-required"
            recovery_action = "plan-restore-service"
        elif state["active"]:
            service_state = "active"
        elif state.get("state") == "failed":
            service_state = "failed"
        else:
            service_state = "inactive"
        result = {"installed": True, "service": service_state,
                "registered": state["registered"], "active": state["active"],
                "boot_enabled": state["boot_enabled"], "version_code": current["version_code"],
                "manifest_sha256": current_sha}
        if recovery_action is not None:
            result["recovery_action"] = recovery_action
        return result


def _read_evidence_cli(path: Path, expected_digest: str) -> tuple[dict, str]:
    if not isinstance(expected_digest, str) or not DIGEST.fullmatch(expected_digest):
        raise InstallError("independently reviewed target-evidence SHA-256 is required")
    try:
        fd = os.open(path, os.O_RDONLY | NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
                     | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise InstallError("cannot safely open target evidence file") from exc
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_size > MAX_EVIDENCE_BYTES
                or stat.S_IMODE(info.st_mode) & 0o022):
            raise InstallError("target evidence file is unsafe or oversized")
        chunks = []
        remaining = MAX_EVIDENCE_BYTES + 1
        while remaining:
            part = os.read(fd, min(16 * 1024, remaining))
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    if len(data) > MAX_EVIDENCE_BYTES:
        raise InstallError("target evidence exceeds 64 KiB")
    if _sha(data) != expected_digest:
        raise InstallError("target-evidence digest mismatch")
    evidence = _strict_json(data, "target evidence")
    validate_install_evidence(evidence)
    return evidence, _sha(_canonical(evidence))


def _cli(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    plan = sub.add_parser("plan", help="print an inactive install plan without writes")
    plan.add_argument("--stage", type=Path, required=True)
    plan.add_argument("--manifest-sha256", required=True)
    plan.add_argument("--target-evidence", type=Path, required=True)
    plan.add_argument("--target-evidence-sha256", required=True)
    plan.add_argument("--version-code", type=int, required=True)
    apply = sub.add_parser("apply", help="apply the exact approved inactive plan")
    apply.add_argument("--stage", type=Path, required=True)
    apply.add_argument("--manifest-sha256", required=True)
    apply.add_argument("--target-evidence", type=Path, required=True)
    apply.add_argument("--target-evidence-sha256", required=True)
    apply.add_argument("--version-code", type=int, required=True)
    apply.add_argument("--approve-plan-sha256", required=True)
    remove_plan = sub.add_parser("plan-remove", help="plan inactive removal, preserving private state")
    remove_plan.add_argument("--target-evidence", type=Path, required=True)
    remove_plan.add_argument("--target-evidence-sha256", required=True)
    remove_apply = sub.add_parser("remove", help="apply the exact approved inactive removal")
    remove_apply.add_argument("--target-evidence", type=Path, required=True)
    remove_apply.add_argument("--target-evidence-sha256", required=True)
    remove_apply.add_argument("--approve-plan-sha256", required=True)
    recovery = sub.add_parser("recover", help="recover an interrupted inactive transaction")
    recovery.add_argument("--target-evidence", type=Path, required=True)
    recovery.add_argument("--target-evidence-sha256", required=True)
    plan_activate = sub.add_parser("plan-activate", help="plan manual-only project sender activation")
    plan_activate.add_argument("--target-evidence", type=Path, required=True)
    plan_activate.add_argument("--target-evidence-sha256", required=True)
    activate = sub.add_parser("activate", help="register and start only the approved project unit; never enable at boot")
    activate.add_argument("--target-evidence", type=Path, required=True)
    activate.add_argument("--target-evidence-sha256", required=True)
    activate.add_argument("--approve-plan-sha256", required=True)
    service_status = sub.add_parser("status-service", help="read-only installation and project service status")
    service_status.add_argument("--target-evidence", type=Path, required=True)
    service_status.add_argument("--target-evidence-sha256", required=True)
    plan_deactivate = sub.add_parser("plan-deactivate", help="plan stopping and unregistering only this project unit")
    plan_deactivate.add_argument("--target-evidence", type=Path, required=True)
    plan_deactivate.add_argument("--target-evidence-sha256", required=True)
    deactivate = sub.add_parser("deactivate", help="stop and unregister only the exact project-owned unit")
    deactivate.add_argument("--target-evidence", type=Path, required=True)
    deactivate.add_argument("--target-evidence-sha256", required=True)
    deactivate.add_argument("--approve-plan-sha256", required=True)
    plan_restore_service = sub.add_parser("plan-restore-service", help="plan restoring an intact approved unit lost from volatile /run")
    plan_restore_service.add_argument("--target-evidence", type=Path, required=True)
    plan_restore_service.add_argument("--target-evidence-sha256", required=True)
    restore_service = sub.add_parser("restore-service", help="restore the exact previously approved unit for this boot")
    restore_service.add_argument("--target-evidence", type=Path, required=True)
    restore_service.add_argument("--target-evidence-sha256", required=True)
    restore_service.add_argument("--approve-plan-sha256", required=True)
    plan_recover_service = sub.add_parser("plan-recover-service", help="plan idempotent service interruption recovery")
    plan_recover_service.add_argument("--target-evidence", type=Path, required=True)
    plan_recover_service.add_argument("--target-evidence-sha256", required=True)
    recover_service = sub.add_parser("recover-service", help="stop/remove only an exact interrupted project unit")
    recover_service.add_argument("--target-evidence", type=Path, required=True)
    recover_service.add_argument("--target-evidence-sha256", required=True)
    recover_service.add_argument("--approve-plan-sha256", required=True)
    args = parser.parse_args(argv)
    if sys.platform != "linux":
        parser.error("real target operations are supported only on Linux AGNOS")
    mutating = {"apply", "remove", "recover", "activate", "restore-service", "deactivate", "recover-service"}
    if args.action in mutating and os.geteuid() != 0:
        parser.error("placement/service changes require root; this command does not use sudo")
    if Path("/data").is_symlink() or not Path("/data").is_dir():
        parser.error("required AGNOS /data directory is missing or unsafe")
    try:
        evidence, evidence_sha = _read_evidence_cli(args.target_evidence, args.target_evidence_sha256)
        placement_actions = {"plan", "apply", "plan-remove", "remove", "recover", "status-service"}
        if args.action in placement_actions:
            validate_install_evidence(evidence)
        else:
            validate_target_evidence(evidence)
        if evidence.get("schema_version") == 2 and args.action not in placement_actions:
            raise InstallError("inactive-placement evidence cannot authorize service or video operations")
        validate_runtime_identity(evidence)
        with SafeRoot(Path("/data"), expected_uid=0, expected_gid=0) as fs:
            boundary = SystemdProjectBoundary(evidence["systemctl_path"], evidence["systemctl_sha256"])
            installer = SenderInstaller(fs, boundary, allow_synthetic=False)
            if args.action == "plan":
                plan_value, plan_sha, _ = installer.plan_install(
                    args.stage, args.manifest_sha256, evidence, evidence_sha, args.version_code)
                print(json.dumps({"plan": plan_value, "approval_sha256": plan_sha}, sort_keys=True))
            elif args.action == "apply":
                result = installer.apply_install(args.stage, args.manifest_sha256, evidence,
                                                 evidence_sha, args.version_code, args.approve_plan_sha256)
                print(json.dumps({"result": result, "activation": "inactive"}, sort_keys=True))
            elif args.action == "plan-remove":
                plan_value, plan_sha = installer.plan_remove(evidence, evidence_sha)
                print(json.dumps({"plan": plan_value, "approval_sha256": plan_sha}, sort_keys=True))
            elif args.action == "remove":
                result = installer.apply_remove(evidence, evidence_sha, args.approve_plan_sha256)
                print(json.dumps({"result": result, "private_state": "preserved"}, sort_keys=True))
            elif args.action == "recover":
                installer.service_boundary.assert_inactive_and_unregistered()
                result = installer.recover(evidence)
                print(json.dumps({"result": result, "activation": "inactive"}, sort_keys=True))
            elif args.action == "plan-activate":
                plan_value, plan_sha = installer.plan_activate(evidence, evidence_sha)
                print(json.dumps({"plan": plan_value, "approval_sha256": plan_sha}, sort_keys=True))
            elif args.action == "activate":
                result = installer.activate_service(evidence, evidence_sha, args.approve_plan_sha256)
                print(json.dumps({"result": result, "boot_enabled": False}, sort_keys=True))
            elif args.action == "plan-restore-service":
                plan_value, plan_sha = installer.plan_restore_service(evidence, evidence_sha)
                print(json.dumps({"plan": plan_value, "approval_sha256": plan_sha}, sort_keys=True))
            elif args.action == "restore-service":
                result = installer.restore_service(evidence, evidence_sha, args.approve_plan_sha256)
                print(json.dumps({"result": result, "boot_enabled": False}, sort_keys=True))
            elif args.action == "status-service":
                print(json.dumps(installer.service_status(evidence, evidence_sha), sort_keys=True))
            elif args.action == "plan-deactivate":
                plan_value, plan_sha = installer.plan_deactivate(evidence, evidence_sha)
                print(json.dumps({"plan": plan_value, "approval_sha256": plan_sha}, sort_keys=True))
            elif args.action == "deactivate":
                result = installer.deactivate_service(evidence, evidence_sha, args.approve_plan_sha256)
                print(json.dumps({"result": result, "boot_enabled": False}, sort_keys=True))
            elif args.action == "plan-recover-service":
                plan_value, plan_sha = installer.plan_deactivate(evidence, evidence_sha, recovery=True)
                print(json.dumps({"plan": plan_value, "approval_sha256": plan_sha}, sort_keys=True))
            else:
                result = installer.deactivate_service(evidence, evidence_sha,
                                                      args.approve_plan_sha256, recovery=True)
                print(json.dumps({"result": result, "boot_enabled": False}, sort_keys=True))
    except (InstallError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"WebRTC sender install refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
