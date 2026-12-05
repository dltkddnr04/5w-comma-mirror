"""Bounded, read-only admission and recovery for the enrolled LAN interface."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time


PRIVATE_NETWORKS = tuple(ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
ADDRESS_WAIT_SECONDS = 45.0
ADDRESS_POLL_SECONDS = 1.0
MAX_NETWORK_RECOVERIES = 3
ENROLLMENT_FIELDS = frozenset({"bind", "scope", "interface", "certificate", "private_key", "token", "browser_viewer"})
APPROVAL_FIELDS = frozenset({"schema", "product", "activation_plan_sha256",
                             "target_evidence_sha256", "unit_sha256", "boot_enable"})
APPROVAL_PRODUCT = "5w-comma-mirror-webrtc"
APPROVAL_MARKER_PATH = Path("/data/5w-comma-mirror-webrtc/private/approved")


def _enrollment_object(pairs):
    # Match the Go argument names exactly. Reject case aliases and duplicates
    # so the two parsers cannot authorize different interface selections.
    fields = {}
    for key, value in pairs:
        if key not in ENROLLMENT_FIELDS or key in fields:
            raise ValueError
        fields[key] = value
    return fields


def validate_approval_marker(path, *, expected_uid=None, expected_gid=None):
    """Read a canonical, owner-only activation receipt without following links."""
    marker = Path(path)
    uid = os.geteuid() if expected_uid is None else expected_uid
    gid = os.getegid() if expected_gid is None else expected_gid
    try:
        parent = marker.parent.lstat()
        if (not stat.S_ISDIR(parent.st_mode) or stat.S_ISLNK(parent.st_mode)
                or stat.S_IMODE(parent.st_mode) != 0o700
                or (parent.st_uid, parent.st_gid) != (uid, gid)):
            raise ValueError
        nofollow = getattr(os, "O_NOFOLLOW", None)
        if nofollow is None:
            raise ValueError
        fd = os.open(marker, os.O_RDONLY | os.O_CLOEXEC | nofollow)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or (info.st_uid, info.st_gid) != (uid, gid)
                    or not 1 <= info.st_size <= 1024):
                raise ValueError
            raw = os.read(fd, 1025)
            if len(raw) != info.st_size:
                raise ValueError
        finally:
            os.close(fd)
        fields = json.loads(raw.decode("ascii"), object_pairs_hook=lambda pairs: _exact_object(pairs, APPROVAL_FIELDS))
        if (not isinstance(fields, dict) or set(fields) != APPROVAL_FIELDS
                or type(fields.get("schema")) is not int or fields["schema"] != 1
                or fields.get("product") != APPROVAL_PRODUCT
                or type(fields.get("boot_enable")) is not bool or fields["boot_enable"] is not False
                or any(not isinstance(fields.get(key), str)
                       or re.fullmatch(r"[0-9a-f]{64}", fields[key]) is None
                       for key in ("activation_plan_sha256", "target_evidence_sha256", "unit_sha256"))
                or raw != (json.dumps(fields, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")):
            raise ValueError
        return hashlib.sha256(raw).digest()
    except (OSError, UnicodeError, ValueError, TypeError, json.JSONDecodeError, RecursionError):
        raise LANConfigurationError("local sender approval marker is missing, unsafe, or invalid") from None


def _exact_object(pairs, expected):
    fields = {}
    for key, value in pairs:
        if key not in expected or key in fields:
            raise ValueError
        fields[key] = value
    return fields


class LANConfigurationError(ValueError):
    """The operator's enrollment or its local prerequisites need attention."""


class LANAddressLost(RuntimeError):
    """The network generation no longer owns the enrolled address."""


