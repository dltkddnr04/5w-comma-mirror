"""Optional, on-demand raw-IPC or legacy JPEG renderer bridge.

This module is copied into openpilot's UI package by install_capture.py. The
render thread makes at most one bounded copy when a receiver is waiting. Raw
IPC activation is read once from the exact sender approval marker; otherwise
the legacy JPEG publisher requires its loopback URL and bearer token. JPEG
encoding and HTTP I/O run in a daemon thread.
"""

from __future__ import annotations

import io
import atexit
import http.client
import ipaddress
import json
import os
import queue
import stat
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit


_MANAGED_CONFIG = Path("/data/5w-comma-mirror/capture.json")
_RAW_UI_APPROVAL = Path("/data/5w-comma-mirror-webrtc/private/approved")
_RAW_UI_FIXED_SOCKET = "/data/5w-comma-mirror-webrtc/private/ui.sock"


_SETTINGS_ERROR = "configuration_missing"


def _capture_settings() -> tuple[str, str]:
  """Read persistent user config from the background worker."""
  global _SETTINGS_ERROR
  _SETTINGS_ERROR = "configuration_missing"
  url = os.environ.get("ZOOMPILOT_CAPTURE_URL", "")
  token = os.environ.get("ZOOMPILOT_CAPTURE_TOKEN", "")
  if url and token:
    if len(url) > 512 or len(token) > 512:
      _SETTINGS_ERROR = "configuration_rejected"
      return "", ""
    _SETTINGS_ERROR = "none"
    return url.rstrip("/"), token
  override = os.environ.get("ZOOMPILOT_CAPTURE_CONFIG")
  if override:
    config_path = Path(override).expanduser()
  else:
    config_path = _MANAGED_CONFIG
    if not config_path.exists():
      config_path = Path.home() / ".config/zoompilot/capture.json"
  try:
    metadata = config_path.lstat()
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077
        or metadata.st_uid != os.getuid() or metadata.st_size > 4096):
      _SETTINGS_ERROR = "configuration_rejected"
      return url.rstrip("/"), token
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
      _SETTINGS_ERROR = "configuration_rejected"
      return url.rstrip("/"), token
    if not url and isinstance(config.get("url"), str):
      url = config["url"]
    if not token and isinstance(config.get("token"), str):
      token = config["token"]
  except FileNotFoundError:
    pass
  except (OSError, ValueError):
    _SETTINGS_ERROR = "configuration_rejected"
  if url and token:
    if len(url) > 512 or len(token) > 512:
      _SETTINGS_ERROR = "configuration_rejected"
      return "", ""
    _SETTINGS_ERROR = "none"
  return url.rstrip("/"), token


_INTEREST_POLL_SECONDS = 0.4
_LEGACY_CAPTURE_FPS = 5
_MAX_CAPTURE_FPS = 20
_DIAGNOSTIC_INTERVAL_SECONDS = 5.0
_JPEG_QUALITY = 82
_MAX_WIDTH = 3840
_MAX_HEIGHT = 2160
_MAX_PIXELS = 8_294_400
_frames: queue.Queue = queue.Queue(maxsize=1)
_lock = threading.Lock()
_interested = False
_requested_fps = _LEGACY_CAPTURE_FPS
_last_interest_check = 0.0
_last_capture_time = 0.0
_worker_started = False
_MAX_COUNTER = 2_147_483_647
_MAX_JPEG_BYTES = 8 * 1024 * 1024
_RAW_UI_ENV = "ZOOMPILOT_RAW_UI_IPC"
_RAW_UI_SOCKET_ENV = "ZOOMPILOT_RAW_UI_IPC_SOCKET"
_raw_adapter = None
_raw_adapter_error = False


