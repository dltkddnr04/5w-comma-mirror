"""Read-only AGNOS discovery and sender systemd unit helpers.

These helpers only inspect the device and render unit text. The provisioning
orchestrator owns file changes, systemctl mutations, and rollback.
"""

from __future__ import annotations

from contextlib import contextmanager
import ipaddress
import os
import pwd
import shlex
import shutil
import socket
import struct
import subprocess
import sys
from pathlib import Path
from typing import Iterable


SENDER_UNIT_NAME = "5w-comma-mirror.service"
SYSTEMD_UNIT_PATH = Path("/etc/systemd/system") / SENDER_UNIT_NAME
SYSTEMD_UNIT_DIR = SYSTEMD_UNIT_PATH.parent
COMMA_SERVICE = "comma.service"
DEFAULT_OPENPILOT_ROOTS = (
    Path("/data/openpilot"),
    Path("/data/zoompilot"),
)
AGNOS_PYTHON = Path("/usr/local/venv/bin/python")
PREVIEW2_MODULE_BLOBS = {
    "__init__.py": "5aa6818b14cfcf00933e784015c992732a7b7cc7",
    "discovery.py": "6103cad51a04e4744c170e0c2e379cf8a1b27eb5",
    "frame_sender.py": "e3c660bbedb368f28b71971662ac004803e59a82",
}
PREVIEW2_CAPTURE_HELPER_BLOB = "3bf5e6f36c68204b4c5d4b67f257d7d37dcb37c4"
PREVIEW3_MODULE_BLOBS = {
    "__init__.py": "5aa6818b14cfcf00933e784015c992732a7b7cc7",
    "discovery.py": "3a6b430388a70d03826702764f65cb9f0991b4f0",
    "frame_sender.py": "5570d833d4792ce20ccaba6979bc7b47d98d30cd",
    "web_viewer.py": "f7201634aa9b4ada51836fcb7f504e3398673c76",
}
PREVIEW3_CAPTURE_HELPER_BLOB = "2269f6aa97b5a59758664f9509f93b310f460146"