@dataclass(frozen=True)
class LANEnrollment:
    config: Path
    address: ipaddress.IPv4Address
    port: int
    scope: ipaddress.IPv4Network
    interface: str
    config_digest: bytes
    certificate: Path
    cert_digest: bytes
    approval: Path | None = None
    approval_digest: bytes | None = None

    @classmethod
    def load(cls, config, workdir, approval=None):
        approval_digest = validate_approval_marker(approval) if approval is not None else None
        try:
            raw = _read_bounded(config, 16 * 1024)
            fields = json.loads(raw.decode("utf-8"), object_pairs_hook=_enrollment_object)
            if not isinstance(fields, dict):
                raise ValueError
            raw_ip, raw_port = fields["bind"].rsplit(":", 1)
            address = ipaddress.IPv4Address(raw_ip)
            port = int(raw_port)
            scope = ipaddress.IPv4Network(fields["scope"])
            interface = fields["interface"]
            token = fields["token"]
            if (not 1 <= port <= 65535 or str(port) != raw_port or address not in scope
                    or not any(scope.subnet_of(block) for block in PRIVATE_NETWORKS)
                    or not isinstance(interface, str)
                    or re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", interface) is None
                    or not isinstance(token, str) or len(token.encode("utf-8")) != 32
                    or type(fields.get("browser_viewer", False)) is not bool):
                raise ValueError
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise LANConfigurationError("LAN enrollment is missing or invalid") from None
        for name in ("certificate", "private_key"):
            try:
                value = fields[name]
                if not isinstance(value, str) or not value:
                    raise ValueError
                # Match the Go sender's working directory for relative paths.
                if not (workdir / value).is_file():
                    raise ValueError
            except (OSError, ValueError, KeyError):
                raise LANConfigurationError("enrolled TLS certificate or key is missing") from None
        certificate = workdir / fields["certificate"]
        try:
            fingerprint = hashlib.sha256(_read_bounded(certificate, 128 * 1024)).digest()
        except (OSError, ValueError):
            raise LANConfigurationError("enrolled TLS certificate is unreadable or oversized") from None
        return cls(config, address, port, scope, interface, hashlib.sha256(raw).digest(),
                   certificate, fingerprint, approval, approval_digest)

    def _verified_files(self):
        self.check_approval()
        try:
            raw = _read_bounded(self.config, 16 * 1024)
            cert = _read_bounded(self.certificate, 128 * 1024)
            if hashlib.sha256(raw).digest() != self.config_digest or hashlib.sha256(cert).digest() != self.cert_digest:
                raise ValueError
        except (OSError, ValueError):
            raise LANConfigurationError("LAN enrollment or certificate changed; recheck approval before restarting") from None
        return raw

    @contextmanager
    def startup_config(self):
        """Pass the reviewed config through a sealed anonymous descriptor."""
        raw = self._verified_files()
        if not all(hasattr(module, name) for module, name in (
            (os, "memfd_create"), (os, "MFD_ALLOW_SEALING"), (os, "MFD_CLOEXEC"),
            (fcntl, "F_ADD_SEALS"),
            (fcntl, "F_SEAL_SEAL"), (fcntl, "F_SEAL_SHRINK"), (fcntl, "F_SEAL_GROW"),
            (fcntl, "F_SEAL_WRITE"),
        )):
            raise LANConfigurationError("Linux sealed-config preflight is unavailable")
        try:
            fd = os.memfd_create("comma-mirror-lan-config", os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC)
        except OSError:
            raise LANConfigurationError("could not allocate private LAN config descriptor") from None
        try:
            try:
                if os.write(fd, raw) != len(raw):
                    raise OSError
                os.lseek(fd, 0, os.SEEK_SET)
                fcntl.fcntl(fd, fcntl.F_ADD_SEALS,
                            fcntl.F_SEAL_SEAL | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_GROW | fcntl.F_SEAL_WRITE)
            except OSError:
                raise LANConfigurationError("could not seal private LAN config descriptor") from None
            yield fd
        finally:
            os.close(fd)

    def check_approval(self):
        if self.approval is not None:
            observed = validate_approval_marker(self.approval)
            if observed != self.approval_digest:
                raise LANConfigurationError("local sender approval changed; deactivate and review the plan")

    def address_status(self, run=subprocess.run):
        """Query only the enrolled Linux interface and require exact assignment."""
        self._verified_files()
        try:
            result = run(["ip", "-j", "-4", "address", "show", "dev", self.interface],
                         capture_output=True, timeout=0.8, check=False)
        except FileNotFoundError:
            raise LANConfigurationError("ip address preflight is unavailable") from None
        except subprocess.TimeoutExpired:
            return "interface address lookup timed out"
        except OSError:
            raise LANConfigurationError("ip address preflight could not run") from None
        if result.returncode:
            return "enrolled interface is unavailable"
        try:
            if len(result.stdout) > 64 * 1024:
                raise ValueError
            links = json.loads(result.stdout)
            if len(links) != 1 or links[0]["ifname"] != self.interface:
                raise ValueError
            link = links[0]
            flags = link.get("flags", [])
            if "UP" not in flags or "LOOPBACK" in flags:
                return "enrolled interface is not up"
            candidates = [
                ipaddress.IPv4Interface(f'{item["local"]}/{item["prefixlen"]}')
                for item in link.get("addr_info", [])
                if item.get("family") == "inet" and not ({"tentative", "dadfailed"} & set(item.get("flags", [])))
            ]
        except (ValueError, KeyError, TypeError, AttributeError):
            raise LANConfigurationError("ip address preflight returned unsupported metadata") from None
        for candidate in candidates:
            if candidate.ip == self.address and self.scope.subnet_of(candidate.network):
                return None
        if candidates:
            return "registered IPv4 or subnet differs; restore the DHCP assignment or re-enroll address and certificate"
        return "waiting for the registered IPv4 on the enrolled interface"