def _load_managed_raw_ui_socket(marker_path: Path = _RAW_UI_APPROVAL) -> str | None:
  """Load the installer's explicit activation marker once, never per frame."""
  descriptor = -1
  try:
    descriptor = os.open(marker_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0))
    info = os.fstat(descriptor)
    if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_uid != os.getuid() or info.st_size > 4096):
      return None
    chunks = []
    remaining = 4097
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
    digest = lambda item: isinstance(item, str) and len(item) == 64 and all(c in "0123456789abcdef" for c in item)
    if (not isinstance(value, dict) or set(value) != required
        or type(value.get("schema")) is not int or value["schema"] != 1
        or value.get("product") != "5w-comma-mirror-webrtc"
        or value.get("boot_enable") is not False
        or not all(digest(value.get(name)) for name in
                   ("activation_plan_sha256", "target_evidence_sha256", "unit_sha256"))
        or raw != (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")):
      return None
    return _RAW_UI_FIXED_SOCKET
  except (OSError, ValueError, TypeError):
    return None
  finally:
    if descriptor >= 0:
      os.close(descriptor)


_MANAGED_RAW_UI_SOCKET = _load_managed_raw_ui_socket()


def _raw_ui_socket_path() -> str | None:
  # Environment activation remains a local development/test override. The
  # installed sender config is fixed-path and loaded once, outside rendering.
  if os.environ.get(_RAW_UI_ENV) == "1":
    path = os.environ.get(_RAW_UI_SOCKET_ENV, "")
    return path if path and os.path.isabs(path) else None
  return _MANAGED_RAW_UI_SOCKET
_last_diagnostic_time = 0.0
_last_error_print_time = 0.0
_last_printed_error = "none"
_capture_window_start = 0.0
_capture_window_count = 0
_DIAGNOSTICS = {
  "version": 1,
  "loads": 0, "load_errors": 0, "calls": 0,
  "interest_checks": 0, "interest_true": 0, "interest_errors": 0,
  "captures": 0, "capture_errors": 0, "dropped": 0,
  "encoded": 0, "encode_errors": 0, "uploaded": 0, "upload_errors": 0,
  "diagnostic_errors": 0,
  "load_ms": 0.0, "interest_ms": 0.0, "copy_ms": 0.0,
  "encode_ms": 0.0, "upload_ms": 0.0, "diagnostics_ms": 0.0,
  "width": 0, "height": 0, "pixel_count": 0, "jpeg_bytes": 0,
  "capture_fps": 0.0, "error_code": "none",
}

_URL = ""
_TOKEN = ""
_BASE_PATH = ""
_host = ""
_PORT = None
_CAPTURE_ENABLED = False

_ERROR_CODES = {
  "none", "configuration_missing", "configuration_rejected", "invalid_url",
  "interest_http", "screen_read", "frame_dimensions", "frame_layout",
  "frame_copy", "queue", "encoder_dependency", "encoder", "publish_http",
  "diagnostics_http",
}
_COUNTER_FIELDS = {
  "loads", "load_errors", "calls", "interest_checks", "interest_true",
  "interest_errors", "captures", "capture_errors", "dropped", "encoded",
  "encode_errors", "uploaded", "upload_errors", "diagnostic_errors",
}
_INT_FIELDS = _COUNTER_FIELDS | {"width", "height", "pixel_count", "jpeg_bytes"}
_FLOAT_FIELDS = {
  "load_ms", "interest_ms", "copy_ms", "encode_ms", "upload_ms",
  "diagnostics_ms", "capture_fps",
}


def _diag_count(field: str, increment: int = 1) -> None:
  with _lock:
    _DIAGNOSTICS[field] = min(_MAX_COUNTER, _DIAGNOSTICS[field] + max(0, increment))


def _diag_update(**values) -> None:
  with _lock:
    for field, value in values.items():
      if field in _INT_FIELDS and isinstance(value, int):
        _DIAGNOSTICS[field] = max(0, min(_MAX_COUNTER, value))
      elif field in _FLOAT_FIELDS and isinstance(value, (int, float)):
        _DIAGNOSTICS[field] = round(max(0.0, min(60_000.0, float(value))), 2)
      elif field == "error_code" and value in _ERROR_CODES:
        _DIAGNOSTICS[field] = value


def _mark_error(code: str, counter: str) -> None:
  global _last_error_print_time, _last_printed_error
  if code not in _ERROR_CODES or code == "none":
    code = "encoder"
  _diag_count(counter)
  _diag_update(error_code=code)
  now = time.monotonic()
  with _lock:
    should_print = code != _last_printed_error or now - _last_error_print_time >= 60.0
    if should_print:
      _last_printed_error = code
      _last_error_print_time = now
  if should_print:
    # Fixed enum only: never include URL, token, path, exception, or traceback.
    print(f"ZoomPilot capture diagnostic: {code}")


def _diagnostic_snapshot() -> dict:
  with _lock:
    return dict(_DIAGNOSTICS)


def _configure_capture() -> None:
  """Load private user config and validate loopback target off the UI thread."""
  global _URL, _TOKEN, _BASE_PATH, _host, _PORT, _CAPTURE_ENABLED
  started = time.monotonic()
  _diag_count("loads")
  _URL, _TOKEN = _capture_settings()
  _diag_update(load_ms=(time.monotonic() - started) * 1000)
  if not _URL or not _TOKEN:
    _mark_error(_SETTINGS_ERROR, "load_errors")
    return
  try:
    parsed_url = urlsplit(_URL)
    _host = parsed_url.hostname or ""
    loopback = _host.lower() == "localhost" or ipaddress.ip_address(_host).is_loopback
    _PORT = (parsed_url.port or 80) if parsed_url.scheme == "http" else None
  except ValueError:
    _mark_error("invalid_url", "load_errors")
    return
  _BASE_PATH = parsed_url.path.rstrip("/")
  _CAPTURE_ENABLED = bool(
    _URL and _TOKEN and parsed_url.scheme == "http" and loopback
    and _PORT is not None
    and not parsed_url.username and not parsed_url.password
    and not parsed_url.query and not parsed_url.fragment
  )
  if not _CAPTURE_ENABLED:
    _mark_error("invalid_url", "load_errors")


def _request(path: str, *, method: str = "GET", body: bytes | None = None,
             content_type="application/json", captured_ns: int | None = None):
  # A direct HTTPConnection bypasses system proxy settings and never follows
  # redirects, keeping the bearer token on loopback only.
  connection = http.client.HTTPConnection(_host, _PORT, timeout=0.5)
  try:
    headers = {
      "Authorization": f"Bearer {_TOKEN}", "Content-Type": content_type,
      "Cache-Control": "no-store",
    }
    if captured_ns is not None:
      headers["X-Capture-Monotonic-Ns"] = str(captured_ns)
    connection.request(method, _BASE_PATH + path, body=body, headers=headers)
    response = connection.getresponse()
    return response.status, response.read(4096)
  finally:
    connection.close()


def _check_interest(now: float) -> bool:
  global _interested, _last_interest_check, _requested_fps, _last_capture_time
  with _lock:
    if now - _last_interest_check < _INTEREST_POLL_SECONDS:
      return _interested
    _last_interest_check = now
  started = time.monotonic()
  fps = _LEGACY_CAPTURE_FPS
  _diag_count("interest_checks")
  try:
    status, payload = _request("/v1/capture/interest")
    interested = False
    if status == 200:
      value = json.loads(payload.decode("utf-8"))
      interested = isinstance(value, dict) and value.get("interested") is True
      if interested and type(value.get("fps")) is int:
        fps = max(0, min(_MAX_CAPTURE_FPS, value["fps"]))
        interested = fps > 0
    else:
      _mark_error("interest_http", "interest_errors")
  except Exception:
    interested = False
    _mark_error("interest_http", "interest_errors")
  _diag_update(interest_ms=(time.monotonic() - started) * 1000)
  if interested:
    _diag_count("interest_true")
  with _lock:
    if interested != _interested or fps != _requested_fps:
      _last_capture_time = 0.0
    _interested = interested
    _requested_fps = fps
    return _interested


def capture(read_screen) -> None:
  """Queue the latest screen only while an authenticated client is waiting."""
  global _worker_started, _last_capture_time, _capture_window_start, _capture_window_count
  if _raw_ui_socket_path() is not None or os.environ.get(_RAW_UI_ENV) == "1":
    _capture_raw_ipc(read_screen)
    return
  _diag_count("calls")
  if not _worker_started:
    start_failed = False
    with _lock:
      if not _worker_started:
        try:
          threading.Thread(target=_worker, name="zoompilot-frame-capture", daemon=True).start()
          _worker_started = True
        except Exception:
          start_failed = True
    if start_failed:
      _mark_error("encoder", "capture_errors")
      return
  with _lock:
    interested = _interested
    now = time.monotonic()
    interval = 1.0 / max(1, _requested_fps)
    if interested and (_last_capture_time == 0 or now - _last_capture_time >= interval):
      if _last_capture_time:
        _last_capture_time += int((now - _last_capture_time) / interval) * interval
      else:
        _last_capture_time = now
    else:
      interested = False
  if not interested:
    return
  captured_ns = time.monotonic_ns()
  capture_started = captured_ns / 1_000_000_000
  try:
    screen = read_screen()
  except Exception:
    _mark_error("screen_read", "capture_errors")
    return
  try:
    shape = screen.shape
    if len(shape) != 3 or shape[2] != 4 or str(screen.dtype) != "uint8":
      _mark_error("frame_layout", "capture_errors")
      return
    height, width = int(shape[0]), int(shape[1])
    if (width < 1 or height < 1 or width > _MAX_WIDTH or height > _MAX_HEIGHT
        or width * height > _MAX_PIXELS):
      _mark_error("frame_dimensions", "capture_errors")
      return
  except Exception:
    _mark_error("frame_layout", "capture_errors")
    return
  try:
    # raylib's CPU framebuffer is mutable and reused by the next frame.
    snapshot = screen.copy()
  except Exception:
    _mark_error("frame_copy", "capture_errors")
    return
  now = time.monotonic()
  elapsed_ms = (now - capture_started) * 1000
  with _lock:
    if _capture_window_start == 0.0 or now - _capture_window_start >= 5.0:
      _capture_window_start = now
      _capture_window_count = 0
    _capture_window_count += 1
    window_elapsed = max(interval, now - _capture_window_start)
    fps = (_capture_window_count - 1) / window_elapsed
  _diag_count("captures")
  _diag_update(width=width, height=height, pixel_count=width * height,
               copy_ms=elapsed_ms, capture_fps=fps)
  try:
    try:
      _frames.put_nowait((captured_ns, snapshot))
    except queue.Full:
      # Replace a queued stale frame with the newest renderer state.
      _frames.get_nowait()
      _frames.task_done()
      _diag_count("dropped")
      _frames.put_nowait((captured_ns, snapshot))
  except Exception:
    _mark_error("queue", "capture_errors")
    return


def _capture_raw_ipc(read_screen) -> None:
  """Opt-in private UI IPC path; the existing JPEG branch remains the default."""
  global _raw_adapter, _raw_adapter_error
  if _raw_adapter_error:
    return
  try:
    path = _raw_ui_socket_path()
    if not path:
      _raw_adapter_error = True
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
    # This optional feature must not escape into the renderer loop.
    _raw_adapter_error = True


def _worker() -> None:
  global _interested
  _configure_capture()
  if not _CAPTURE_ENABLED:
    return
  while True:
    now = time.monotonic()
    _check_interest(now)
    _publish_diagnostics(now)
    try:
      captured_ns, frame = _frames.get(timeout=0.1)
    except queue.Empty:
      continue
    try:
      try:
        jpeg = _encode_frame(frame)
      except Exception:
        continue
      upload_started = time.monotonic()
      try:
        status, _ = _request("/v1/capture", method="POST", body=jpeg,
                             content_type="image/jpeg", captured_ns=captured_ns)
        if status not in (200, 201, 204):
          _mark_error("publish_http", "upload_errors")
        else:
          _diag_count("uploaded")
        _diag_update(upload_ms=(time.monotonic() - upload_started) * 1000)
      except Exception:
        _mark_error("publish_http", "upload_errors")
        _diag_update(upload_ms=(time.monotonic() - upload_started) * 1000)
    finally:
      _frames.task_done()


def _rgba_to_rgb(frame):
  """Convert the upstream raylib bottom-up uint8 RGBA framebuffer for JPEG."""
  import numpy as np

  array = np.asarray(frame)
  if array.ndim != 3 or array.shape[2] != 4 or array.dtype != np.uint8:
    raise ValueError("renderer framebuffer must be uint8 RGBA")
  return np.flipud(array)[..., :3]


def _encode_frame(frame) -> bytes:
  started = time.monotonic()
  try:
    from PIL import Image
    import numpy  # noqa: F401 - checked here for a fixed dependency diagnostic
  except ImportError:
    _mark_error("encoder_dependency", "encode_errors")
    raise
  try:
    rgb = _rgba_to_rgb(frame)
  except ValueError:
    _mark_error("frame_layout", "encode_errors")
    raise
  try:
    image = Image.fromarray(rgb, mode="RGB")
    output = io.BytesIO()
    image.save(output, format="JPEG", quality=_JPEG_QUALITY, optimize=False)
    jpeg = output.getvalue()
    if len(jpeg) > _MAX_JPEG_BYTES:
      raise ValueError("encoded frame exceeds the bounded JPEG size")
    _diag_count("encoded")
    _diag_update(encode_ms=(time.monotonic() - started) * 1000, jpeg_bytes=len(jpeg))
    return jpeg
  except Exception:
    _mark_error("encoder", "encode_errors")
    raise


def _publish_diagnostics(now: float) -> None:
  global _last_diagnostic_time
  with _lock:
    if now - _last_diagnostic_time < _DIAGNOSTIC_INTERVAL_SECONDS:
      return
    _last_diagnostic_time = now
  body = json.dumps(_diagnostic_snapshot(), separators=(",", ":")).encode("ascii")
  if len(body) > 4096:
    _mark_error("diagnostics_http", "diagnostic_errors")
    return
  started = time.monotonic()
  try:
    status, _ = _request(
      "/v1/capture/diagnostics", method="POST", body=body, content_type="application/json"
    )
    if status not in (200, 201, 204):
      _mark_error("diagnostics_http", "diagnostic_errors")
  except Exception:
    _mark_error("diagnostics_http", "diagnostic_errors")
  finally:
    _diag_update(diagnostics_ms=(time.monotonic() - started) * 1000)
