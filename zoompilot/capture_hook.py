"""Fail-safe, opt-in raw UI capture hook for the pinned ZoomPilot renderer.

The renderer callback only offers a frame to the private AF_UNIX adapter when
the exact owner-only sender approval marker was present at module import.
Encoding, network transport, and sender lifecycle stay outside this hook.
"""

from __future__ import annotations

import atexit
import json
import os
from pathlib import Path
import stat
import time


_RAW_UI_APPROVAL = Path("/data/5w-comma-mirror-webrtc/private/approved")
_RAW_UI_FIXED_SOCKET = "/data/5w-comma-mirror-webrtc/private/ui.sock"
_RAW_UI_ENV = "ZOOMPILOT_RAW_UI_IPC"
_RAW_UI_SOCKET_ENV = "ZOOMPILOT_RAW_UI_IPC_SOCKET"
_ERROR_INTERVAL_SECONDS = 60.0


def _load_managed_raw_ui_socket(marker_path: Path = _RAW_UI_APPROVAL) -> str | None:
    """Load the reviewed manual-only admission marker once, without following links."""
    descriptor = -1
    try:
        descriptor = os.open(marker_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                             | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
        info = os.fstat(descriptor)
        if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid() or info.st_size > 4096):
            return None
        chunks, remaining = [], 4097
        while remaining:
            chunk = os.read(descriptor, min(4096, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > 4096:
            return None
        value = json.loads(raw.decode("utf-8"))
        required = {"schema", "product", "activation_plan_sha256", "target_evidence_sha256",
                    "unit_sha256", "boot_enable"}
        digest = lambda item: (isinstance(item, str) and len(item) == 64
                               and all(c in "0123456789abcdef" for c in item))
        if (not isinstance(value, dict) or set(value) != required
                or type(value.get("schema")) is not int or value["schema"] != 1
                or value.get("product") != "5w-comma-mirror-webrtc"
                or value.get("boot_enable") is not False
                or not all(digest(value.get(name)) for name in
                           ("activation_plan_sha256", "target_evidence_sha256", "unit_sha256"))
                or raw != (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()):
            return None
        return _RAW_UI_FIXED_SOCKET
    except (OSError, ValueError, TypeError):
        return None
    finally:
        if descriptor >= 0:
            os.close(descriptor)


_MANAGED_RAW_UI_SOCKET = _load_managed_raw_ui_socket()
_raw_adapter = None
_raw_adapter_error = False
_last_error_at: float | None = None


def _raw_ui_socket_path() -> str | None:
    # Environment activation is reserved for isolated development fixtures.
    # Product activation comes only from the fixed owner-only approval marker.
    if os.environ.get(_RAW_UI_ENV) == "1":
        path = os.environ.get(_RAW_UI_SOCKET_ENV, "")
        return path if path and os.path.isabs(path) else None
    return _MANAGED_RAW_UI_SOCKET


def _capture_raw_ipc(read_screen) -> None:
    global _raw_adapter, _raw_adapter_error, _last_error_at
    if _raw_adapter_error:
        return
    try:
        path = _raw_ui_socket_path()
        if not path:
            return
        if _raw_adapter is None:
            try:
                from .zoompilot_raw_ipc import UiFrameSourceAdapter
            except ImportError:
                try:
                    from .ui_source import UiFrameSourceAdapter
                except ImportError:
                    from zoompilot_raw_ipc import UiFrameSourceAdapter
            adapter = UiFrameSourceAdapter(path, initially_active=False)
            adapter.start()
            _raw_adapter = adapter
            atexit.register(adapter.close)
        _raw_adapter.capture_if_active(read_screen)
    except Exception:
        # Preserve the renderer's fail-safe path and emit only a fixed enum.
        _raw_adapter_error = True
        now = time.monotonic()
        if _last_error_at is None or now - _last_error_at >= _ERROR_INTERVAL_SECONDS:
            _last_error_at = now
            try:
                print("Comma Mirror raw UI capture unavailable")
            except Exception:
                pass


def capture(read_screen) -> None:
    """Offer a raw frame only after explicit local approval and receiver demand."""
    try:
        if _raw_ui_socket_path() is not None:
            _capture_raw_ipc(read_screen)
    except Exception:
        # This optional feature must never escape into ZoomPilot's render loop.
        return