def _read_bounded(path, limit):
    if not path.is_file():
        raise OSError
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError
    return data


def owns_lan_listener(pid, enrollment, proc=Path("/proc")):
    """Prove readiness using the child's socket inode, without a TLS bypass."""
    process = proc / str(pid)
    try:
        inodes = set()
        for fd in (process / "fd").iterdir():
            try:
                match = re.fullmatch(r"socket:\[(\d+)\]", str(fd.readlink()))
            except FileNotFoundError:
                continue
            if match:
                inodes.add(match[1])
        local = f"{int.from_bytes(enrollment.address.packed, 'little'):08X}:{enrollment.port:04X}"
        with (process / "net" / "tcp").open() as table:
            for line in table:
                parts = line.split()
                if len(parts) > 9 and parts[1] == local and parts[3] == "0A" and parts[9] in inodes:
                    return True
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        raise LANConfigurationError("LAN readiness cannot inspect the sender's listening socket") from None
    return False


def supervise_lan(address_status, run_generation, stop, report, *, monotonic=time.monotonic,
                  wait_seconds=ADDRESS_WAIT_SECONDS, poll_seconds=ADDRESS_POLL_SECONDS,
                  max_recoveries=MAX_NETWORK_RECOVERIES):
    """Wait for the approved assignment, with a finite lifetime recovery budget.

    Each generation owns its child, media and publisher and must release all
    of them before returning or raising LANAddressLost.
    """
    previous = None
    try:
        for attempt in range(max_recoveries + 1):
            deadline = monotonic() + wait_seconds
            while not stop.is_set():
                issue = address_status()
                if issue is None:
                    break
                if issue != previous:
                    report(issue)
                    previous = issue
                remaining = deadline - monotonic()
                if remaining <= 0:
                    report("registered LAN address did not become ready before the recovery deadline")
                    return 75
                stop.wait(min(poll_seconds, remaining))
            if stop.is_set():
                return 0
            try:
                return run_generation()
            except LANAddressLost as exc:
                previous = None
                report(f"LAN generation closed: {exc}")
                if attempt == max_recoveries:
                    report("LAN recovery budget exhausted; review the enrollment before restarting")
                    return 75
        return 75
    except LANConfigurationError as exc:
        report(str(exc))
        return 2
