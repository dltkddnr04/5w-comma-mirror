"""Plan and run one explicitly approved, manual-only fresh sender deployment.

The command is fail-closed and never enables boot. First-use enrollment can be
generated for an explicitly selected private interface/address; it is copied
only after the exact deployment plan is approved. Existing credentials are
never rotated. Rollback is limited to this project's exact service, pinned
hook, and owned payload. Private enrollment is retained for recovery.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import capture_hook_transaction as hook
from scripts import install_webrtc_sender as sender
from scripts import stage_webrtc_sender as stager
from scripts import verify_webrtc_sender_bundle as bundle_verifier


MAX_CONFIG_BYTES = 16 * 1024
MAX_CERT_KEY_BYTES = 128 * 1024
ENROLLMENT_FILES = {"private/lan.json", "private/cert.pem", "private/key.pem"}
DEFAULT_ENROLLMENT_DIR = Path("/data/5w-comma-mirror-webrtc-enrollment")
ENROLLMENT_EXPORT = "viewer-enrollment.json"
ENROLLMENT_EXPORT_FIELDS = {"schema", "host", "port", "endpoint", "certificate_pem"}
INTERFACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,14}\Z")
PRIVATE_NETWORKS = (ipaddress.IPv4Network("10.0.0.0/8"),
                    ipaddress.IPv4Network("172.16.0.0/12"),
                    ipaddress.IPv4Network("192.168.0.0/16"))


def _openpilot_root(installer: sender.SenderInstaller, evidence: dict) -> Path:
    # Synthetic rehearsals map the fixed target path into the isolated fake root.
    # The real CLI rejects synthetic evidence and always uses the collected path.
    if installer.allow_synthetic:
        return installer.fs.path / "openpilot"
    return Path(evidence["openpilot_root"])


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _validate_requested_network(interface: str, bind: str, scope: str) -> tuple[str, str, str]:
    """Validate explicit operator intent before generating any private material."""
    try:
        address = ipaddress.IPv4Address(bind)
        network = ipaddress.IPv4Network(scope, strict=True)
    except (TypeError, ValueError) as exc:
        raise sender.InstallError("LAN setup requires a canonical IPv4 address and subnet") from exc
    if (not isinstance(interface, str) or INTERFACE.fullmatch(interface) is None
            or not address.is_private or address.is_loopback or address.is_link_local
            # New certificates enumerate usable IP SANs so one enrolled TLS
            # identity can survive DHCP movement inside this exact LAN. Keep
            # that identity local to at most 254 hosts instead of accepting a
            # broad /20 with thousands of valid endpoint names.
            or not network.is_private or network.prefixlen < 24 or network.prefixlen > 30
            or not any(network.subnet_of(private) for private in PRIVATE_NETWORKS)
            or address not in network or address in (network.network_address, network.broadcast_address)):
        raise sender.InstallError("LAN setup requires the selected private interface and a bounded /24–/30 private subnet")
    return interface, str(address), str(network)


def _trusted_openssl() -> Path:
    """Resolve only fixed system paths; never inherit a caller-controlled PATH."""
    for candidate in (Path("/usr/bin/openssl"), Path("/bin/openssl")):
        try:
            info = candidate.stat()
        except OSError:
            continue
        if (stat.S_ISREG(info.st_mode) and os.access(candidate, os.X_OK)
                and info.st_uid == 0 and not stat.S_IMODE(info.st_mode) & 0o022):
            return candidate
    raise sender.InstallError("trusted system OpenSSL is unavailable; no LAN enrollment was created")


def _openssl(executable: Path, *arguments: str) -> bytes:
    try:
        result = subprocess.run(
            [str(executable), *arguments], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            timeout=20, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise sender.InstallError("LAN certificate generation failed; no private enrollment was created") from exc
    if result.returncode != 0:
        # OpenSSL diagnostics can include local paths or key metadata. Keep them
        # out of the install log and expose only the stable failure category.
        raise sender.InstallError("LAN certificate generation or verification failed")
    return result.stdout


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(fd)
    finally:
        os.close(fd)


def _publish_new_directory(temporary: Path, destination: Path) -> None:
    """Atomically publish without replacing an existing registration directory."""
    if sys.platform == "linux":
        import ctypes
        import errno
        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = getattr(libc, "renameat2", None)
        if renameat2 is None:
            raise sender.InstallError("atomic no-replace directory publish is unavailable")
        renameat2.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
        renameat2.restype = ctypes.c_int
        at_fdcwd, rename_noreplace = -100, 1
        result = renameat2(at_fdcwd, os.fsencode(temporary), at_fdcwd,
                           os.fsencode(destination), rename_noreplace)
        if result != 0:
            error = ctypes.get_errno()
            if error == errno.EEXIST:
                raise sender.InstallError("LAN enrollment already exists; refusing to replace registered credentials")
            raise sender.InstallError("could not atomically publish first-use LAN enrollment")
        return
    # Host-only test path; production mutation is restricted to Linux above.
    if destination.exists() or destination.is_symlink():
        raise sender.InstallError("LAN enrollment already exists; refusing to replace registered credentials")
    os.rename(temporary, destination)


def create_initial_enrollment(directory: Path, interface: str, bind: str, scope: str,
                              *, service_uid: int, service_gid: int,
                              openssl_binary: Path | None = None) -> tuple[str, str]:
    """Create first-use LAN files atomically in a new owner-only directory.

    Returns only the directory and a digest. Credentials never go to stdout,
    argv, or logs. The sibling viewer export is private and is for explicit
    manual certificate/credential enrollment in the Android app.
    """
    interface, bind, scope = _validate_requested_network(interface, bind, scope)
    if (os.geteuid(), os.getegid()) not in {(service_uid, service_gid), (0, 0)}:
        raise sender.InstallError("initial enrollment must be generated by the target service owner or root")
    directory = Path(directory)
    if directory.exists() or directory.is_symlink():
        raise sender.InstallError("LAN enrollment already exists; refusing to replace or rotate registered credentials")
    parent = directory.parent
    if (not parent.is_dir() or parent.is_symlink()
            or parent.resolve(strict=True) != parent.absolute()):
        raise sender.InstallError("LAN enrollment parent must already be a real directory")
    parent_info = parent.stat()
    if (parent_info.st_uid not in (0, service_uid)
            or stat.S_IMODE(parent_info.st_mode) & 0o022):
        raise sender.InstallError("LAN enrollment parent has unsafe ownership or permissions")
    openssl = openssl_binary or _trusted_openssl()
    if openssl_binary is not None:
        # Explicit executable injection is for unit tests only; the public CLI
        # never accepts a caller-selected crypto implementation.
        openssl = Path(openssl_binary)
    temporary = Path(tempfile.mkdtemp(prefix=".comma-mirror-enrollment-", dir=parent))
    os.chmod(temporary, 0o700)
    try:
        private = temporary / "private"
        private.mkdir(mode=0o700)
        cert_path, key_path = private / "cert.pem", private / "key.pem"
        old_umask = os.umask(0o077)
        try:
            network = ipaddress.IPv4Network(scope, strict=True)
            # Bind the TLS identity to the explicitly enrolled subnet while
            # allowing the DHCP address to move within that same subnet. The
            # sender still binds only the selected interface and one assigned
            # address; the same certificate key is pinned by every viewer.
            san = ",".join(f"IP:{host}" for host in network.hosts())
            _openssl(openssl, "req", "-x509", "-newkey", "rsa:2048", "-sha256",
                     "-nodes", "-days", "825", "-subj", "/CN=5W-Comma-Mirror",
                     "-addext", f"subjectAltName={san}",
                     "-keyout", str(key_path), "-out", str(cert_path))
        finally:
            os.umask(old_umask)
        key_bytes, cert_bytes = key_path.read_bytes(), cert_path.read_bytes()
        if (not key_bytes.startswith(b"-----BEGIN PRIVATE KEY-----")
                and not key_bytes.startswith(b"-----BEGIN RSA PRIVATE KEY-----")):
            raise sender.InstallError("generated LAN private key has an unsupported encoding")
        if not cert_bytes.startswith(b"-----BEGIN CERTIFICATE-----"):
            raise sender.InstallError("generated LAN certificate has an unsupported encoding")
        sans = _openssl(openssl, "x509", "-in", str(cert_path), "-noout", "-text")
        san_entries = re.findall(r"IP Address:([0-9.]+)", sans.decode("ascii", "strict"))
        expected_sans = [str(host) for host in ipaddress.IPv4Network(scope, strict=True).hosts()]
        if san_entries != expected_sans or bind not in san_entries:
            raise sender.InstallError("generated LAN certificate does not match the exact approved private subnet")
        cert_pub = _openssl(openssl, "x509", "-in", str(cert_path), "-pubkey", "-noout")
        key_pub = _openssl(openssl, "pkey", "-in", str(key_path), "-pubout")
        if cert_pub != key_pub:
            raise sender.InstallError("generated LAN certificate and private key do not match")
        os.chmod(cert_path, 0o600)
        os.chmod(key_path, 0o600)

        config = {
            "bind": f"{bind}:8769", "scope": scope, "interface": interface,
            "certificate": "private/cert.pem", "private_key": "private/key.pem",
            "browser_viewer": False,
        }
        config_bytes = _canonical(config)
        _write_private(private / "lan.json", config_bytes)
        viewer = {
            "schema": 1, "host": bind, "port": 8769,
            "endpoint": f"https://{bind}:8769/v1/pair",
            "certificate_pem": cert_bytes.decode("ascii"),
        }
        _write_private(temporary / ENROLLMENT_EXPORT, _canonical(viewer))
        os.chmod(private, 0o700)
        os.chmod(temporary, 0o700)
        for path in (private / "lan.json", cert_path, key_path,
                     temporary / ENROLLMENT_EXPORT, private, temporary):
            os.chown(path, service_uid, service_gid, follow_symlinks=False)
        # The final name is created only after every generated item is verified.
        _publish_new_directory(temporary, directory)
        parent_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
        digest = _sha(_canonical({
            "private/lan.json": _sha(config_bytes),
            "private/cert.pem": _sha(cert_bytes),
            "private/key.pem": _sha(key_bytes),
        }))
        return str(directory), digest
    except BaseException:
        if temporary.exists() and not temporary.is_symlink():
            shutil.rmtree(temporary)
        raise


def _read_enrollment(directory: Path, *, expected_uid: int, expected_gid: int) -> tuple[dict[str, bytes], str]:
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir() or directory.resolve(strict=True) != directory.absolute():
        raise sender.InstallError("private enrollment input directory is missing or unsafe")
    root_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    private_fd = -1
    viewer_export = None
    try:
        root_info = os.fstat(root_fd)
        if (stat.S_IMODE(root_info.st_mode) != 0o700
                or (root_info.st_uid, root_info.st_gid) not in {(0, 0), (expected_uid, expected_gid)}):
            raise sender.InstallError("private enrollment input directory must be owner-only and locally owned")
        root_entries = set(os.listdir(root_fd))
        if root_entries not in ({"private"}, {"private", ENROLLMENT_EXPORT}):
            raise sender.InstallError("private enrollment directory contains an unexpected entry")
        if ENROLLMENT_EXPORT in root_entries:
            fd = os.open(ENROLLMENT_EXPORT, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=root_fd)
            try:
                info = os.fstat(fd)
                max_export = MAX_CERT_KEY_BYTES + MAX_CONFIG_BYTES
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > max_export
                        or (info.st_uid, info.st_gid) not in {(0, 0), (expected_uid, expected_gid)}):
                    raise sender.InstallError("viewer enrollment export must be bounded and owner-only")
                chunks = []
                remaining = max_export + 1
                while remaining:
                    chunk = os.read(fd, min(16 * 1024, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                viewer_export = b"".join(chunks)
                if len(viewer_export) != info.st_size or len(viewer_export) > max_export:
                    raise sender.InstallError("viewer enrollment export changed or exceeded its bound")
            finally:
                os.close(fd)
        private_fd = os.open("private", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                             | getattr(os, "O_NOFOLLOW", 0), dir_fd=root_fd)
        private_info = os.fstat(private_fd)
        if (stat.S_IMODE(private_info.st_mode) != 0o700
                or (private_info.st_uid, private_info.st_gid) not in {(0, 0), (expected_uid, expected_gid)}):
            raise sender.InstallError("private enrollment input must contain an owner-only private directory")
        observed = set(os.listdir(private_fd))
        if observed != {"lan.json", "cert.pem", "key.pem"}:
            raise sender.InstallError("private enrollment requires exactly lan.json, cert.pem, and key.pem")
        payload = {}
        for name in sorted(observed):
            relative = f"private/{name}"
            maximum = MAX_CONFIG_BYTES if name == "lan.json" else MAX_CERT_KEY_BYTES
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=private_fd)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > maximum
                        or (info.st_uid, info.st_gid) not in {(0, 0), (expected_uid, expected_gid)}):
                    raise sender.InstallError("private enrollment files must be bounded, private, regular, and owner-only")
                chunks, remaining = [], maximum + 1
                while remaining:
                    chunk = os.read(fd, min(16 * 1024, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                data = b"".join(chunks)
                if len(data) != info.st_size or len(data) > maximum:
                    raise sender.InstallError("private enrollment file changed or exceeded its bound")
                payload[relative] = data
            finally:
                os.close(fd)
    finally:
        if private_fd >= 0:
            os.close(private_fd)
        os.close(root_fd)
    config = sender._strict_json(payload["private/lan.json"], "private LAN enrollment")
    if set(config) != {"bind", "scope", "interface", "certificate", "private_key", "browser_viewer"}:
        raise sender.InstallError("private LAN enrollment config has unexpected fields")
    if (config.get("certificate") != "private/cert.pem"
            or config.get("private_key") != "private/key.pem"):
        raise sender.InstallError("private LAN enrollment must reference the fixed local certificate and key")
    # Validate all non-secret enrollment semantics without creating a socket,
    # reading back target files, or echoing the bearer/certificate/private key.
    try:
        raw_ip, raw_port = config["bind"].rsplit(":", 1)
        address = ipaddress.IPv4Address(raw_ip)
        port = int(raw_port)
        network = ipaddress.IPv4Network(config["scope"])
        if (not 1 <= port <= 65535 or str(port) != raw_port or address not in network
                or not any(network.subnet_of(private) for private in PRIVATE_NETWORKS)
                or not isinstance(config["interface"], str)
                or re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", config["interface"]) is None
                or type(config["browser_viewer"]) is not bool
                or not payload["private/cert.pem"] or not payload["private/key.pem"]):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise sender.InstallError("private LAN enrollment failed its bounded startup preflight") from exc
    if viewer_export is not None:
        viewer = sender._strict_json(viewer_export, "viewer enrollment export")
        try:
            host, viewer_port = config["bind"].rsplit(":", 1)
            expected_viewer = {
                "schema": 1, "host": host, "port": int(viewer_port),
                "endpoint": f"https://{host}:{viewer_port}/v1/pair",
                "certificate_pem": payload["private/cert.pem"].decode("ascii"),
            }
        except (ValueError, UnicodeError) as exc:
            raise sender.InstallError("viewer enrollment export does not match the server files") from exc
        if viewer != expected_viewer or viewer_export != _canonical(expected_viewer):
            raise sender.InstallError("viewer enrollment export does not match the server files")
    digest = _sha(_canonical({name: _sha(data) for name, data in sorted(payload.items())}))
    return payload, digest


def _load_or_create_enrollment(directory: Path, *, expected_uid: int, expected_gid: int,
                               interface: str | None, bind: str | None, scope: str | None,
                               allow_create: bool) -> tuple[dict[str, bytes], str]:
    selected = (interface, bind, scope)
    if any(value is not None for value in selected) and not all(value is not None for value in selected):
        raise sender.InstallError("initial LAN setup requires --interface, --bind, and --scope together")
    directory = Path(directory)
    if not directory.exists() and not directory.is_symlink():
        if not allow_create:
            raise sender.InstallError("existing sender registration has no enrollment source; refusing to rotate trust")
        if not all(value is not None for value in selected):
            raise sender.InstallError("first LAN setup requires --interface, --bind, and --scope")
        create_initial_enrollment(directory, interface, bind, scope,
                                  service_uid=expected_uid, service_gid=expected_gid)
    payload, digest = _read_enrollment(directory, expected_uid=expected_uid, expected_gid=expected_gid)
    if all(value is not None for value in selected):
        config = sender._strict_json(payload["private/lan.json"], "private LAN enrollment")
        try:
            requested = _validate_requested_network(interface, bind, scope)
        except sender.InstallError:
            raise
        if (config["interface"], config["bind"].rsplit(":", 1)[0], config["scope"]) != requested:
            raise sender.InstallError("selected LAN interface/address differs from the existing enrollment; refusing changes")
    return payload, digest


def _installed_enrollment_digest(installer: sender.SenderInstaller, uid: int, gid: int) -> str:
    payload = {}
    for relative in sorted(ENROLLMENT_FILES):
        data, info = installer.fs.read_file(f"{sender.DEST}/{relative}",
                                            MAX_CONFIG_BYTES if relative.endswith("lan.json") else MAX_CERT_KEY_BYTES)
        if (stat.S_IMODE(info.st_mode) != 0o600 or (info.st_uid, info.st_gid) != (uid, gid)):
            raise sender.InstallError("installed private enrollment has unsafe owner or mode")
        payload[relative] = data
    digest = _sha(_canonical({name: _sha(data) for name, data in sorted(payload.items())}))
    return digest


def _candidate_state_sha(installer, bundle, evidence, evidence_sha, install_plan_sha, version_code) -> str:
    state = installer._candidate_state(bundle, evidence, evidence_sha, install_plan_sha, version_code)
    return _sha(sender._target_state_bytes(state))


def plan_deploy(installer: sender.SenderInstaller, bundle_root: Path, bundle_sha: str,
                evidence: dict, evidence_sha: str, version_code: int,
                enrollment_dir: Path, *, interface: str | None = None,
                bind: str | None = None, scope: str | None = None,
                allow_initial_enrollment: bool = True) -> tuple[dict, str, dict]:
    sender.validate_target_evidence(evidence, allow_synthetic=installer.allow_synthetic)
    verified = bundle_verifier.verify(bundle_root, bundle_sha)
    stage = Path(bundle_root) / "payload" / sender.PRODUCT
    stage_manifest_sha = _sha((stage / stager.MANIFEST).read_bytes())
    current, current_sha = installer._current(evidence)
    placement_completion = bool(
        current is not None and current.get("status") == "installed"
        and current.get("schema") == 2 and current.get("evidence_schema_version") == 2
        and current.get("version_code") == version_code
        and current.get("source_manifest_sha256") == stage_manifest_sha
    )
    if current is None:
        preexisting_service = installer.service_boundary.inspect(stager.UNIT.encode("utf-8"))
        if (preexisting_service["registered"] or preexisting_service["active"]
                or preexisting_service["boot_enabled"]):
            raise sender.InstallError("sender service already exists; refusing initial enrollment or deployment")
    supplied, enrollment_sha = _load_or_create_enrollment(
        enrollment_dir, expected_uid=evidence["service_uid"], expected_gid=evidence["service_gid"],
        interface=interface, bind=bind, scope=scope,
        allow_create=allow_initial_enrollment and (current is None or placement_completion))
    lan_config = sender._strict_json(supplied["private/lan.json"], "private LAN enrollment")
    lan_selection = {"interface": lan_config["interface"],
                     "bind": lan_config["bind"], "scope": lan_config["scope"]}
    if current is not None:
        if placement_completion:
            service_state = installer.service_boundary.inspect(stager.UNIT.encode("utf-8"))
            if service_state["registered"] or service_state["active"] or service_state["boot_enabled"]:
                raise sender.InstallError("inactive placement unexpectedly has project service state")
            private_entries = set(installer.fs.listdir(f"{sender.DEST}/{sender.PRIVATE}"))
            if private_entries:
                if private_entries != {Path(name).name for name in ENROLLMENT_FILES}:
                    raise sender.InstallError("inactive placement has partial or unknown enrollment files")
                if (_installed_enrollment_digest(installer, evidence["service_uid"], evidence["service_gid"])
                        != enrollment_sha):
                    raise sender.InstallError("installed LAN enrollment differs; trust will not be replaced")
                enrollment_already_installed = True
            else:
                enrollment_already_installed = False
            hook_plan, hook_sha = hook.make_plan(
                _openpilot_root(installer, evidence), "install", bundle_manifest_sha256=bundle_sha,
                target_evidence_sha256=evidence_sha)
            if hook_plan["state"] not in {"absent", "installed"}:
                raise sender.InstallError("capture hook state is not recognized for placement completion")
            activation_plan = installer._service_plan(
                "activate", current_sha, evidence_sha, stager.UNIT.encode("utf-8"), service_state)
            activation_sha = _sha(_canonical(activation_plan))
            plan = {
                "schema": 1, "product": sender.PRODUCT,
                "operation": "complete-inactive-placement-after-full-evidence",
                "bundle_manifest_sha256": bundle_sha,
                "stage_manifest_sha256": stage_manifest_sha,
                "target_evidence_sha256": evidence_sha, "version_code": version_code,
                "current_manifest_sha256": current_sha,
                "capture_hook_plan_sha256": hook_sha,
                "activation_plan_sha256": activation_sha,
                "enrollment_sha256": enrollment_sha, "lan_selection": lan_selection,
                "viewer_enrollment_export": (str(Path(enrollment_dir) / ENROLLMENT_EXPORT)
                                             if (Path(enrollment_dir) / ENROLLMENT_EXPORT).is_file() else None),
                "unit_sha256": _sha(stager.UNIT.encode("utf-8")),
                "readiness_timeout_seconds": sender.SENDER_READY_TIMEOUT_SECONDS,
                "boot_enable": False,
                "package_placement": "already-installed-inactive",
                "private_enrollment_already_installed": enrollment_already_installed,
                "ui_process_restart": "never; use the supported parked UI lifecycle if the exact hook was newly installed",
            }
            return plan, _sha(_canonical(plan)), {
                "stage": stage, "stage_manifest_sha256": stage_manifest_sha,
                "install_plan_sha256": None, "supplied": supplied,
                "enrollment_sha256": enrollment_sha, "lan_selection": lan_selection,
                "hook_plan": hook_plan, "hook_plan_sha256": hook_sha,
                "activation_plan_sha256": activation_sha,
                "activation_only": True,
                "enrollment_already_installed": enrollment_already_installed,
            }
        stage_manifest_sha = _sha((stage / stager.MANIFEST).read_bytes())
        if (current.get("status") == "removed-private-retained"
                and current.get("version_code") == version_code
                and current.get("source_manifest_sha256") == stage_manifest_sha
                and _installed_enrollment_digest(installer, evidence["service_uid"], evidence["service_gid"])
                    == enrollment_sha):
            service_state = installer.service_boundary.inspect(stager.UNIT.encode("utf-8"))
            if service_state["registered"] or service_state["active"] or service_state["boot_enabled"]:
                raise sender.InstallError("rolled-back sender still has service state; recover before retry")
            hook_plan, hook_sha = hook.make_plan(
                _openpilot_root(installer, evidence), "install", bundle_manifest_sha256=bundle_sha,
                target_evidence_sha256=evidence_sha)
            if hook_plan["state"] not in {"absent", "installed"}:
                raise sender.InstallError("rolled-back capture hook state is not recognized")
            install_plan, install_sha, bundle = installer.plan_install(
                stage, stage_manifest_sha, evidence, evidence_sha, version_code)
            if (install_plan["operation"] != "install"
                    or install_plan["current_manifest_sha256"] != current_sha):
                raise sender.InstallError("rolled-back package state changed before explicit retry")
            candidate_sha = _candidate_state_sha(
                installer, bundle, evidence, evidence_sha, install_sha, version_code)
            activation_plan = installer._service_plan(
                "activate", candidate_sha, evidence_sha, stager.UNIT.encode("utf-8"), service_state)
            activation_sha = _sha(_canonical(activation_plan))
            plan = {
                "schema": 1, "product": sender.PRODUCT,
                "operation": "retry-exact-rolled-back-first-install",
                "bundle_manifest_sha256": bundle_sha,
                "stage_manifest_sha256": verified["stage_manifest_sha256"],
                "target_evidence_sha256": evidence_sha, "version_code": version_code,
                "current_manifest_sha256": current_sha,
                "install_plan_sha256": install_sha,
                "capture_hook_plan_sha256": hook_sha,
                "activation_plan_sha256": activation_sha,
                "enrollment_sha256": enrollment_sha,
                "lan_selection": lan_selection,
                "viewer_enrollment_export": (str(Path(enrollment_dir) / ENROLLMENT_EXPORT)
                                             if (Path(enrollment_dir) / ENROLLMENT_EXPORT).is_file() else None),
                "unit_sha256": _sha(stager.UNIT.encode("utf-8")),
                "readiness_timeout_seconds": sender.SENDER_READY_TIMEOUT_SECONDS,
                "boot_enable": False,
                "ui_process_restart": "never; use the supported parked UI lifecycle if the exact hook was newly installed",
                "private_enrollment_copied": False,
            }
            return plan, _sha(_canonical(plan)), {
                "stage": stage, "stage_manifest_sha256": stage_manifest_sha,
                "install_plan_sha256": install_sha, "supplied": supplied,
                "enrollment_sha256": enrollment_sha, "lan_selection": lan_selection,
                "hook_plan": hook_plan,
                "hook_plan_sha256": hook_sha, "activation_plan_sha256": activation_sha,
                "retry": True,
            }
        service = installer.service_status(evidence, evidence_sha)
        if (current.get("status") == "installed" and current.get("version_code") == version_code
                and current.get("source_manifest_sha256") == stage_manifest_sha
                and service.get("service") == "active" and service.get("boot_enabled") is False
                and _installed_enrollment_digest(installer, evidence["service_uid"], evidence["service_gid"])
                    == enrollment_sha
                and hook._inspect(_openpilot_root(installer, evidence))[0] == "installed"):
            plan = {
                "schema": 1, "product": sender.PRODUCT, "operation": "already-active-no-op",
                "bundle_manifest_sha256": bundle_sha, "target_evidence_sha256": evidence_sha,
                "current_manifest_sha256": current_sha, "version_code": version_code,
                "enrollment_sha256": enrollment_sha, "activation": "manual-only",
                "lan_selection": lan_selection,
                "boot_enable": False, "mutates_target": False,
            }
            return plan, _sha(_canonical(plan)), {"no_op": True}
        raise sender.InstallError("an existing sender install differs or is inactive; first-install flow refuses mutation")
    install_plan, install_sha, bundle = installer.plan_install(
        stage, stage_manifest_sha, evidence, evidence_sha, version_code)
    if install_plan["operation"] != "install" or install_plan["current_manifest_sha256"] is not None:
        raise sender.InstallError("combined parked flow accepts only a clean first WebRTC install; updates stay inactive")

    hook_plan, hook_sha = hook.make_plan(
        _openpilot_root(installer, evidence), "install", bundle_manifest_sha256=bundle_sha,
        target_evidence_sha256=evidence_sha)
    service_state = installer.service_boundary.inspect(stager.UNIT.encode("utf-8"))
    if service_state["registered"] or service_state["active"] or service_state["boot_enabled"]:
        raise sender.InstallError("sender service already exists; combined first-install flow refused")
    candidate_sha = _candidate_state_sha(installer, bundle, evidence, evidence_sha, install_sha, version_code)
    activation_plan = installer._service_plan(
        "activate", candidate_sha, evidence_sha, stager.UNIT.encode("utf-8"), service_state)
    activation_sha = _sha(_canonical(activation_plan))
    plan = {
        "schema": 1,
        "product": sender.PRODUCT,
        "operation": "fresh-parked-install-start",
        "bundle_manifest_sha256": bundle_sha,
        "stage_manifest_sha256": verified["stage_manifest_sha256"],
        "target_evidence_sha256": evidence_sha,
        "version_code": version_code,
        "install_plan_sha256": install_sha,
        "capture_hook_plan_sha256": hook_sha,
        "activation_plan_sha256": activation_sha,
        "enrollment_sha256": enrollment_sha,
        "lan_selection": lan_selection,
        "viewer_enrollment_export": (str(Path(enrollment_dir) / ENROLLMENT_EXPORT)
                                     if (Path(enrollment_dir) / ENROLLMENT_EXPORT).is_file() else None),
        "unit_sha256": _sha(stager.UNIT.encode("utf-8")),
        "readiness_timeout_seconds": sender.SENDER_READY_TIMEOUT_SECONDS,
        "boot_enable": False,
        "ui_process_restart": "never; use the supported parked UI lifecycle if the exact hook was newly installed",
        "private_enrollment_copied": True,
    }
    return plan, _sha(_canonical(plan)), {"stage": stage, "stage_manifest_sha256": stage_manifest_sha,
                                          "install_plan_sha256": install_sha, "supplied": supplied,
                                          "enrollment_sha256": enrollment_sha, "hook_plan": hook_plan,
                                          "hook_plan_sha256": hook_sha, "activation_plan_sha256": activation_sha}


def _rollback_fresh_install(installer, evidence, evidence_sha, openpilot_root, bundle_sha,
                            hook_was_absent: bool, installed: bool) -> list[str]:
    completed = []
    state = installer.service_boundary.inspect(stager.UNIT.encode("utf-8"))
    if state["registered"] or state["active"] or state["boot_enabled"]:
        return ["service-recovery-required; payload and hook retained"]
    if hook_was_absent:
        hook_state, _ = hook._inspect(Path(openpilot_root))
        if hook_state == "installed":
            hook_plan, hook_sha = hook.make_plan(
                Path(openpilot_root), "remove", bundle_manifest_sha256=bundle_sha,
                target_evidence_sha256=evidence_sha)
            hook.apply(Path(openpilot_root), "remove", hook_sha,
                       bundle_manifest_sha256=bundle_sha, target_evidence_sha256=evidence_sha)
            completed.append("pinned-hook-restored")
    if installed:
        remove_plan, remove_sha = installer.plan_remove(evidence, evidence_sha)
        installer.apply_remove(evidence, evidence_sha, remove_sha)
        completed.append("owned-payload-removed-private-state-retained")
    return completed


def run_deploy(installer: sender.SenderInstaller, bundle_root: Path, bundle_sha: str,
               evidence: dict, evidence_sha: str, version_code: int, enrollment_dir: Path,
               approved_plan_sha: str, *, interface: str | None = None,
               bind: str | None = None, scope: str | None = None) -> dict:
    plan, plan_sha, context = plan_deploy(installer, bundle_root, bundle_sha, evidence,
                                          evidence_sha, version_code, enrollment_dir,
                                          interface=interface, bind=bind, scope=scope,
                                          allow_initial_enrollment=False)
    if approved_plan_sha != plan_sha:
        raise sender.InstallError("approval digest does not match the complete install-hook-start plan")
    if context.get("no_op"):
        return {"result": "already-active-no-op", "mutations": False, "boot_enabled": False,
                "readiness": "previously-verified-loopback-process-and-CMIP"}
    if (installer.fs.stat(sender.DEST) is not None
            and not context.get("retry") and not context.get("activation_only")):
        raise sender.InstallError("sender destination changed after review; no deployment mutation made")
    installed = False
    openpilot_root = _openpilot_root(installer, evidence)
    hook_was_absent = context["hook_plan"].get("state") == "absent"
    phase = "inactive-package-placement"
    try:
        if not context.get("activation_only"):
            installer.apply_install(context["stage"], context["stage_manifest_sha256"], evidence,
                                    evidence_sha, version_code, context["install_plan_sha256"])
            installed = True
        phase = "private-enrollment-placement"
        if not context.get("retry") and not context.get("enrollment_already_installed"):
            for relative, data in sorted(context["supplied"].items()):
                installer.fs.write_new(f"{sender.DEST}/{relative}", data, 0o600,
                                       evidence["service_uid"], evidence["service_gid"])
        phase = "exact-capture-hook"
        if context["hook_plan"].get("operation") != "no-op":
            hook.apply(openpilot_root, "install", context["hook_plan_sha256"],
                       bundle_manifest_sha256=bundle_sha, target_evidence_sha256=evidence_sha)
        phase = "manual-service-start-and-readiness"
        _activation, activation_sha = installer.plan_activate(evidence, evidence_sha)
        if activation_sha != context["activation_plan_sha256"]:
            raise sender.InstallError("post-install activation plan changed after the combined review")
        result = installer.activate_service(evidence, evidence_sha, activation_sha)
        if result != "active-manual-only":
            raise sender.InstallError("sender did not reach the reviewed manual-only active state")
        return {"result": "active-manual-only", "readiness": "loopback-process-and-CMIP-only",
                "boot_enabled": False, "private_enrollment": "preserved-owner-only",
                "capture_hook": "installed" if hook_was_absent else "already-installed",
                "ui_process_restart_required": hook_was_absent,
                "ui_process_restarted": False, "media_frames_verified": False}
    except Exception as exc:
        try:
            rollback = _rollback_fresh_install(
                installer, evidence, evidence_sha, openpilot_root, bundle_sha,
                hook_was_absent, installed)
        except Exception as rollback_exc:
            rollback = [f"recovery-required:{type(rollback_exc).__name__}"]
        raise sender.InstallError(
            f"parked deployment failed during {phase}; rollback={','.join(rollback) or 'no mutation'}; "
            "private enrollment is retained") from exc


def interactive_deploy(installer: sender.SenderInstaller, bundle_root: Path, bundle_sha: str,
                       evidence: dict, evidence_sha: str, version_code: int,
                       enrollment_dir: Path, *, interface: str | None,
                       bind: str | None, scope: str | None,
                       input_fn, output_fn, interactive: bool) -> dict:
    """Review and apply a fresh parked deployment in one TTY invocation.

    The plan remains an explicit approval boundary: this helper displays the
    complete non-secret plan and proceeds only when the operator types its
    exact SHA-256. It never accepts piped/automated input.
    """
    if not interactive:
        raise sender.InstallError("install-and-start requires an interactive terminal for plan approval")
    plan, digest, _ = plan_deploy(installer, bundle_root, bundle_sha, evidence, evidence_sha,
                                  version_code, enrollment_dir, interface=interface,
                                  bind=bind, scope=scope)
    output_fn(json.dumps({"plan": plan, "approval_sha256": digest}, sort_keys=True))
    try:
        entered = input_fn("Type the exact approval_sha256 to install and start, or press Enter to cancel: ")
    except EOFError:
        raise sender.InstallError(
            "approval input ended; deployment was not run and first-use enrollment is retained") from None
    if not isinstance(entered, str) or not hmac.compare_digest(entered, digest):
        raise sender.InstallError(
            "plan approval did not match; deployment was not run and first-use enrollment is retained")
    return run_deploy(installer, bundle_root, bundle_sha, evidence, evidence_sha,
                      version_code, enrollment_dir, digest, interface=interface,
                      bind=bind, scope=scope)


def _cli(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "run", "install-and-start"))
    parser.add_argument("bundle_sha256")
    parser.add_argument("--target-evidence", type=Path, required=True)
    parser.add_argument("--target-evidence-sha256", required=True)
    parser.add_argument("--version-code", type=int, required=True)
    parser.add_argument("--enrollment-dir", type=Path, default=DEFAULT_ENROLLMENT_DIR,
                        help="private persistent enrollment directory (default: /data/5w-comma-mirror-webrtc-enrollment)")
    parser.add_argument("--interface", help="explicit private LAN interface for first-use enrollment")
    parser.add_argument("--bind", help="explicit private IPv4 address assigned to the selected interface")
    parser.add_argument("--scope", help="explicit private IPv4 subnet in CIDR notation")
    parser.add_argument("--approve-plan-sha256")
    args = parser.parse_args(argv)
    mutating = args.action in {"run", "install-and-start"}
    if sys.platform != "linux" or (mutating and os.geteuid() != 0):
        parser.error("target flow requires Linux; run requires root after explicit plan review")
    if mutating and not args.approve_plan_sha256:
        if args.action == "run":
            parser.error("run requires the exact reviewed combined plan digest")
    if args.action == "install-and-start" and args.approve_plan_sha256 is not None:
        parser.error("install-and-start accepts approval only through its interactive digest prompt")
    if args.action == "install-and-start" and not (sys.stdin.isatty() and sys.stdout.isatty()):
        parser.error("install-and-start requires a TTY so the exact plan digest can be reviewed and approved")
    if Path("/data").is_symlink() or not Path("/data").is_dir():
        parser.error("required AGNOS /data directory is missing or unsafe")
    try:
        evidence, evidence_sha = sender._read_evidence_cli(
            args.target_evidence, args.target_evidence_sha256)
        sender.validate_runtime_identity(evidence)
        bundle_root = Path(__file__).resolve().parents[1]
        bundle_verifier.verify(bundle_root, args.bundle_sha256)
        with sender.SafeRoot(Path("/data"), expected_uid=0, expected_gid=0) as fs:
            boundary = sender.SystemdProjectBoundary(evidence["systemctl_path"], evidence["systemctl_sha256"],
                                                       Path(evidence["unit_directory"]))
            installer = sender.SenderInstaller(fs, boundary)
            if args.action == "plan":
                plan, digest, _ = plan_deploy(installer, bundle_root, args.bundle_sha256,
                                              evidence, evidence_sha, args.version_code,
                                              args.enrollment_dir, interface=args.interface,
                                              bind=args.bind, scope=args.scope)
                print(json.dumps({"plan": plan, "approval_sha256": digest}, sort_keys=True))
            elif args.action == "run":
                result = run_deploy(installer, bundle_root, args.bundle_sha256,
                                    evidence, evidence_sha, args.version_code,
                                    args.enrollment_dir, args.approve_plan_sha256,
                                    interface=args.interface, bind=args.bind, scope=args.scope)
                print(json.dumps(result, sort_keys=True))
            else:
                result = interactive_deploy(
                    installer, bundle_root, args.bundle_sha256, evidence, evidence_sha,
                    args.version_code, args.enrollment_dir, interface=args.interface,
                    bind=args.bind, scope=args.scope, input_fn=input, output_fn=print,
                    interactive=sys.stdin.isatty() and sys.stdout.isatty())
                print(json.dumps(result, sort_keys=True))
    except (sender.InstallError, OSError, ValueError) as exc:
        print(f"parked sender flow refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