def _run(args: list[str], *, timeout: float = 5.0) -> subprocess.CompletedProcess[str] | None:
    """Run a bounded read-only system command; absent tools are not fatal."""
    try:
        return subprocess.run(
            args, check=False, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _service_properties() -> dict[str, str]:
    result = _run(["systemctl", "show", COMMA_SERVICE, "--property=User", "--property=ExecStart", "--property=WorkingDirectory"])
    if result is None or result.returncode != 0:
        return {}
    properties: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            properties[key] = value
    return properties


def get_ui_user(checkout: Path | None = None) -> tuple[str, int, Path]:
    """Resolve the account running comma.service, falling back to checkout owner.

    Returns `(username, uid, home_directory)`. Empty `User=` in a systemd unit
    means systemd's default root account, so ownership is used as the safer
    source for an application checkout when available.
    """
    service_user = _service_properties().get("User", "").strip()
    account = None
    if service_user:
        try:
            account = pwd.getpwnam(service_user)
        except KeyError as exc:
            raise ValueError(f"comma.service names unknown account {service_user!r}") from exc
    if account is None:
        owner_path = checkout
        if owner_path is None:
            owner_path = next((path for path in DEFAULT_OPENPILOT_ROOTS if path.exists()), None)
        if owner_path is not None:
            try:
                account = pwd.getpwuid(owner_path.stat().st_uid)
            except (OSError, KeyError):
                account = None
    if account is None:
        raise ValueError("could not identify the ZoomPilot UI account from comma.service or checkout ownership")
    if account.pw_uid == 0:
        raise ValueError("refusing to provision the sender under root; comma.service must run as an unprivileged UI account")
    return account.pw_name, account.pw_uid, Path(account.pw_dir)


def _is_checkout(root: Path) -> bool:
    """A supported renderer checkout has the pinned target tree in place."""
    return (root / "openpilot/system/ui/lib/application.py").is_file()


def _service_checkout_hints(properties: dict[str, str]) -> Iterable[Path]:
    """Extract checkout roots from systemd's rendered ExecStart/WorkingDirectory."""
    working = properties.get("WorkingDirectory", "")
    if working.startswith("/"):
        yield Path(working)
    # systemctl prints ExecStart as `... path=/x ; argv[]=/x ...`; inspect all
    # absolute path tokens and retain only parent directories that look useful.
    exec_start = properties.get("ExecStart", "")
    for token in exec_start.replace("{", " ").replace("}", " ").split():
        token = token.strip(";,[]")
        if token.startswith("/"):
            candidate = Path(token)
            if candidate.name in {"launch_openpilot.sh", "launch.sh"}:
                yield candidate.parent
            elif candidate.is_dir():
                yield candidate


def discover_openpilot_root(override: str | Path | None = None) -> Path:
    """Find one supported ZoomPilot checkout or fail on zero/multiple matches.

    `ZOOMPILOT_OPENPILOT_ROOT` / `ZOOMPILOT_OPENPILOT_DIR` are accepted as
    explicit overrides. The normal AGNOS location is `/data/openpilot`.
    """
    explicit = override or os.environ.get("ZOOMPILOT_OPENPILOT_ROOT") or os.environ.get("ZOOMPILOT_OPENPILOT_DIR")
    if explicit is not None:
        candidate = Path(explicit).expanduser()
        if not candidate.is_absolute():
            raise ValueError("ZoomPilot checkout override must be an absolute path")
        candidate = candidate.resolve()
        if not _is_checkout(candidate):
            raise ValueError(f"ZoomPilot checkout override has no openpilot/system/ui/lib/application.py: {candidate}")
        return candidate

    properties = _service_properties()
    candidates = [*DEFAULT_OPENPILOT_ROOTS, *_service_checkout_hints(properties)]
    found: dict[Path, None] = {}
    for path in candidates:
        try:
            resolved = path.resolve()
            if _is_checkout(resolved):
                found[resolved] = None
        except OSError:
            continue
    if not found:
        raise ValueError("no ZoomPilot checkout found; pass an explicit checkout path")
    if len(found) != 1:
        listing = ", ".join(str(path) for path in sorted(found))
        raise ValueError(f"multiple ZoomPilot checkouts found ({listing}); pass an explicit checkout path")
    return next(iter(found))


def _python_from_service(properties: dict[str, str]) -> Path | None:
    """Return an absolute Python executable explicitly present in ExecStart."""
    exec_start = properties.get("ExecStart", "")
    # systemctl's structured representation includes `path=` and `argv[]=`;
    # prioritize those executable fields, then inspect shell-like commands.
    for marker in ("path=", "argv[]="):
        if marker in exec_start:
            token = exec_start.split(marker, 1)[1].split(";", 1)[0].strip().split()[0].strip("{}[];,\"")
            path = Path(token)
            if path.is_absolute() and "python" in path.name.lower():
                return path
    try:
        tokens = shlex.split(exec_start)
    except ValueError:
        tokens = []
    for token in tokens:
        candidate = Path(token.strip("{}[];,\""))
        if candidate.is_absolute() and "python" in candidate.name.lower():
            return candidate
    return None


def resolve_python(root: Path, ui_user: str | None = None) -> str:
    """Resolve the Python runtime used by the UI, preferring its live service."""
    properties = _service_properties()
    service_python = _python_from_service(properties)
    candidates = [service_python, AGNOS_PYTHON, root / ".venv/bin/python", root / "venv/bin/python", Path(sys.executable)]
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate is None:
            continue
        # Preserve the virtualenv symlink path: resolving it can bypass the
        # environment's interpreter configuration and package search path.
        path = Path(os.path.abspath(candidate))
        if path in seen:
            continue
        seen.add(path)
        if path.is_file() and os.access(path, os.X_OK):
            # On-device dependency checks are performed separately so discovery
            # remains useful even when Pillow/NumPy still need to be installed.
            return str(path)
    raise ValueError("could not locate the ZoomPilot Python runtime (expected /usr/local/venv/bin/python)")


def check_capture_dependencies(python: str, ui_user: str | None = None) -> dict[str, bool]:
    """Import NumPy and Pillow.Image in the UI account's selected interpreter."""
    script = (
        "import json, numpy; from PIL import Image; "
        "print(json.dumps({'numpy': numpy.__version__, 'pillow': Image.__name__}))"
    )
    command = [python, "-c", script]
    if os.geteuid() == 0:
        if ui_user is None:
            ui_user = get_ui_user()[0]
        if ui_user == "root":
            raise ValueError("refusing to check capture dependencies as root")
        runuser = shutil.which("runuser")
        if runuser is None:
            return {"numpy": False, "pillow": False}
        command = [runuser, "-u", ui_user, "--", *command]
    result = _run(command, timeout=10.0)
    if result is None or result.returncode != 0:
        return {"numpy": False, "pillow": False}
    try:
        import json
        values = json.loads(result.stdout.strip())
    except (ValueError, TypeError):
        return {"numpy": False, "pillow": False}
    return {"numpy": bool(values.get("numpy")), "pillow": bool(values.get("pillow"))}


def _ipv4(interface: str) -> str | None:
    """Read an interface IPv4 address with Linux ioctl, avoiding `ip` parsing."""
    if not interface or len(interface.encode("utf-8")) > 15:
        return None
    try:
        import fcntl
        request = struct.pack("256s", interface.encode("utf-8"))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            response = fcntl.ioctl(sock.fileno(), 0x8915, request)  # SIOCGIFADDR
        address = socket.inet_ntoa(response[20:24])
        ip = ipaddress.IPv4Address(address)
        rfc1918 = any(ip in ipaddress.IPv4Network(network) for network in (
            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        ))
        return address if rfc1918 else None
    except (ImportError, OSError, ValueError):
        return None


def detect_wifi_interface(override: str | None = None) -> dict[str, str]:
    """Return a currently addressed wireless interface as `{name, ipv4}`.

    Ambiguous wireless interfaces require an explicit interface name. The
    selected address must be private IPv4 because the viewer server rejects
    public and non-IPv4 binds.
    """
    net_root = Path("/sys/class/net")
    if not net_root.is_dir():
        raise OSError("Linux network interface discovery is unavailable")
    wireless: list[str] = []
    for entry in sorted(net_root.iterdir()):
        if entry.name == "lo":
            continue
        if (entry / "wireless").exists() or (entry / "phy80211").exists():
            wireless.append(entry.name)
    if override:
        if override not in wireless:
            raise ValueError(f"interface {override!r} is not a detected Wi-Fi interface")
        address = _ipv4(override)
        if address is None:
            raise ValueError(f"Wi-Fi interface {override!r} has no private IPv4 address")
        return {"name": override, "ipv4": address}
    addressed = [(name, address) for name in wireless if (address := _ipv4(name)) is not None]
    if not addressed:
        raise ValueError("no addressed Wi-Fi interface found; pass an explicit interface after connecting Wi-Fi")
    if len(addressed) != 1:
        names = ", ".join(name for name, _address in addressed)
        raise ValueError(f"multiple addressed Wi-Fi interfaces found ({names}); pass an explicit interface")
    name, address = addressed[0]
    return {"name": name, "ipv4": address}


def check_systemd_ready() -> bool:
    """Require comma four, running systemd and a supported service-unit mount.

    This function does not mutate system files. The caller can fail before its
    transaction if the stock AGNOS image does not permit local unit registration.
    """
    if not Path("/usr/comma/boot.sh").is_file() or not Path("/usr/comma/apt_setup.sh").is_file():
        raise OSError("the expected AGNOS boot and package setup files are missing")
    model = Path("/sys/firmware/devicetree/base/model")
    if not model.is_file() or b"mici" not in model.read_bytes().lower():
        raise OSError("the device tree does not identify a comma four (mici)")
    systemctl = shutil.which("systemctl")
    if systemctl is None or not Path("/run/systemd/system").exists():
        raise OSError("systemd is not running on this device")
    state = _run([systemctl, "is-system-running"])
    if state is None or state.returncode not in (0, 1) or state.stdout.strip() not in {"running", "degraded"}:
        detail = state.stdout.strip() if state else "systemctl unavailable"
        raise OSError(f"systemd is not ready ({detail})")
    if not SYSTEMD_UNIT_DIR.is_dir():
        raise OSError(f"systemd unit directory is missing: {SYSTEMD_UNIT_DIR}")
    if _unit_mount_read_only():
        _require_agnos_root_mount()
    return True


def _unit_mount_read_only() -> bool:
    return bool(os.statvfs(SYSTEMD_UNIT_DIR).f_flag & os.ST_RDONLY)


def _require_agnos_root_mount() -> None:
    info = _run(["findmnt", "-rn", "-o", "TARGET,FSTYPE", "-T", str(SYSTEMD_UNIT_DIR)])
    if info is None or info.returncode != 0 or info.stdout.split() != ["/", "ext4"]:
        raise OSError("the service directory is read-only on an unsupported mount")


@contextmanager
def writable_unit_mount():
    """Permit temporary writes to our systemd unit and enablement on AGNOS ext4."""
    check_systemd_ready()
    if not _unit_mount_read_only():
        yield
        return
    if os.geteuid() != 0:
        raise OSError("root is required to install or remove the sender unit")
    try:
        remount = _run(["mount", "-o", "rw,remount", "/"], timeout=15)
        if remount is None or remount.returncode != 0 or _unit_mount_read_only():
            raise OSError("could not temporarily make the AGNOS service directory writable")
        yield
    finally:
        # Attempt restoration even if the initial command failed after mounting.
        if not _unit_mount_read_only():
            for _attempt in range(2):
                _run(["mount", "-o", "ro,remount", "/"], timeout=15)
                if _unit_mount_read_only():
                    break
            else:
                raise OSError("could not restore the AGNOS read-only root mount")


def sender_unit_path() -> Path:
    """Return the managed system service unit path."""
    return SYSTEMD_UNIT_PATH


def sender_unit_text(
    *,
    python: str,
    user: str,
    state_dir: Path,
    interface: str,
    viewer_host: str | None = None,
) -> str:
    """Render a system unit that runs the bounded sender as the UI account."""
    if not Path(python).is_absolute():
        raise ValueError("sender Python executable must be an absolute path")
    if not user or any(char in user for char in "\n\r"):
        raise ValueError("sender account must be a non-empty single-line username")
    state_dir = Path(state_dir).resolve()
    if viewer_host and interface:
        raise ValueError("choose either a Wi-Fi interface or a fixed viewer host")
    if not interface and not viewer_host:
        raise ValueError("a Wi-Fi interface or fixed private viewer host is required")
    if viewer_host:
        try:
            host_ip = ipaddress.IPv4Address(viewer_host)
        except ipaddress.AddressValueError as exc:
            raise ValueError("fixed viewer host must be a private IPv4 address") from exc
        if not any(host_ip in ipaddress.IPv4Network(network) for network in (
            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        )):
            raise ValueError("fixed viewer host must be an RFC1918 IPv4 address")
    address = ["--viewer-host", viewer_host] if viewer_host else ["--viewer-interface", interface]
    args = [python, "-m", "comma.frame_sender", *address, "--discovery"]
    exec_start = " ".join(shlex.quote(arg) for arg in args)
    return (
        "[Unit]\n"
        "Description=5W Comma Mirror frame sender\n"
        "Wants=network-online.target\n"
        "After=network-online.target boot.service comma.service\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={user}\n"
        f"WorkingDirectory={state_dir}\n"
        f"Environment=PYTHONPATH={state_dir}\n"
        "Environment=PYTHONDONTWRITEBYTECODE=1\n"
        f"EnvironmentFile={state_dir}/secrets.env\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        "NoNewPrivileges=true\n"
        "PrivateTmp=true\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def sender_unit_text_preview2(
    *,
    python: str,
    user: str,
    state_dir: Path,
    interface: str,
    viewer_host: str | None = None,
) -> str:
    """Render the exact preview.2 unit for safe migration/rollback checks."""
    if not Path(python).is_absolute():
        raise ValueError("sender Python executable must be an absolute path")
    if not user or any(char in user for char in "\n\r"):
        raise ValueError("sender account must be a non-empty single-line username")
    state_dir = Path(state_dir).resolve()
    if viewer_host and interface:
        raise ValueError("choose either a Wi-Fi interface or a fixed viewer host")
    if not interface and not viewer_host:
        raise ValueError("a Wi-Fi interface or fixed private viewer host is required")
    if viewer_host:
        host_ip = ipaddress.IPv4Address(viewer_host)
        if not any(host_ip in ipaddress.IPv4Network(network) for network in (
            "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
        )):
            raise ValueError("fixed viewer host must be an RFC1918 IPv4 address")
    address = ["--viewer-host", viewer_host] if viewer_host else ["--viewer-interface", interface]
    args = [python, "-m", "comma.frame_sender", *address, "--discovery"]
    exec_start = " ".join(shlex.quote(arg) for arg in args)
    return (
        "[Unit]\n"
        "Description=5W Comma Mirror frame sender\n"
        "Wants=network-online.target\n"
        "After=network-online.target boot.service comma.service\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={user}\n"
        f"WorkingDirectory={state_dir}\n"
        f"Environment=PYTHONPATH={state_dir}\n"
        "Environment=PYTHONDONTWRITEBYTECODE=1\n"
        f"EnvironmentFile={state_dir}/secrets.env\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        "NoNewPrivileges=true\n"
        "PrivateTmp=true\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
