#!/usr/bin/env python3
"""Print a read-only target-facts report; never emit installer evidence.

This diagnostic intentionally does not perform V4L ioctls, writable filesystem
probes, network access, systemctl calls, ZoomPilot imports, or file writes. Facts
which need those checks remain unknown for a separately approved parked test.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import sys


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
    fields["init_system"] = _entry(
        "unknown", "runtime directory presence is diagnostic only and does not prove the active init manager",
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
        fields["systemctl_path"] = _entry("measured", "fixed path metadata observed; binary was not executed", systemctl[0])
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
            "While parked, separately collect V4L QUERYCAP, accepted NV12/H264 formats, constrained-baseline/CAVLC output SPS and one-session access under the comma service account.",
            "Have the operator separately verify /data write access and same-filesystem atomic rename with an approved reversible procedure.",
            "Measure required Python imports in the service venv without starting the ZoomPilot process.",
            "Review the real target report and bundle externally; this diagnostic report is never accepted by the installer.",
        ],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/"),
                        help="filesystem root to inspect (default: /); read-only")
    parser.add_argument("--mountinfo", type=Path, default=Path("/proc/self/mountinfo"),
                        help="read-only mountinfo source (default: /proc/self/mountinfo)")
    args = parser.parse_args(argv)
    try:
        report = collect(args.root, args.mountinfo)
        sys.stdout.write(json.dumps(report, sort_keys=True, indent=2) + "\n")
    except (OSError, ValueError) as exc:
        print(f"target diagnostic refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
