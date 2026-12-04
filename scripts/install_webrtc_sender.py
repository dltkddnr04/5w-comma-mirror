#!/usr/bin/env python3
"""Plan/apply an inactive WebRTC sender tree under AGNOS /data.

This entry point never registers, enables, or starts a systemd unit. Real
application is deliberately gated on an externally reviewed bundle digest,
target evidence digest, and a separately approved plan digest.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import grp
import hashlib
import json
import os
import platform
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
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
MAX_FILE_BYTES = stager.MAX_BINARY_BYTES
MAX_TOTAL_BYTES = 96 * 1024 * 1024
MAX_SYSTEMCTL_BYTES = 64 * 1024 * 1024
SYSTEMCTL_CANDIDATES = ("/usr/bin/systemctl", "/bin/systemctl")
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
SAFE_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")
ROOT_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0)
NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class InstallError(RuntimeError):
    """Refused or failed an inactive sender installation transaction."""


class SimulatedCrash(BaseException):
    """Test-only hard interruption that bypasses apply's exception rollback."""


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
    """Test-only service probe; it never starts/stops/registers a unit."""

    def __init__(self, active: bool = False, registered: bool = False):
        self.active = active
        self.registered = registered
        self.checks = 0
        self.mutations = 0

    def assert_inactive_and_unregistered(self):
        self.checks += 1
        if self.active or self.registered:
            raise InstallError("sender service is active or registered")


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


class SystemdReadOnlyBoundary:
    """Read-only guard. This class contains no activation or unit-file writes."""

    def __init__(self, systemctl_path: str, systemctl_sha256: str,
                 unit_directory: Path = Path("/etc/systemd/system"), *, path_verifier=None):
        self.unit_directory = Path(unit_directory)
        verifier = path_verifier or _verified_systemctl_path
        self.systemctl = verifier(systemctl_path, systemctl_sha256)

    def assert_inactive_and_unregistered(self):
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
    if evidence["unit_directory"] != "/etc/systemd/system":
        raise InstallError("target systemd unit path is not the reviewed path")
    if (evidence["systemctl_path"] not in SYSTEMCTL_CANDIDATES
            or not isinstance(evidence["systemctl_sha256"], str)
            or not DIGEST.fullmatch(evidence["systemctl_sha256"])):
        raise InstallError("fixed systemctl path and executable digest are required")
    encoder = evidence["h264_encoder"]
    if (not isinstance(encoder, dict) or set(encoder) != {"name", "format", "available", "service_access"}
            or encoder["name"] != "h264_v4l2m2m" or encoder["format"] != "h264"
            or encoder["available"] is not True or encoder["service_access"] is not True):
        raise InstallError("target H.264 V4L2 encoder capability is missing or incompatible")
    return evidence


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
        observed_groups = {group_lookup(gid).gr_name for gid in group_ids(account.pw_name, account.pw_gid)}
    except (KeyError, OSError, AttributeError) as exc:
        raise InstallError("cannot resolve the local comma account and groups") from exc
    if (account.pw_uid != evidence["service_uid"] or account.pw_gid != evidence["service_gid"]
            or primary_group != evidence["primary_group"]
            or observed_groups != set(evidence["service_groups"])):
        raise InstallError("local comma UID/GID/groups differ from reviewed target evidence")


