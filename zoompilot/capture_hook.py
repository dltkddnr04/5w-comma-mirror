"""Optional, on-demand renderer frame publisher for the ZoomPilot bridge.

This module is copied into openpilot's UI package by install_capture.py. The
render thread only checks a cached interest flag and makes a single bounded
copy when a receiver is waiting. JPEG encoding and HTTP I/O run in a daemon
thread. Capture is inactive unless a bridge URL and bearer token are set.
"""

from __future__ import annotations

import io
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


def _capture_settings() -> tuple[str, str]:
  """Read persistent user config from the background worker."""
  url = os.environ.get("ZOOMPILOT_CAPTURE_URL", "")
  token = os.environ.get("ZOOMPILOT_CAPTURE_TOKEN", "")
  if url and token:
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
      return url.rstrip("/"), token
    config = json.loads(config_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
      return url.rstrip("/"), token
    if not url and isinstance(config.get("url"), str):
      url = config["url"]
    if not token and isinstance(config.get("token"), str):
      token = config["token"]
  except (OSError, ValueError):
    pass
  return url.rstrip("/"), token


_INTEREST_POLL_SECONDS = 0.4
_MIN_CAPTURE_INTERVAL_SECONDS = 0.2
_JPEG_QUALITY = 82
_MAX_WIDTH = 3840
_MAX_HEIGHT = 2160
_MAX_PIXELS = 8_294_400
_frames: queue.Queue = queue.Queue(maxsize=1)
_lock = threading.Lock()
_interested = False
_last_interest_check = 0.0
_last_capture_time = 0.0
_worker_started = False

_URL = ""
_TOKEN = ""
_BASE_PATH = ""
_host = ""
_PORT = None
_CAPTURE_ENABLED = False


def _configure_capture() -> None:
  """Load private user config and validate loopback target off the UI thread."""
  global _URL, _TOKEN, _BASE_PATH, _host, _PORT, _CAPTURE_ENABLED
  _URL, _TOKEN = _capture_settings()
  try:
    parsed_url = urlsplit(_URL)
    _host = parsed_url.hostname or ""
    loopback = _host.lower() == "localhost" or ipaddress.ip_address(_host).is_loopback
    _PORT = (parsed_url.port or 80) if parsed_url.scheme == "http" else None
  except ValueError:
    return
  _BASE_PATH = parsed_url.path.rstrip("/")
  _CAPTURE_ENABLED = bool(
    _URL and _TOKEN and parsed_url.scheme == "http" and loopback
    and _PORT is not None
    and not parsed_url.username and not parsed_url.password
    and not parsed_url.query and not parsed_url.fragment
  )


def _request(path: str, *, method: str = "GET", body: bytes | None = None, content_type="application/json"):
  # A direct HTTPConnection bypasses system proxy settings and never follows
  # redirects, keeping the bearer token on loopback only.
  connection = http.client.HTTPConnection(_host, _PORT, timeout=0.5)
  try:
    connection.request(method, _BASE_PATH + path, body=body, headers={
      "Authorization": f"Bearer {_TOKEN}", "Content-Type": content_type,
      "Cache-Control": "no-store",
    })
    response = connection.getresponse()
    return response.status, response.read(4096)
  finally:
    connection.close()


def _check_interest(now: float) -> bool:
  global _interested, _last_interest_check
  with _lock:
    if now - _last_interest_check < _INTEREST_POLL_SECONDS:
      return _interested
    _last_interest_check = now
  try:
    status, payload = _request("/v1/capture/interest")
    interested = False
    if status == 200:
      value = json.loads(payload.decode("utf-8"))
      interested = isinstance(value, dict) and value.get("interested") is True
  except (OSError, ValueError, http.client.HTTPException):
    interested = False
  with _lock:
    _interested = interested
    return _interested


def capture(read_screen) -> None:
  """Queue the latest screen only while an authenticated client is waiting."""
  global _worker_started, _last_capture_time
  if not _worker_started:
    with _lock:
      if not _worker_started:
        threading.Thread(target=_worker, name="zoompilot-frame-capture", daemon=True).start()
        _worker_started = True
  with _lock:
    interested = _interested
    now = time.monotonic()
    if interested and now - _last_capture_time >= _MIN_CAPTURE_INTERVAL_SECONDS:
      _last_capture_time = now
    else:
      interested = False
  if not interested:
    return
  try:
    # raylib's CPU framebuffer is mutable and reused by the next frame.
    screen = read_screen()
    height, width = screen.shape[:2]
    if width < 1 or height < 1 or width > _MAX_WIDTH or height > _MAX_HEIGHT or width * height > _MAX_PIXELS:
      return
    if len(screen.shape) != 3 or screen.shape[2] not in (3, 4):
      return
    snapshot = screen.copy()
    try:
      _frames.put_nowait(snapshot)
    except queue.Full:
      # Replace a queued stale frame with the newest renderer state.
      _frames.get_nowait()
      _frames.task_done()
      _frames.put_nowait(snapshot)
  except (queue.Full, AttributeError):
    pass
  except Exception:
    # The optional hook must not escape into the renderer loop.
    return


def _worker() -> None:
  global _interested
  _configure_capture()
  if not _CAPTURE_ENABLED:
    return
  while True:
    _check_interest(time.monotonic())
    try:
      frame = _frames.get(timeout=0.1)
    except queue.Empty:
      continue
    try:
      import numpy as np
      from PIL import Image

      # raylib exposes framebuffer rows bottom-up. Encoding is deliberately off
      # the renderer thread; the queue has one slot, so old frames are dropped.
      rgb = np.flipud(frame)[..., :3]
      image = Image.fromarray(rgb.astype(np.uint8, copy=False), mode="RGB")
      output = io.BytesIO()
      image.save(output, format="JPEG", quality=_JPEG_QUALITY, optimize=False)
      _request("/v1/capture", method="POST", body=output.getvalue(), content_type="image/jpeg")
    except Exception:
      # Capture is an optional diagnostic feature and must never affect UI.
      with _lock:
        _interested = False
    finally:
      _frames.task_done()
