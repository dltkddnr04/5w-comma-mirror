#!/usr/bin/env python3
"""Collect target facts and prepare tightly-scoped sender evidence.

The default report and inactive-placement mode are read-only. Activation
evidence mode separately runs bounded local Python-import, temporary /data
rename, and read-only V4L2 metadata probes, then requires an owner-reviewed
one-session synthetic encode observation. No mode starts ZoomPilot or systemd.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime
import errno
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import re
import grp
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid


REPORT_SCHEMA = "com.dltkddnr04.webrtc-target-readonly/v1"
INSTALL_SCHEMA_VERSION = 1
MAX_SMALL_FILE = 256 * 1024
MAX_HASH_FILE = 64 * 1024 * 1024
OPENPILOT_COMMIT = "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0"
EXPECTED_ENCODER = {
    "name": "msm-v4l2-helper",
    "device_path": "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1",
    "driver": "msm_vidc_driver",
    "card": "msm_vidc_venc",
    "input_format": "NV12",
    "output_format": "H264",
    "requested_profile": "ConstrainedBaseline",
    "requested_entropy": "CAVLC",
}
INSTALL_FIELDS = (
    "schema_version", "synthetic", "agnos_release", "architecture", "init_system",
    "openpilot_root", "zoompilot_commit", "service_account", "service_uid", "service_gid",
    "primary_group", "service_groups", "python_executable", "python_version", "python_imports",
    "data_mount", "unit_directory", "systemctl_path", "systemctl_sha256", "h264_encoder",
)
PLACEMENT_SCHEMA_VERSION = 2
SUPPORTED_AGNOS_RELEASE = "20.6"
PINNED_ZOOMPILOT_ROOT = "/data/openpilot"
SERVICE_PYTHON = "/usr/local/venv/bin/python"
SENDER_INSTALL_ROOT = "/data/5w-comma-mirror-webrtc"
OPENPILOT_IMPORT_ROOT = PINNED_ZOOMPILOT_ROOT
REQUIRED_IMPORTS = ("openpilot.cereal.messaging", "openpilot.cereal.visionipc",
                    "msgq.visionipc", "zoompilot.feed_dispatcher")
MAX_OBSERVATION_BYTES = 8192
ENCODER_OBSERVATION_SCHEMA = "com.dltkddnr04.webrtc-encoder-observation/v1"
V4L2_DEVICE = EXPECTED_ENCODER["device_path"]
V4L2_CAP_VIDEO_M2M_MPLANE = 0x00004000
V4L2_CAP_STREAMING = 0x04000000
V4L2_CAP_VIDEO_CAPTURE_MPLANE = 0x00001000
V4L2_CAP_VIDEO_OUTPUT_MPLANE = 0x00002000
V4L2_CAP_DEVICE_CAPS = 0x80000000
V4L2_BUF_TYPE_CAPTURE_MPLANE = 9
V4L2_BUF_TYPE_OUTPUT_MPLANE = 10
V4L2_NV12 = int.from_bytes(b"NV12", "little")
V4L2_H264 = int.from_bytes(b"H264", "little")
ION_DEVICE = "/dev/ion"


def _entry(status: str, reason: str, value=None, **details) -> dict:
    if status not in {"measured", "unknown", "missing"}:
        raise ValueError("invalid observation status")
    result = {"status": status, "reason": reason}
    if value is not None:
        result["value"] = value
    if details:
        result["details"] = details
    return result


def _path(root: Path, absolute: str) -> Path:
    return root / absolute.lstrip("/")


def _safe_lstat(root: Path, absolute: str):
    """Stat a fixed path without traversing a symlink in its parent chain."""
    current = root
    path = Path(absolute)
    parts = path.parts[1:] if path.is_absolute() else path.parts
    try:
        for index, component in enumerate(parts):
            current = current / component
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) and index != len(parts) - 1:
                return None
        return info
    except OSError:
        return None


def _read_bounded(root: Path, absolute: str, maximum: int = MAX_SMALL_FILE) -> bytes | None:
    info = _safe_lstat(root, absolute)
    path = _path(root, absolute)
    if (info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_size > maximum or path.is_symlink()):
        return None
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or opened.st_size != info.st_size or opened.st_size > maximum):
            return None
        chunks = []
        remaining = maximum + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 64 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        return data if len(data) == opened.st_size and len(data) <= maximum else None
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _sha256_file(root: Path, absolute: str) -> str | None:
    info = _safe_lstat(root, absolute)
    path = _path(root, absolute)
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_HASH_FILE:
        return None
    digest = hashlib.sha256()
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or opened.st_size != info.st_size or opened.st_size > MAX_HASH_FILE):
            return None
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)
    return digest.hexdigest()


def _read_mountinfo(path: Path) -> bytes | None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_SMALL_FILE:
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or opened.st_size != info.st_size or opened.st_size > MAX_SMALL_FILE):
            return None
        chunks = []
        remaining = MAX_SMALL_FILE + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 64 * 1024))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        return data if len(data) == opened.st_size and len(data) <= MAX_SMALL_FILE else None
    except OSError:
        return None
    finally:
        os.close(fd)


def read_pid1_comm(root: Path = Path("/")) -> bytes | None:
    """Read the fixed procfs command name with a cap, allowing procfs st_size=0.

    Linux procfs pseudo-files can report a zero size while still yielding their
    contents. Keep the same no-follow, inode, file-type, link-count and bounded
    read checks as ordinary metadata files, but do not require size==bytes read.
    """
    path = _path(Path(root), "/proc/1/comm")
    info = _safe_lstat(Path(root), "/proc/1/comm")
    if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096:
        return None
    fd = None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
        opened = os.fstat(fd)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                or opened.st_size > 4096):
            return None
        data = os.read(fd, 4097)
        if len(data) > 4096:
            return None
        return data
    except OSError:
        return None
    finally:
        if fd is not None:
            os.close(fd)


def _strict_json(data: bytes, label: str) -> dict:
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"{label} contains a duplicate field")
            result[key] = value
        return result

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{label} is not valid UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return value


def read_encoder_observation(path: Path) -> dict:
    """Read a small owner-only, reviewed record from a prior parked encode check."""
    path = Path(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_size > MAX_OBSERVATION_BYTES or stat.S_IMODE(info.st_mode) & 0o077
            or info.st_uid != os.geteuid()):
        raise ValueError("encoder observation must be a bounded owner-only regular file")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        opened = os.fstat(fd)
        if ((opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                or opened.st_size != info.st_size or opened.st_size > MAX_OBSERVATION_BYTES):
            raise ValueError("encoder observation changed while opening")
        data = os.read(fd, MAX_OBSERVATION_BYTES + 1)
        if len(data) != opened.st_size or len(data) > MAX_OBSERVATION_BYTES:
            raise ValueError("encoder observation size changed while reading")
    finally:
        os.close(fd)
    return _strict_json(data, "encoder observation")


def _ioctl_code(direction: int, number: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord("V") << 8) | number


VIDIOC_QUERYCAP = _ioctl_code(2, 0, 104)
VIDIOC_ENUM_FMT = _ioctl_code(3, 2, 64)


def _validate_pinned_v4l2_capabilities(driver: str, card: str, capabilities: int) -> None:
    if driver != EXPECTED_ENCODER["driver"] or card != EXPECTED_ENCODER["card"]:
        raise ValueError("pinned V4L2 node has unexpected MSM VIDC identity")
    queues = V4L2_CAP_VIDEO_OUTPUT_MPLANE | V4L2_CAP_VIDEO_CAPTURE_MPLANE
    mplane_encoder = bool(capabilities & V4L2_CAP_VIDEO_M2M_MPLANE) or (
        capabilities & queues) == queues
    if not (capabilities & V4L2_CAP_STREAMING) or not mplane_encoder:
        raise ValueError("pinned V4L2 node lacks streaming multi-planar encoder capability")


def _effective_v4l2_capabilities(capabilities: int, device_caps: int) -> int:
    return device_caps if capabilities & V4L2_CAP_DEVICE_CAPS else capabilities


def probe_v4l2_readonly() -> dict:
    """Open only the pinned node read-only; query caps and bounded format lists."""
    link = Path(V4L2_DEVICE)
    link_info = link.lstat()
    node = link.resolve(strict=True)
    if (not stat.S_ISLNK(link_info.st_mode) or node.parent != Path("/dev")
            or re.fullmatch(r"video[0-9]{1,3}", node.name) is None):
        raise ValueError("pinned V4L2 by-path does not resolve to a fixed /dev/video node")
    node_info = node.stat()
    if not stat.S_ISCHR(node_info.st_mode):
        raise ValueError("pinned V4L2 path is not a character device")
    fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        cap = bytearray(104)
        fcntl.ioctl(fd, VIDIOC_QUERYCAP, cap, True)
        driver = bytes(cap[0:16]).split(b"\0", 1)[0].decode("ascii", "strict")
        card = bytes(cap[16:48]).split(b"\0", 1)[0].decode("ascii", "strict")
        capabilities = _effective_v4l2_capabilities(
            struct.unpack_from("=I", cap, 84)[0], struct.unpack_from("=I", cap, 88)[0])
        _validate_pinned_v4l2_capabilities(driver, card, capabilities)

        formats = {}
        for buffer_type, label in ((V4L2_BUF_TYPE_OUTPUT_MPLANE, "output"),
                                   (V4L2_BUF_TYPE_CAPTURE_MPLANE, "capture")):
            found = set()
            for index in range(64):
                desc = bytearray(64)
                struct.pack_into("=II", desc, 0, index, buffer_type)
                try:
                    fcntl.ioctl(fd, VIDIOC_ENUM_FMT, desc, True)
                except OSError as exc:
                    if exc.errno == errno.EINVAL:
                        break
                    raise
                found.add(struct.unpack_from("=I", desc, 44)[0])
            else:
                raise ValueError("V4L2 format enumeration exceeded the fixed limit")
            formats[label] = found
        if V4L2_NV12 not in formats["output"] or V4L2_H264 not in formats["capture"]:
            raise ValueError("pinned V4L2 node lacks required NV12/H264 multi-planar formats")
        return {"driver": driver, "card": card, "input_format": "NV12", "output_format": "H264",
                "read_only_query_succeeded": True}
    finally:
        os.close(fd)


def probe_ion_device_access() -> None:
    """Require the pinned AGNOS ION node to be safely openable, without allocating.

    AGNOS 20.6 provisions /dev/ion as root:gpu 0660. This is only an early DAC
    and node-identity check; the later native helper's real ION allocation and
    encode remains the capability gate.
    """
    try:
        gpu_gid = grp.getgrnam("gpu").gr_gid
    except KeyError as exc:
        raise ValueError("AGNOS ION preflight: expected gpu group is unavailable") from exc

    try:
        before = os.lstat(ION_DEVICE)
    except FileNotFoundError as exc:
        raise ValueError("AGNOS ION preflight: /dev/ion is missing") from exc
    except OSError as exc:
        raise ValueError("AGNOS ION preflight: cannot inspect /dev/ion") from exc

    def expected_node(info):
        return (stat.S_ISCHR(info.st_mode) and info.st_uid == 0
                and info.st_gid == gpu_gid and stat.S_IMODE(info.st_mode) == 0o660)

    if not stat.S_ISCHR(before.st_mode):
        raise ValueError("AGNOS ION preflight: /dev/ion is not a character device")
    if before.st_uid != 0 or before.st_gid != gpu_gid or stat.S_IMODE(before.st_mode) != 0o660:
        raise ValueError("AGNOS ION preflight: /dev/ion must be owned by root:gpu with mode 0660")

    flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(ION_DEVICE, flags)
    except PermissionError as exc:
        raise ValueError("AGNOS ION preflight: effective O_RDWR access to /dev/ion is denied") from exc
    except OSError as exc:
        raise ValueError("AGNOS ION preflight: /dev/ion cannot be opened O_RDWR") from exc
    try:
        try:
            opened = os.fstat(fd)
        except OSError as exc:
            raise ValueError("AGNOS ION preflight: cannot verify opened /dev/ion") from exc
        identity_before = (before.st_dev, before.st_ino, before.st_rdev)
        identity_opened = (opened.st_dev, opened.st_ino, opened.st_rdev)
        if identity_opened != identity_before or not expected_node(opened):
            raise ValueError("AGNOS ION preflight: /dev/ion changed or has unexpected ownership")
    finally:
        os.close(fd)


def _probe_v4l2_bounded(timeout_seconds: float = 3.0) -> dict:
    """Run kernel ioctls in a child with a fixed deadline and sanitized output."""
    command = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--_internal-v4l2-probe"]
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=timeout_seconds, check=False,
                                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("read-only V4L2 probe failed or exceeded its fixed deadline") from exc
    if result.returncode != 0 or len(result.stdout) > 4096:
        raise ValueError("read-only V4L2 capability query failed")
    value = _strict_json(result.stdout, "V4L2 probe result")
    expected = {"driver", "card", "input_format", "output_format", "read_only_query_succeeded"}
    if (set(value) != expected or value["read_only_query_succeeded"] is not True
            or value["input_format"] != "NV12" or value["output_format"] != "H264"):
        raise ValueError("read-only V4L2 probe returned incomplete results")
    return value


def probe_service_python() -> dict:
    """Check only the service interpreter and required imports, never UI/main()."""
    read_fd, write_fd = os.pipe()
    code = (
        "import importlib, json, os, sys; "
        f"sys.path.insert(0, {SENDER_INSTALL_ROOT!r}); "
        f"sys.path.insert(1, {OPENPILOT_IMPORT_ROOT!r}); "
        f"names={REQUIRED_IMPORTS!r}; "
        "modules=[importlib.import_module(name) for name in names]; "
        "origins={name: module.__file__ for name, module in zip(names, modules)}; "
        f"os.write({write_fd}, json.dumps({{'version': '.'.join(map(str, sys.version_info[:3])), 'imports': names, 'origins': origins}}).encode('ascii'))"
    )
    try:
        try:
            result = subprocess.run(
                [SERVICE_PYTHON, "-E", "-s", "-B", "-c", code], cwd=SENDER_INSTALL_ROOT,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=15, check=False, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                pass_fds=(write_fd,),
            )
        finally:
            os.close(write_fd)
        os.set_blocking(read_fd, False)
        output = os.read(read_fd, 4097)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("service Python probe failed or exceeded its fixed deadline") from exc
    finally:
        os.close(read_fd)
    if result.returncode != 0 or not output or len(output) > 4096:
        raise ValueError("service Python import probe failed")
    value = _strict_json(output, "service Python probe")
    if (set(value) != {"version", "imports", "origins"}
            or not isinstance(value["version"], str)
            or re.fullmatch(r"3\.[0-9]+(?:\.[0-9]+)?", value["version"]) is None
            or value["imports"] != list(REQUIRED_IMPORTS)
            or not isinstance(value["origins"], dict)
            or set(value["origins"]) != set(REQUIRED_IMPORTS)):
        raise ValueError("service Python probe returned incomplete results")
    for name, origin in value["origins"].items():
        expected_root = SENDER_INSTALL_ROOT if name.startswith("zoompilot.") else OPENPILOT_IMPORT_ROOT
        try:
            if (not isinstance(origin, str) or not os.path.isabs(origin)
                    or os.path.commonpath((expected_root, origin)) != expected_root
                    or origin == expected_root):
                raise ValueError("service Python import came from an unexpected checkout")
        except ValueError as exc:
            raise ValueError("service Python import came from an unexpected checkout") from exc
    return value


def probe_data_write_rename(data: Path = Path("/data")) -> bool:
    """Verify /data access with one private, same-directory create/rename/delete."""
    data = Path(data)
    root_info = data.lstat()
    if not stat.S_ISDIR(root_info.st_mode) or data.is_symlink():
        raise ValueError("/data is not a real directory")
    if os.geteuid() == 0:
        raise ValueError("run activation evidence preparation as the comma service account, not root")
    directory = None
    dirfd = None
    try:
        directory = Path(tempfile.mkdtemp(prefix=".5w-comma-evidence-", dir=str(data)))
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700
                or (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid())
                or info.st_dev != root_info.st_dev):
            raise ValueError("private /data probe directory has unexpected ownership or filesystem")
        dirfd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                        | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0))
        fd = os.open("before", os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o600, dir_fd=dirfd)
        try:
            os.write(fd, b"5w-comma-mirror-evidence-probe\n")
            os.fsync(fd)
        finally:
            os.close(fd)
        before = os.stat("before", dir_fd=dirfd, follow_symlinks=False)
        os.rename("before", "after", src_dir_fd=dirfd, dst_dir_fd=dirfd)
        after = os.stat("after", dir_fd=dirfd, follow_symlinks=False)
        if ((before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
                or not stat.S_ISREG(after.st_mode) or stat.S_IMODE(after.st_mode) != 0o600
                or (after.st_uid, after.st_gid) != (os.geteuid(), os.getegid())):
            raise ValueError("/data rename did not preserve the probe file")
        fd = os.open("after", os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0), dir_fd=dirfd)
        try:
            if os.read(fd, 128) != b"5w-comma-mirror-evidence-probe\n":
                raise ValueError("/data probe bytes changed during rename")
        finally:
            os.close(fd)
        return True
    except OSError as exc:
        raise ValueError("/data private write/rename probe failed") from exc
    finally:
        if dirfd is not None:
            try:
                for name in ("before", "after"):
                    try:
                        os.unlink(name, dir_fd=dirfd)
                    except FileNotFoundError:
                        pass
            finally:
                os.close(dirfd)
        if directory is not None:
            try:
                directory.rmdir()
            except OSError:
                # Refuse to hide a probe cleanup problem; the caller gets no evidence.
                raise ValueError("/data probe cleanup failed; inspect its private temporary directory")


def _validate_encoder_observation(observation: dict, target: dict) -> None:
    keys = {"schema", "operator_reviewed", "observed_at_utc", "method", "target", "encoder"}
    if not isinstance(observation, dict) or set(observation) != keys or observation.get("schema") != ENCODER_OBSERVATION_SCHEMA:
        raise ValueError("encoder observation schema is incomplete or has unknown fields")
    if observation.get("operator_reviewed") is not True:
        raise ValueError("encoder observation must be explicitly operator-reviewed")
    if observation.get("method") != "parked-synthetic-frame-one-session":
        raise ValueError("encoder observation method is not the bounded synthetic one-session procedure")
    observed_at = observation.get("observed_at_utc")
    if (not isinstance(observed_at, str) or len(observed_at) > 32
            or not observed_at.endswith("Z")):
        raise ValueError("encoder observation requires a UTC observation time")
    try:
        parsed_time = datetime.datetime.fromisoformat(observed_at[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError("encoder observation time is malformed") from exc
    if parsed_time.utcoffset() != datetime.timedelta(0):
        raise ValueError("encoder observation time must be UTC")
    target_keys = {"agnos_release", "architecture", "openpilot_root", "zoompilot_commit",
                   "service_uid", "service_gid"}
    if (not isinstance(observation["target"], dict) or set(observation["target"]) != target_keys
            or observation["target"] != target):
        raise ValueError("encoder observation is not bound to the collected target identity")
    encoder_keys = {"driver", "card", "input_format", "output_format", "sps_profile",
                    "entropy", "one_session_output_verified"}
    encoder = observation["encoder"]
    if not isinstance(encoder, dict) or set(encoder) != encoder_keys:
        raise ValueError("encoder observation must omit unmeasured session-capacity claims")
    if (encoder["driver"] != EXPECTED_ENCODER["driver"]
            or encoder["card"] != EXPECTED_ENCODER["card"]
            or encoder["input_format"] != "NV12" or encoder["output_format"] != "H264"
            or encoder["sps_profile"] != "ConstrainedBaseline" or encoder["entropy"] != "CAVLC"
            or encoder["one_session_output_verified"] is not True):
        raise ValueError("encoder observation does not prove one compliant synthetic output session")


def prepare_activation_evidence(report: dict, reviewed_agnos_release: str, observation: dict,
                                *, runtime: dict, data_write_rename: bool,
                                v4l2: dict) -> dict:
    """Assemble the existing strict v1 activation schema from measured probes."""
    if reviewed_agnos_release != SUPPORTED_AGNOS_RELEASE:
        raise ValueError("operator-reviewed AGNOS release must be exactly 20.6")
    if report.get("report_kind") != "diagnostic-not-install-evidence":
        raise ValueError("expected the collector's read-only diagnostic report")
    if report.get("synthetic_root") not in (True, False):
        raise ValueError("collector report does not identify whether the root is synthetic")
    fields = report.get("installer_fields", {})

    def measured(name):
        item = fields.get(name)
        if not isinstance(item, dict) or item.get("status") != "measured" or "value" not in item:
            raise ValueError(f"required target fact is not measured: {name}")
        return item["value"]

    architecture = measured("architecture")
    if architecture not in {"aarch64", "arm64"}:
        raise ValueError("activation requires observed ARM64 architecture")
    account, uid, gid = measured("service_account"), measured("service_uid"), measured("service_gid")
    if account != "comma" or type(uid) is not int or type(gid) is not int:
        raise ValueError("local comma identity is incomplete")
    if runtime.get("effective_uid") != uid or runtime.get("effective_gid") != gid:
        raise ValueError("run evidence preparation as the observed comma service account")
    if (not isinstance(runtime.get("service_groups"), list) or not runtime["service_groups"]
            or any(not isinstance(value, str) or not value for value in runtime["service_groups"])):
        raise ValueError("effective service groups were not measured")
    if measured("init_system") != "systemd" or measured("openpilot_root") != PINNED_ZOOMPILOT_ROOT:
        raise ValueError("target init manager or ZoomPilot path is incompatible")
    commit = measured("zoompilot_commit")
    if commit != OPENPILOT_COMMIT:
        raise ValueError("ZoomPilot checkout does not match the pinned sender revision")
    if measured("unit_directory") != "/run/systemd/system":
        raise ValueError("systemd runtime unit directory is not available")

    systemctl = measured("systemctl_path")
    systemctl_sha = measured("systemctl_sha256")
    systemctl_meta = fields["systemctl_path"].get("details", {})
    if (systemctl not in {"/usr/bin/systemctl", "/bin/systemctl"}
            or not re.fullmatch(r"[0-9a-f]{64}", systemctl_sha)
            or systemctl_meta.get("uid") != 0 or systemctl_meta.get("gid") != 0
            or systemctl_meta.get("mode", 0) & 0o022):
        raise ValueError("systemctl must be a measured fixed root-owned non-writable executable")

    mount = fields.get("data_mount", {})
    mount_value = mount.get("value") if mount.get("status") == "unknown" else None
    if (not isinstance(mount_value, dict) or mount_value.get("path") != "/data"
            or not isinstance(mount_value.get("filesystem"), str) or not mount_value["filesystem"]
            or mount.get("details", {}).get("mount_flag_suggests_rw") is not True
            or data_write_rename is not True):
        raise ValueError("/data requires observed writable mount metadata and a successful private rename probe")

    python_version, imports = runtime.get("python_version"), runtime.get("python_imports")
    if (not isinstance(python_version, str)
            or re.fullmatch(r"3\.[0-9]+(?:\.[0-9]+)?", python_version) is None
            or imports != list(REQUIRED_IMPORTS)):
        raise ValueError("service Python version or import probes are incomplete")
    if (v4l2.get("driver") != EXPECTED_ENCODER["driver"]
            or v4l2.get("card") != EXPECTED_ENCODER["card"]
            or v4l2.get("input_format") != "NV12" or v4l2.get("output_format") != "H264"
            or v4l2.get("read_only_query_succeeded") is not True):
        raise ValueError("comma-account read-only V4L2 capability/format probe did not match")

    target = {"agnos_release": reviewed_agnos_release, "architecture": "aarch64",
              "openpilot_root": PINNED_ZOOMPILOT_ROOT, "zoompilot_commit": commit,
              "service_uid": uid, "service_gid": gid}
    _validate_encoder_observation(observation, target)
    encoder = {**EXPECTED_ENCODER, "available": True, "service_access": True, "max_sessions": 1}
    return {
        "schema_version": INSTALL_SCHEMA_VERSION, "synthetic": report["synthetic_root"],
        "agnos_release": reviewed_agnos_release, "architecture": "aarch64",
        "init_system": "systemd", "openpilot_root": PINNED_ZOOMPILOT_ROOT,
        "zoompilot_commit": commit, "service_account": account, "service_uid": uid,
        "service_gid": gid, "primary_group": measured("primary_group"),
        "service_groups": sorted(set(runtime["service_groups"])),
        "python_executable": SERVICE_PYTHON, "python_version": python_version,
        "python_imports": list(REQUIRED_IMPORTS),
        "data_mount": {"path": "/data", "filesystem": mount_value["filesystem"],
                       "writable": True, "atomic_rename": True},
        "unit_directory": "/run/systemd/system", "systemctl_path": systemctl,
        "systemctl_sha256": systemctl_sha, "h264_encoder": encoder,
    }


def _staged_probe_base(data: Path, sender_root: Path, uid: int, gid: int) -> Path:
    """Use the installer-owned root tree and its service-owned private directory."""
    private = sender_root / "private"
    expected = ((data, 0, 0, None), (sender_root, 0, 0, 0o755),
                (private, uid, gid, 0o700))
    device = data.lstat().st_dev
    for path, owner, group, mode in expected:
        info = path.lstat()
        actual_mode = stat.S_IMODE(info.st_mode)
        if (not stat.S_ISDIR(info.st_mode) or info.st_dev != device
                or (info.st_uid, info.st_gid) != (owner, group)
                or (actual_mode & 0o022 if mode is None else actual_mode != mode)):
            raise ValueError("inactive sender payload must be safely staged on /data before activation evidence preparation")
    return private


def _live_activation_probes(report: dict) -> dict:
    fields = report["installer_fields"]
    uid, gid = fields["service_uid"].get("value"), fields["service_gid"].get("value")
    if os.geteuid() != uid or os.getegid() != gid:
        raise ValueError("run activation evidence preparation as the comma service account")
    private = _staged_probe_base(Path("/data"), Path(SENDER_INSTALL_ROOT), uid, gid)
    try:
        groups = sorted({grp.getgrgid(value).gr_name for value in {*os.getgroups(), gid}})
    except KeyError as exc:
        raise ValueError("effective service group IDs could not be resolved locally") from exc
    if fields["primary_group"].get("value") not in groups:
        raise ValueError("effective supplementary group probe omitted the primary service group")
    python = probe_service_python()
    data_ok = probe_data_write_rename(private)
    v4l2 = _probe_v4l2_bounded()
    return {"effective_uid": os.geteuid(), "effective_gid": os.getegid(),
            "service_groups": groups, "python_version": python["version"],
            "python_imports": python["imports"], "data_write_rename": data_ok, "v4l2": v4l2}


def _internal_v4l2_probe_main(probe=None) -> int:
    """Private child entry point used to bound potentially stuck kernel ioctls."""
    try:
        sys.stdout.write(json.dumps((probe or probe_v4l2_readonly)(), sort_keys=True, separators=(",", ":")) + "\n")
        return 0
    except (OSError, ValueError) as exc:
        print(f"V4L2 read-only probe refused: {exc}", file=sys.stderr)
        return 1


def _load_native_probe_api(stage: Path):
    """Resolve the native adapter from the already verified bundled payload."""
    path = str(stage)
    sys.path.insert(0, path)
    try:
        from zoompilot import native_v4l2_backend
        from comma.media_contract import PRIMARY
        return native_v4l2_backend, PRIMARY
    finally:
        sys.path.remove(path)


@contextmanager
def _local_probe_guard(helper: Path):
    """Fence another project probe or currently registered Sender on this target."""
    fd = os.open(helper, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_CLOEXEC", 0))
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("another local encoder probe is running") from exc
        for path in (Path("/run/systemd/system/5w-comma-mirror-webrtc.service"),
                     Path(SENDER_INSTALL_ROOT) / "private" / "approved"):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise ValueError("Sender is registered or approved; stop it before one-session proof")
        yield
    finally:
        os.close(fd)


def run_single_synthetic_encoder_session(bundle_manifest_sha256: str, *,
                                         reviewed_agnos_release: str,
                                         confirm_parked: bool,
                                         confirm_no_other_encoder_session: bool) -> dict:
    """Run a bounded synthetic UI sequence through one native helper session.

    This function never starts the sender, ZoomPilot, systemd, a camera source,
    or a network listener. The caller must explicitly attest the parked state
    and absence of another encoder session. Its returned observation is always
    unreviewed and cannot authorize installation until a human reviews it.
    """
    if not confirm_parked or not confirm_no_other_encoder_session:
        raise ValueError("explicit parked and single-encoder-session confirmations are required")
    if reviewed_agnos_release != SUPPORTED_AGNOS_RELEASE:
        raise ValueError("operator-reviewed AGNOS release must be exactly 20.6")
    if platform.system() != "Linux" or platform.machine().lower() not in {"aarch64", "arm64"}:
        raise ValueError("one-session target probe requires Linux/aarch64")
    report = collect()
    fields = report["installer_fields"]
    def measured(name):
        item = fields.get(name, {})
        if item.get("status") != "measured" or "value" not in item:
            raise ValueError(f"target identity is not measured for one-session observation: {name}")
        return item["value"]
    if (measured("architecture") not in {"aarch64", "arm64"}
            or measured("init_system") != "systemd"
            or measured("openpilot_root") != PINNED_ZOOMPILOT_ROOT
            or measured("zoompilot_commit") != OPENPILOT_COMMIT
            or measured("service_account") != "comma"
            or measured("unit_directory") != "/run/systemd/system"):
        raise ValueError("target is not the pinned comma/AGNOS sender environment")
    if os.geteuid() != measured("service_uid") or os.getegid() != measured("service_gid"):
        raise ValueError("one-session probe must run as the measured comma service account")
    probe_ion_device_access()
    probes = _live_activation_probes(report)
    if (probes["v4l2"].get("driver") != EXPECTED_ENCODER["driver"]
            or probes["v4l2"].get("card") != EXPECTED_ENCODER["card"]
            or probes["v4l2"].get("input_format") != "NV12"
            or probes["v4l2"].get("output_format") != "H264"):
        raise ValueError("read-only V4L2 preflight does not match the pinned encoder")
    repository = Path(__file__).resolve().parents[1]
    if str(repository) not in sys.path:
        sys.path.insert(0, str(repository))
    from scripts import stage_webrtc_sender as stager
    from scripts import verify_webrtc_sender_bundle as verifier

    verifier.verify(repository, bundle_manifest_sha256)
    stage = repository / "payload" / stager.NAME
    native, primary = _load_native_probe_api(stage)
    stage_helper = stage / stager.ENCODER_PATH
    installed_helper = Path(SENDER_INSTALL_ROOT) / stager.ENCODER_PATH
    stager.validate_encoder_binary(stage_helper)
    helper = native.validate_helper_runtime(installed_helper)
    expected_helper = _sha256_file(Path("/"), str(stage_helper))
    if expected_helper is None or _sha256_file(Path("/"), str(installed_helper)) != expected_helper:
        raise ValueError("installed native helper differs from the verified package")

    # A compact color-bar frame has no camera, DM, or vehicle data. It uses the
    # real UI resolution and the fixed primary profile expected by the receiver.
    width, height = 536, 240
    rgba = bytearray(width * height * 4)
    colors = ((220, 32, 32, 255), (32, 180, 64, 255), (32, 64, 220, 255),
              (220, 180, 32, 255))
    band = width // len(colors)
    for y in range(height):
        for x in range(width):
            offset = (y * width + x) * 4
            rgba[offset:offset + 4] = bytes(colors[min(x // band, len(colors) - 1)])
    epoch = "probe-" + uuid.uuid4().hex
    captured_by_sequence = {}
    cmri_records = []
    # Qualcomm may deliver CODECCONFIG on one input and the first IDR on the
    # next. A tiny 20 Hz sequence lets the persistent session reach that IDR
    # without falsely treating a config-only output as a completed proof.
    first_capture_ns = time.monotonic_ns()
    for sequence in range(1, 4):
        captured_at_ns = first_capture_ns + (sequence - 1) * 50_000_000
        captured_by_sequence[sequence] = captured_at_ns
        frame = native._InputFrame(bytes(rgba), "rgba", width, height, width * 4, 0,
                            sequence, captured_at_ns, epoch)
        cmri_records.append(native._encode_input(frame, primary))
    cmri = b"".join(cmri_records)
    command = [
        str(helper), "--device", V4L2_DEVICE, "--feed", "ui", "--profile", "primary",
        "--fps", "20", "--format", "rgba", "--width", str(width), "--height", str(height),
        "--stride", str(width * 4), "--uv-offset", "0", "--output-width", str(width),
        "--output-height", str(height), "--bitrate", str(native.target_bitrate_bps(width, height, 20)),
    ]
    try:
        with _local_probe_guard(helper):
            result = subprocess.run(command, input=cmri, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, timeout=8, check=False,
                                    env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
    except subprocess.TimeoutExpired as exc:
        raise ValueError("one-session synthetic encode exceeded its eight-second deadline") from exc
    except OSError as exc:
        raise ValueError("verified native helper could not be started") from exc
    if result.returncode != 0:
        raise ValueError("native encoder rejected the synthetic one-session probe")
    if len(result.stdout) > 3_600_000:
        raise ValueError("native one-session output exceeded its fixed byte bound")
    events = []
    stream = io.BytesIO(result.stdout)
    try:
        while stream.tell() < len(result.stdout):
            events.append(native._decode_output(stream, (width, height)))
            if len(events) > 4:
                raise ValueError("native helper emitted more records than the three-frame probe permits")
    except (EOFError, native.NativeV4L2Error) as exc:
        raise ValueError("native helper output failed CMRO/SPS/access-unit validation") from exc
    kinds = [event.kind for event in events]
    configs = [index for index, event in enumerate(events) if event.kind == "config"]
    idrs = [index for index, event in enumerate(events) if event.kind == "idr"]
    if (not events or len(configs) != 1 or not idrs or configs[0] > idrs[0]
            or any(kind == "p" for kind in kinds[:idrs[0]])):
        raise ValueError("native helper did not return SPS/PPS followed by a complete IDR")
    picture_sequences = [event.sequence for event in events if event.kind != "config"]
    if picture_sequences != sorted(set(picture_sequences)):
        raise ValueError("native helper returned duplicate or reordered synthetic pictures")
    for event in events:
        if (event.epoch != epoch or event.sequence not in captured_by_sequence
                or event.captured_at_ns != captured_by_sequence[event.sequence]):
            raise ValueError("native helper output metadata does not match the synthetic input sequence")

    observation = {
        "schema": ENCODER_OBSERVATION_SCHEMA,
        "operator_reviewed": False,
        "observed_at_utc": datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "method": "parked-synthetic-frame-one-session",
        "target": {"agnos_release": reviewed_agnos_release,
                   "architecture": "aarch64",
                   "openpilot_root": PINNED_ZOOMPILOT_ROOT,
                   "zoompilot_commit": measured("zoompilot_commit"),
                   "service_uid": measured("service_uid"),
                   "service_gid": measured("service_gid")},
        "encoder": {"driver": EXPECTED_ENCODER["driver"],
                    "card": EXPECTED_ENCODER["card"],
                    "input_format": "NV12", "output_format": "H264",
                    "sps_profile": "ConstrainedBaseline", "entropy": "CAVLC",
                    "one_session_output_verified": True},
    }
    return observation


def _field_path(root: Path, absolute: str, label: str, *, expect_directory=False) -> dict:
    info = _safe_lstat(root, absolute)
    if info is None:
        return _entry("missing", f"{label} was not found in the inspected filesystem root")
    kind_ok = stat.S_ISDIR(info.st_mode) if expect_directory else True
    if not kind_ok:
        return _entry("missing", f"{label} exists but is not a directory")
    return _entry("measured", f"read-only path metadata observed for {label}", absolute,
                  mode=stat.S_IMODE(info.st_mode), uid=info.st_uid, gid=info.st_gid,
                  kind="directory" if stat.S_ISDIR(info.st_mode) else
                       "regular" if stat.S_ISREG(info.st_mode) else
                       "symlink" if stat.S_ISLNK(info.st_mode) else "special")


def _parse_os_release(data: bytes | None) -> dict:
    if data is None:
        return {}
    parsed = {}
    for raw_line in data.decode("utf-8", "replace").splitlines():
        if "=" not in raw_line or raw_line.startswith("#"):
            continue
        key, value = raw_line.split("=", 1)
        if key in {"ID", "VERSION_ID", "VERSION", "NAME"}:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            parsed[key] = value[:128]
    return parsed


def _passwd_records(data: bytes | None) -> dict:
    records = {}
    if data is None:
        return records
    for line in data.decode("utf-8", "replace").splitlines():
        parts = line.split(":")
        if len(parts) >= 7 and parts[0] and parts[2].isdigit() and parts[3].isdigit():
            records[parts[0]] = {"uid": int(parts[2]), "gid": int(parts[3])}
    return records


def _group_records(data: bytes | None) -> list[dict]:
    records = []
    if data is None:
        return records
    for line in data.decode("utf-8", "replace").splitlines():
        parts = line.split(":")
        if len(parts) == 4 and parts[0] and parts[2].isdigit():
            records.append({"name": parts[0], "gid": int(parts[2]),
                            "members": {member for member in parts[3].split(",") if member}})
    return records


def _account_fields(root: Path) -> dict:
    passwd = _passwd_records(_read_bounded(root, "/etc/passwd"))
    groups = _group_records(_read_bounded(root, "/etc/group"))
    account = passwd.get("comma")
    if account is None:
        return {
            "service_account": _entry("missing", "local /etc/passwd has no comma entry"),
            "service_uid": _entry("missing", "comma UID cannot be read from local /etc/passwd"),
            "service_gid": _entry("missing", "comma GID cannot be read from local /etc/passwd"),
            "primary_group": _entry("missing", "primary group cannot be resolved from local /etc/group"),
            "service_groups": _entry("unknown", "effective supplementary groups require local runtime identity resolution"),
        }
    primary = next((item for item in groups if item["gid"] == account["gid"]), None)
    names = sorted({item["name"] for item in groups
                    if item["gid"] == account["gid"] or "comma" in item["members"]})
    fields = {
        "service_account": _entry("measured", "account entry read from local /etc/passwd", "comma"),
        "service_uid": _entry("measured", "UID read from local /etc/passwd", account["uid"]),
        "service_gid": _entry("measured", "primary GID read from local /etc/passwd", account["gid"]),
        "primary_group": (_entry("measured", "primary group name read from local /etc/group", primary["name"])
                          if primary else _entry("missing", "primary GID has no local /etc/group entry")),
        "service_groups": _entry("unknown", "local group-file memberships do not prove effective service groups",
                                  configured_group_names=names),
    }
    return fields


def _git_commit(root: Path, checkout: str) -> str | None:
    checkout_path = _path(root, checkout)
    marker = checkout_path / ".git"
    try:
        marker_info = marker.lstat()
    except OSError:
        return None
    if stat.S_ISDIR(marker_info.st_mode):
        git_dir = marker
    elif stat.S_ISREG(marker_info.st_mode):
        data = _read_bounded(root, checkout + "/.git", 4096)
        if data is None:
            return None
        line = data.decode("ascii", "ignore").strip()
        if not line.startswith("gitdir: "):
            return None
        candidate = Path(line[8:])
        git_dir = candidate if candidate.is_absolute() else marker.parent / candidate
        try:
            git_dir = git_dir.resolve(strict=True)
            git_dir.relative_to(root.resolve(strict=True))
        except (OSError, ValueError):
            return None
    else:
        return None
    head = _read_bounded(root, str(git_dir.relative_to(root) / "HEAD"), 4096)
    if head is None:
        return None
    value = head.decode("ascii", "ignore").strip()
    if re.fullmatch(r"[0-9a-f]{40,64}", value):
        return value
    if not value.startswith("ref: "):
        return None
    ref = value[5:]
    if not ref.startswith("refs/") or ".." in Path(ref).parts:
        return None
    relative_git = git_dir.relative_to(root)
    ref_data = _read_bounded(root, str(relative_git / ref), 4096)
    if ref_data:
        commit = ref_data.decode("ascii", "ignore").strip()
        if re.fullmatch(r"[0-9a-f]{40,64}", commit):
            return commit
    packed = _read_bounded(root, str(relative_git / "packed-refs"), MAX_SMALL_FILE)
    if packed:
        for line in packed.decode("ascii", "ignore").splitlines():
            parts = line.split(" ", 1)
            if len(parts) == 2 and parts[1] == ref and re.fullmatch(r"[0-9a-f]{40,64}", parts[0]):
                return parts[0]
    return None


def _mount_record(data: bytes | None, mountpoint: str) -> dict | None:
    if data is None:
        return None
    matches = []
    for line in data.decode("utf-8", "replace").splitlines():
        before, separator, after = line.partition(" - ")
        left = before.split()
        right = after.split()
        if not separator or len(left) < 6 or len(right) < 3:
            continue
        candidate = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), left[4])
        if mountpoint == candidate or mountpoint.startswith(candidate.rstrip("/") + "/"):
            matches.append((len(candidate), {"mountpoint": candidate, "mount_options": left[5].split(","),
                                             "filesystem": right[0]}))
    return max(matches, default=(0, None), key=lambda item: item[0])[1]


def _import_path_presence(root: Path) -> dict:
    candidates = {
        "openpilot.cereal.messaging": ("/data/openpilot/openpilot/cereal/messaging.py",
                                       "/data/openpilot/openpilot/cereal/messaging.so",
                                       "/data/openpilot/openpilot/cereal/messaging/__init__.py"),
        "openpilot.cereal.visionipc": ("/data/openpilot/openpilot/cereal/visionipc.py",
                                       "/data/openpilot/openpilot/cereal/visionipc.so",
                                       "/data/openpilot/openpilot/cereal/visionipc/__init__.py"),
        "msgq.visionipc": ("/data/openpilot/msgq/visionipc.py", "/data/openpilot/msgq/visionipc.so",
                           "/data/openpilot/msgq/visionipc/__init__.py"),
    }
    result = {}
    for module, paths in candidates.items():
        present = []
        for path in paths:
            info = _safe_lstat(root, path)
            if info is not None and (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
                present.append(path)
        result[module] = present
    return result


def collect(root: Path = Path("/"), mountinfo_path: Path = Path("/proc/self/mountinfo")) -> dict:
    """Observe only bounded local metadata under root; never mutates the target."""
    root = Path(root)
    info = root.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("inspection root must be a real directory")
    root = root.resolve(strict=True)
    fields = {name: _entry("unknown", "field has not been observed") for name in INSTALL_FIELDS}
    fields["schema_version"] = _entry("measured", "installer contract version read from checked-in code", INSTALL_SCHEMA_VERSION)
    fields["synthetic"] = _entry("unknown", "this report is not an installer evidence object or target attestation")

    release = _parse_os_release(_read_bounded(root, "/etc/os-release"))
    fields["agnos_release"] = _entry(
        "unknown", "generic /etc/os-release values do not independently identify the AGNOS build")

    machine = platform.machine()
    fields["architecture"] = (
        _entry("measured", "native architecture of the running system when inspecting its own root", machine)
        if root == Path("/") and machine
        else _entry("unknown", "collector machine does not prove a separate inspected root's architecture"))
    systemd_runtime = _field_path(root, "/run/systemd/system", "systemd runtime directory", expect_directory=True)
    pid1_comm = read_pid1_comm(root)
    if pid1_comm is not None and pid1_comm == b"systemd\n":
        fields["init_system"] = _entry("measured", "PID 1 command name read from /proc/1/comm", "systemd")
    else:
        fields["init_system"] = _entry(
            "unknown", "PID 1 could not be confirmed as systemd from /proc/1/comm",
            systemd_runtime_directory=systemd_runtime)
    fields.update(_account_fields(root))

    op_path = _field_path(root, "/data/openpilot", "pinned ZoomPilot checkout", expect_directory=True)
    fields["openpilot_root"] = op_path
    commit = _git_commit(root, "/data/openpilot") if op_path["status"] == "measured" else None
    fields["zoompilot_commit"] = (_entry("measured", "commit ID read from local Git HEAD/ref files only", commit)
                                    if commit else _entry("unknown", "checkout commit could not be read without executing Git"))

    python_path = _field_path(root, "/usr/local/venv/bin/python", "pinned service Python executable")
    fields["python_executable"] = _entry(
        "unknown", "collector did not prove this path is the service runtime interpreter",
        fixed_path_metadata=python_path)
    fields["python_version"] = _entry(
        "unknown", "service interpreter version requires running the pinned venv interpreter")
    presence = _import_path_presence(root)
    present_modules = sorted(name for name, paths in presence.items() if paths)
    fields["python_imports"] = _entry(
        "unknown", "static module path candidates do not prove importability; no package was imported",
        path_presence_candidates=presence, candidate_names_present=present_modules)

    mount_bytes = _read_mountinfo(Path(mountinfo_path))
    mount = _mount_record(mount_bytes, "/data")
    if mount:
        writable = "ro" not in mount["mount_options"]
        fields["data_mount"] = _entry(
            "unknown", "mount flags are metadata only; writable permission and same-filesystem rename were not probed",
            {"path": "/data", "filesystem": mount["filesystem"],
             "writable": "unknown", "atomic_rename": "unknown"},
            mountpoint=mount["mountpoint"], mount_flag_suggests_rw=writable)
    else:
        fields["data_mount"] = _entry("unknown", "effective /data mount could not be identified from mountinfo",
                                      {"path": "/data", "filesystem": "unknown",
                                       "writable": "unknown", "atomic_rename": "unknown"})

    fields["unit_directory"] = _field_path(root, "/run/systemd/system", "systemd runtime unit directory", expect_directory=True)
    systemctl = None
    for candidate in ("/usr/bin/systemctl", "/bin/systemctl"):
        entry = _field_path(root, candidate, "fixed systemctl candidate")
        if entry["status"] == "measured":
            digest = _sha256_file(root, candidate)
            if digest:
                systemctl = (candidate, digest, entry)
                break
    if systemctl:
        fields["systemctl_path"] = systemctl[2]
        fields["systemctl_sha256"] = _entry("measured", "bounded SHA-256 of fixed systemctl candidate", systemctl[1])
    else:
        fields["systemctl_path"] = _entry("missing", "neither fixed systemctl candidate was readable")
        fields["systemctl_sha256"] = _entry("unknown", "no systemctl executable was read or executed")

    encoder_path = EXPECTED_ENCODER["device_path"]
    node_info = _safe_lstat(root, encoder_path)
    encoder_fields = {}
    for name, expected in EXPECTED_ENCODER.items():
        if name == "device_path" and node_info is not None:
            encoder_fields[name] = _entry("measured", "symlink/device-node metadata only; device was not opened", expected,
                                          kind="symlink" if stat.S_ISLNK(node_info.st_mode) else "special",
                                          mode=stat.S_IMODE(node_info.st_mode))
        elif name == "device_path":
            encoder_fields[name] = _entry("missing", "expected Qualcomm node path was not present by metadata")
        else:
            encoder_fields[name] = _entry("unknown", "requires approved V4L QUERYCAP/format/control observation", expected)
    for name in ("available", "service_access", "max_sessions"):
        encoder_fields[name] = _entry("unknown", "requires an explicitly approved parked hardware check")
    fields["h264_encoder"] = _entry(
        "unknown", "no V4L device was opened; profile, format, access, and session capacity are unmeasured",
        encoder_fields)

    measured = sorted(name for name, item in fields.items() if item["status"] == "measured")
    missing = sorted(name for name, item in fields.items() if item["status"] == "missing")
    unknown = sorted(name for name, item in fields.items() if item["status"] == "unknown")
    return {
        "report_schema": REPORT_SCHEMA,
        "report_kind": "diagnostic-not-install-evidence",
        "installer_evidence_eligible": False,
        "synthetic_root": str(root) != "/",
        "target_install_schema_version": INSTALL_SCHEMA_VERSION,
        "installer_fields": fields,
        "summary": {"measured": measured, "missing": missing, "unknown": unknown},
        "host_diagnostics": {
            "os_release_id": release.get("ID"),
            "os_release_version": release.get("VERSION_ID") or release.get("VERSION"),
            "collector_machine": machine,
            "collector_python_executable": sys.executable,
            "collector_python_version": ".".join(str(part) for part in sys.version_info[:3]),
        },
        "safety": {
            "stdout_only": True, "target_files_written": False, "network_used": False,
            "subprocesses_executed": False, "systemctl_executed": False,
            "zoompilot_imported_or_executed": False, "v4l_device_opened_or_streamed": False,
            "config_key_or_media_read": False, "mount_writability_tested": False,
            "atomic_rename_tested": False,
        },
        "next_approved_checks": [
            "After inactive placement and independent bundle review, the bundled one-session probe can check a synthetic UI frame while explicitly parked.",
            "The probe requires the operator to attest no other encoder session is active; successful open does not prove recorder coexistence.",
            "Review the unreviewed one-session observation before using prepare-activation-evidence; this diagnostic report is never accepted by the installer.",
        ],
    }


def prepare_inactive_placement_evidence(report: dict, reviewed_agnos_release: str) -> dict:
    """Create narrowly-scoped placement evidence; it never grants video admission.

    The AGNOS release is a deliberate operator attestation because the generic
    Ubuntu os-release file does not identify the AGNOS build. Every other value
    must be measured by this local read-only collector.
    """
    if reviewed_agnos_release != SUPPORTED_AGNOS_RELEASE:
        raise ValueError("operator-reviewed AGNOS release must be exactly 20.6")
    if report.get("report_kind") != "diagnostic-not-install-evidence":
        raise ValueError("expected the collector's read-only diagnostic report")
    synthetic = report.get("synthetic_root") is True
    if report.get("synthetic_root") not in (True, False):
        raise ValueError("collector report does not identify whether its root is synthetic")
    fields = report.get("installer_fields", {})

    def measured(name):
        item = fields.get(name)
        if not isinstance(item, dict) or item.get("status") != "measured" or "value" not in item:
            raise ValueError(f"required placement fact is not measured: {name}")
        return item["value"]

    architecture = measured("architecture")
    if architecture not in {"aarch64", "arm64"}:
        raise ValueError("inactive sender placement requires observed ARM64 architecture")
    if measured("init_system") != "systemd":
        raise ValueError("inactive sender placement requires PID 1 to be observed as systemd")
    if measured("openpilot_root") != PINNED_ZOOMPILOT_ROOT:
        raise ValueError("the pinned ZoomPilot path is not present")
    commit = measured("zoompilot_commit")
    if commit != OPENPILOT_COMMIT:
        raise ValueError("ZoomPilot checkout does not match the pinned sender revision")
    account = measured("service_account")
    uid, gid = measured("service_uid"), measured("service_gid")
    group = measured("primary_group")
    systemctl_path, systemctl_sha = measured("systemctl_path"), measured("systemctl_sha256")
    unit_dir = fields.get("unit_directory", {})
    unit_dir_value = unit_dir.get("value") if unit_dir.get("status") == "measured" else None
    if unit_dir_value != "/run/systemd/system":
        raise ValueError("the reviewed systemd runtime unit path is unavailable")
    if account != "comma" or type(uid) is not int or uid <= 0 or type(gid) is not int or gid <= 0:
        raise ValueError("local comma account identity is incomplete")
    if not isinstance(group, str) or not group or not re.fullmatch(r"/[a-z0-9/_-]+", systemctl_path):
        raise ValueError("local comma primary group or fixed systemctl path is invalid")
    if not re.fullmatch(r"[0-9a-f]{64}", systemctl_sha or ""):
        raise ValueError("fixed systemctl digest is unavailable")
    return {
        "schema_version": PLACEMENT_SCHEMA_VERSION,
        "evidence_scope": "inactive-placement-only",
        "synthetic": synthetic,
        "agnos_release": reviewed_agnos_release,
        "agnos_release_source": "operator-reviewed target identification",
        "architecture": "aarch64",
        "init_system": "systemd",
        "openpilot_root": PINNED_ZOOMPILOT_ROOT,
        "zoompilot_commit": commit,
        "service_account": account,
        "service_uid": uid,
        "service_gid": gid,
        "primary_group": group,
        "unit_directory": unit_dir_value,
        "systemctl_path": systemctl_path,
        "systemctl_sha256": systemctl_sha,
        "video_capability": "unknown",
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/"),
                        help="filesystem root to inspect (default: /); read-only")
    parser.add_argument("--mountinfo", type=Path, default=Path("/proc/self/mountinfo"),
                        help="read-only mountinfo source (default: /proc/self/mountinfo)")
    preparation = parser.add_mutually_exclusive_group()
    preparation.add_argument("--prepare-inactive-placement", action="store_true",
                             help="emit narrow schema-v2 evidence for inactive file placement only")
    preparation.add_argument("--prepare-activation-evidence", action="store_true",
                             help="emit the strict v1 activation evidence after bounded local probes")
    preparation.add_argument("--probe-encoder-once", action="store_true",
                             help="encode up to three synthetic UI frames in one installed-helper session")
    parser.add_argument("--reviewed-agnos-release",
                        help="operator-reviewed AGNOS release; only 20.6 is supported")
    parser.add_argument("--encoder-observation", type=Path,
                        help="owner-only observation from the reviewed parked synthetic one-session check")
    parser.add_argument("--expected-bundle-manifest-sha256",
                        help="independently reviewed bundle digest; required by the one-session probe")
    parser.add_argument("--confirm-parked-synthetic-session", action="store_true",
                        help="operator attests parked state before one explicit encoder session")
    parser.add_argument("--confirm-no-other-encoder-session", action="store_true",
                        help="operator attests no other process is using the encoder")
    args = parser.parse_args(argv)
    try:
        report = collect(args.root, args.mountinfo)
        if args.prepare_inactive_placement:
            if args.root.resolve() != Path("/"):
                raise ValueError("placement evidence can only be prepared from the live target root")
            if not args.reviewed_agnos_release:
                raise ValueError("--reviewed-agnos-release 20.6 is required")
            if (args.encoder_observation or args.expected_bundle_manifest_sha256
                    or args.confirm_parked_synthetic_session or args.confirm_no_other_encoder_session):
                raise ValueError("encoder probe inputs are not valid for inactive placement evidence")
            evidence = prepare_inactive_placement_evidence(report, args.reviewed_agnos_release)
            sys.stdout.write(json.dumps(evidence, sort_keys=True, separators=(",", ":")) + "\n")
        elif args.probe_encoder_once:
            if args.root.resolve() != Path("/"):
                raise ValueError("one-session encoder probing can only run on the live target root")
            if args.encoder_observation:
                raise ValueError("--encoder-observation is an input to evidence preparation, not the probe")
            if not args.reviewed_agnos_release:
                raise ValueError("--reviewed-agnos-release 20.6 is required")
            if not args.expected_bundle_manifest_sha256:
                raise ValueError("independently reviewed bundle manifest SHA-256 is required")
            observation = run_single_synthetic_encoder_session(
                args.expected_bundle_manifest_sha256,
                reviewed_agnos_release=args.reviewed_agnos_release,
                confirm_parked=args.confirm_parked_synthetic_session,
                confirm_no_other_encoder_session=args.confirm_no_other_encoder_session,
            )
            sys.stdout.write(json.dumps(observation, sort_keys=True, separators=(",", ":")) + "\n")
        elif args.prepare_activation_evidence:
            if args.root.resolve() != Path("/"):
                raise ValueError("activation evidence can only be prepared from the live target root")
            if not args.reviewed_agnos_release:
                raise ValueError("--reviewed-agnos-release 20.6 is required")
            if args.encoder_observation is None:
                raise ValueError("a reviewed one-session encoder observation is required")
            if (args.expected_bundle_manifest_sha256 or args.confirm_parked_synthetic_session
                    or args.confirm_no_other_encoder_session):
                raise ValueError("one-session probe flags cannot be used while compiling activation evidence")
            probes = _live_activation_probes(report)
            observation = read_encoder_observation(args.encoder_observation)
            evidence = prepare_activation_evidence(
                report, args.reviewed_agnos_release, observation, runtime=probes,
                data_write_rename=probes["data_write_rename"], v4l2=probes["v4l2"])
            sys.stdout.write(json.dumps(evidence, sort_keys=True, separators=(",", ":")) + "\n")
        else:
            if (args.reviewed_agnos_release or args.encoder_observation
                    or args.expected_bundle_manifest_sha256
                    or args.confirm_parked_synthetic_session or args.confirm_no_other_encoder_session):
                raise ValueError("reviewed inputs and confirmations require an explicit evidence action")
            sys.stdout.write(json.dumps(report, sort_keys=True, indent=2) + "\n")
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"target diagnostic refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--_internal-v4l2-probe"]:
        raise SystemExit(_internal_v4l2_probe_main())
    raise SystemExit(main())