def _load_bundle(stage_root: Path, expected_manifest_sha256: str) -> dict:
    if not isinstance(expected_manifest_sha256, str) or not DIGEST.fullmatch(expected_manifest_sha256):
        raise InstallError("independently reviewed sender-manifest SHA-256 is required")
    if stage_root.is_symlink() or not stage_root.is_dir():
        raise InstallError("sender stage is not a real directory")
    expected_files = set(stager.SOURCES) | {"bin/mirror-integration", stager.MARKER, f"{PRODUCT}.service"}
    expected_dirs = {"bin", "comma", "zoompilot", "private"}
    expected_inventory = expected_files | expected_dirs
    with SafeRoot(stage_root) as source:
        if stat.S_IMODE(os.fstat(source.fd).st_mode) != 0o755:
            raise InstallError("sender stage root mode is invalid")
        manifest_bytes, manifest_info = source.read_file(stager.MANIFEST, stager.MAX_MANIFEST_BYTES)
        if stat.S_IMODE(manifest_info.st_mode) != 0o644 or _sha(manifest_bytes) != expected_manifest_sha256:
            raise InstallError("sender stage manifest digest or mode mismatch")
        manifest = _strict_json(manifest_bytes, "sender manifest")
        if (set(manifest) != {"schema", "product", "classification", "target", "activation_default", "files", "binary_sha256"}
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
        if set(source.listdir("bin")) != {"mirror-integration"}:
            raise InstallError("sender binary directory contains unknown entries")
        if set(source.listdir("comma")) != {"media_contract.py", "media_ipc_v3.py"}:
            raise InstallError("comma source directory contains unknown entries")
        if set(source.listdir("zoompilot")) != {Path(item).name for item in stager.SOURCES if item.startswith("zoompilot/")}:
            raise InstallError("ZoomPilot adapter directory contains unknown entries")
        payload: dict[str, bytes] = {}
        total = 0
        for path in sorted(expected_files):
            data, info = source.read_file(path)
            expected_mode = 0o755 if path == "bin/mirror-integration" else 0o644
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
        entries[path] = {"mode": 0o755 if path == "bin/mirror-integration" else 0o644,
                         "uid": fs.project_uid, "gid": fs.project_gid, "sha256": _sha(data)}
    return entries


class SenderInstaller:
    """Inactive-only transaction logic shared by the real and fake boundaries."""

    def __init__(self, fs: SafeRoot, service_boundary, *, allow_synthetic: bool = False):
        self.fs = fs
        self.service_boundary = service_boundary
        self.allow_synthetic = allow_synthetic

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
        if (set(state) != base_keys or type(state.get("schema")) is not int
                or state.get("schema") != 1 or state.get("product") != PRODUCT):
            raise InstallError("managed sender manifest schema is not recognized")
        for field in ("source_manifest_sha256", "target_evidence_sha256", "approved_plan_sha256"):
            if not isinstance(state[field], str) or not DIGEST.fullmatch(state[field]):
                raise InstallError("managed sender manifest contains an invalid digest")
        if state["target_evidence_sha256"] != _sha(_canonical(evidence)):
            raise InstallError("target evidence changed since this sender tree was installed")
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
        expected_owned = (set(stager.SOURCES) | {"bin/mirror-integration", stager.MARKER,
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
        for directory, expected_names in (("bin", {"mirror-integration"}),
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
        validate_target_evidence(evidence, allow_synthetic=self.allow_synthetic)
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
        validate_target_evidence(evidence, allow_synthetic=self.allow_synthetic)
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
            "schema": 1, "product": PRODUCT, "status": "installed", "activation": "inactive",
            "version_code": version_code, "source_manifest_sha256": bundle["manifest_sha256"],
            "target_evidence_sha256": evidence_sha, "approved_plan_sha256": approved_sha,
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
            mode = 0o755 if path == "bin/mirror-integration" else 0o644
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
                    "schema": 1, "product": PRODUCT, "status": "removed-private-retained",
                    "activation": "inactive", "version_code": current["version_code"],
                    "source_manifest_sha256": current["source_manifest_sha256"],
                    "target_evidence_sha256": evidence_sha, "approved_plan_sha256": plan_sha,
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
        validate_target_evidence(evidence, allow_synthetic=self.allow_synthetic)
        with self.fs.transaction_lock():
            return self._recover_locked(evidence)

    def _recover_locked(self, evidence: dict) -> str:
        validate_target_evidence(evidence, allow_synthetic=self.allow_synthetic)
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
    validate_target_evidence(evidence)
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
    args = parser.parse_args(argv)
    if sys.platform != "linux":
        parser.error("real target operations are supported only on Linux AGNOS")
    if args.action in {"apply", "remove", "recover"} and os.geteuid() != 0:
        parser.error("placement changes require root; this command does not use sudo")
    if Path("/data").is_symlink() or not Path("/data").is_dir():
        parser.error("required AGNOS /data directory is missing or unsafe")
    try:
        evidence, evidence_sha = _read_evidence_cli(args.target_evidence, args.target_evidence_sha256)
        validate_runtime_identity(evidence)
        with SafeRoot(Path("/data"), expected_uid=0, expected_gid=0) as fs:
            boundary = SystemdReadOnlyBoundary(evidence["systemctl_path"], evidence["systemctl_sha256"])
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
            else:
                installer.service_boundary.assert_inactive_and_unregistered()
                result = installer.recover(evidence)
                print(json.dumps({"result": result, "activation": "inactive"}, sort_keys=True))
    except (InstallError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"WebRTC sender install refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
