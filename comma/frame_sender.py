"""Bounded shared-fresh-frame transport for a local viewer.

Viewer routes are intentionally unauthenticated on loopback/RFC1918 only.
Capture uploads and diagnostics remain token-authenticated on loopback.
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import math
import os
import socket
import struct
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from comma.discovery import DISCOVERY_PORT, DiscoveryResponder
from comma.web_viewer import VIEWER_HTML


MAX_FRAME_BYTES = 8 * 1024 * 1024
DEFAULT_FRAME_TTL_SECONDS = 2.0
MAX_CLIENTS = 8
REQUEST_TIMEOUT_SECONDS = 3.0
MAX_DIAGNOSTICS_BYTES = 4096
DIAGNOSTICS_ERROR_CODES = frozenset({
    "none", "configuration_missing", "configuration_rejected", "invalid_url",
    "interest_http", "screen_read", "frame_dimensions", "frame_layout",
    "frame_copy", "queue", "encoder_dependency", "encoder", "publish_http",
    "diagnostics_http",
})
DIAGNOSTIC_COUNTER_FIELDS = frozenset({
    "loads", "load_errors", "calls", "interest_checks", "interest_true",
    "interest_errors", "captures", "capture_errors", "dropped", "encoded",
    "encode_errors", "uploaded", "upload_errors", "diagnostic_errors",
})
DIAGNOSTIC_DIMENSION_FIELDS = frozenset({"width", "height", "pixel_count", "jpeg_bytes"})
DIAGNOSTIC_NUMBER_FIELDS = frozenset({
    "load_ms", "interest_ms", "copy_ms", "encode_ms", "upload_ms",
    "diagnostics_ms", "capture_fps",
})
DIAGNOSTIC_FIELDS = frozenset({
    "version", "error_code", *DIAGNOSTIC_COUNTER_FIELDS,
    *DIAGNOSTIC_DIMENSION_FIELDS, *DIAGNOSTIC_NUMBER_FIELDS,
})


class FrameError(ValueError):
    """Raised when a candidate frame is not an acceptable JPEG fixture."""


class LatestFrame:
    """A bounded latest-frame slot with monotonically increasing sequences."""

    def __init__(
        self,
        max_bytes: int = MAX_FRAME_BYTES,
        frame_ttl_seconds: float = DEFAULT_FRAME_TTL_SECONDS,
        interest_lease_seconds: float = 2.0,
    ) -> None:
        if not 1 <= max_bytes <= MAX_FRAME_BYTES:
            raise ValueError(f"max_bytes must be between 1 and {MAX_FRAME_BYTES}")
        self.max_bytes = max_bytes
        if frame_ttl_seconds <= 0:
            raise ValueError("frame_ttl_seconds must be positive")
        self.frame_ttl_seconds = frame_ttl_seconds
        if interest_lease_seconds <= 0:
            raise ValueError("interest_lease_seconds must be positive")
        self.interest_lease_seconds = interest_lease_seconds
        self._lock = threading.Lock()
        self._sequence = 0
        self.epoch = str(uuid.uuid4())
        self._latest: tuple[int, bytes, float] | None = None
        self._interest_until = 0.0
        self._diagnostics: dict | None = None
        self._diagnostics_at = 0.0

    def publish(self, jpeg: bytes) -> int:
        """Publish the newest JPEG and return its monotonic sequence number."""
        if not isinstance(jpeg, bytes):
            raise FrameError("frame must be bytes")
        if len(jpeg) > self.max_bytes:
            raise FrameError("frame exceeds configured byte limit")
        if len(jpeg) < 4 or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
            raise FrameError("frame must contain JPEG SOI and EOI markers")
        with self._lock:
            self._sequence += 1
            self._latest = (self._sequence, jpeg, time.monotonic())
            return self._sequence

    def take(self) -> tuple[int, bytes] | None:
        """Return the most recent unexpired frame without consuming it."""
        with self._lock:
            return self._fresh_frame_locked()

    def request_frame(self) -> tuple[int, bytes] | None:
        """Signal capture interest and return the current shared frame."""
        frame = self.request_frame_with_age()
        return None if frame is None else (frame[0], frame[1])

    def request_frame_with_age(self) -> tuple[int, bytes, int] | None:
        """Return a shared frame and its age, while refreshing capture interest."""
        with self._lock:
            now = time.monotonic()
            self._interest_until = now + self.interest_lease_seconds
            frame = self._latest
            if frame is None or now - frame[2] >= self.frame_ttl_seconds:
                return None
            return frame[0], frame[1], round((now - frame[2]) * 1000)

    def _fresh_frame_locked(self) -> tuple[int, bytes] | None:
        frame = self._latest
        if frame is None or time.monotonic() - frame[2] >= self.frame_ttl_seconds:
            return None
        return frame[0], frame[1]

    def interested(self) -> bool:
        with self._lock:
            return time.monotonic() < self._interest_until

    def update_diagnostics(self, snapshot: dict) -> None:
        with self._lock:
            self._diagnostics = dict(snapshot)
            self._diagnostics_at = time.monotonic()

    def diagnostics(self) -> dict | None:
        with self._lock:
            return dict(self._diagnostics) if self._diagnostics is not None else None

    def status(self) -> dict:
        now = time.monotonic()
        with self._lock:
            frame = self._fresh_frame_locked()
            age_ms = None if frame is None else round((now - self._latest[2]) * 1000)
            return {
                "status": "ready",
                "frame_available": frame is not None,
                "frame_epoch": self.epoch,
                "frame_sequence": self._sequence if frame is not None else None,
                "frame_age_ms": age_ms,
                "frame_ttl_ms": round(self.frame_ttl_seconds * 1000),
                "capture_interest": now < self._interest_until,
                "diagnostics": dict(self._diagnostics) if self._diagnostics is not None else None,
                "diagnostics_age_ms": (
                    round((now - self._diagnostics_at) * 1000)
                    if self._diagnostics is not None else None
                ),
            }


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _is_allowed_viewer_host(host: str) -> bool:
    try:
        address = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        return False
    if address.is_loopback:
        return True
    return any(
        address in ipaddress.IPv4Network(network)
        for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    )


def _authorized(headers, token_bytes: bytes) -> bool:
    supplied = headers.get("Authorization", "")
    return hmac.compare_digest(supplied.encode("utf-8"), b"Bearer " + token_bytes)


def _base_handler(token: str | None):
    token_bytes = token.encode("utf-8") if token is not None else None

    class Handler(BaseHTTPRequestHandler):
        server_version = "CommaFixture/1.0"
        sys_version = ""

        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(REQUEST_TIMEOUT_SECONDS)

        def _authorized(self) -> bool:
            return token_bytes is not None and _authorized(self.headers, token_bytes)

        def _reply(self, status: int, body: bytes = b"", content_type: str = "text/plain") -> None:
            self.send_response(status)
            if body:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
            else:
                self.send_header("Content-Length", "0")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    return Handler


def make_viewer_handler(frames: LatestFrame):
    class Handler(_base_handler(None)):
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if self.path in ("/", "/viewer"):
                self._reply(200, VIEWER_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return
            if self.path == "/v1/status":
                body = json.dumps(frames.status(), separators=(",", ":")).encode("utf-8")
                self._reply(200, body, "application/json")
                return
            if self.path != "/v1/frame":
                self._reply(404)
                return
            frame = frames.request_frame_with_age()
            if frame is None:
                self._reply(204)
                return
            sequence, jpeg, age_ms = frame
            etag = f'"{frames.epoch}-{sequence}"'
            common_headers = (
                ("ETag", etag),
                ("Cache-Control", "no-store"),
                ("X-Frame-Epoch", frames.epoch),
                ("X-Frame-Sequence", str(sequence)),
                ("X-Frame-Age-Ms", str(age_ms)),
            )
            if etag in {part.strip() for part in self.headers.get("If-None-Match", "").split(",")}:
                self.send_response(304)
                for name, value in common_headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpeg)))
            for name, value in common_headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(jpeg)

    return Handler


def make_publisher_handler(frames: LatestFrame, token: str):
    class Handler(_base_handler(token)):
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if self.path not in ("/v1/capture/interest", "/v1/capture/diagnostics"):
                self._reply(404)
                return
            if not self._authorized():
                self._reply(401)
                return
            if self.path == "/v1/capture/diagnostics":
                snapshot = frames.diagnostics()
                if snapshot is None:
                    self._reply(204)
                else:
                    self._reply(200, json.dumps(snapshot, separators=(",", ":")).encode("utf-8"), "application/json")
                return
            body = json.dumps({"interested": frames.interested()}).encode("ascii")
            self._reply(200, body, "application/json")

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if not _is_loopback(self.client_address[0]):
                self._reply(403)
                return
            if self.path == "/v1/capture/diagnostics":
                if not self._authorized():
                    self._reply(401)
                    return
                snapshot = self._read_diagnostics()
                if snapshot is None:
                    return
                frames.update_diagnostics(snapshot)
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if self.path not in ("/v1/fixture", "/v1/capture"):
                self._reply(404)
                return
            if not self._authorized():
                self._reply(401)
                return
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                self._reply(400)
                return
            if length <= 0 or length > frames.max_bytes:
                self._reply(413)
                return
            jpeg = self.rfile.read(length)
            if len(jpeg) != length:
                self._reply(400)
                return
            try:
                sequence = frames.publish(jpeg)
            except FrameError as exc:
                self._reply(400, str(exc).encode("utf-8"))
                return
            self._reply(201, str(sequence).encode("ascii"))

        def _read_diagnostics(self) -> dict | None:
            try:
                length = int(self.headers.get("Content-Length", "-1"))
            except ValueError:
                self._reply(400)
                return None
            if not 0 < length <= MAX_DIAGNOSTICS_BYTES:
                self._reply(413)
                return None
            raw = self.rfile.read(length)
            if len(raw) != length:
                self._reply(400)
                return None
            try:
                value = json.loads(raw)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._reply(400)
                return None
            if not isinstance(value, dict) or set(value) != DIAGNOSTIC_FIELDS:
                self._reply(400)
                return None
            if type(value["version"]) is not int or value["version"] != 1:
                self._reply(400)
                return None
            if not isinstance(value["error_code"], str) or value["error_code"] not in DIAGNOSTICS_ERROR_CODES:
                self._reply(400)
                return None
            for name in DIAGNOSTIC_COUNTER_FIELDS:
                if type(value[name]) is not int or not 0 <= value[name] <= 2**31 - 1:
                    self._reply(400)
                    return None
            limits = {"width": 3840, "height": 2160, "pixel_count": 8_294_400, "jpeg_bytes": MAX_FRAME_BYTES}
            for name, limit in limits.items():
                if type(value[name]) is not int or not 0 <= value[name] <= limit:
                    self._reply(400)
                    return None
            for name in DIAGNOSTIC_NUMBER_FIELDS:
                item = value[name]
                if isinstance(item, bool) or not isinstance(item, (int, float)):
                    self._reply(400)
                    return None
                if not 0 <= item <= 60_000 or (isinstance(item, float) and not math.isfinite(item)):
                    self._reply(400)
                    return None
            self.close_connection = True
            return value

    return Handler


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    max_clients = MAX_CLIENTS

    def __init__(self, address, handler):
        self._client_slots = threading.BoundedSemaphore(self.max_clients)
        super().__init__(address, handler)

    def process_request(self, request, client_address) -> None:
        if not self._client_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._client_slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._client_slots.release()


class PublisherServer(BoundedThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], frames: LatestFrame, token: str):
        if not _is_loopback(address[0]):
            raise ValueError("publisher must bind to a loopback address")
        super().__init__(address, make_publisher_handler(frames, token))


class ViewerServer(BoundedThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], frames: LatestFrame):
        if not _is_allowed_viewer_host(address[0]):
            raise ValueError("viewer bind must be loopback or an RFC1918 IPv4 address")
        super().__init__(address, make_viewer_handler(frames))


def _interface_ipv4(interface: str) -> str | None:
    """Read a Linux interface's current IPv4 address without shelling out."""
    if sys.platform != "linux":
        raise ValueError("--viewer-interface is supported on Linux only")
    if not interface or len(interface.encode("utf-8")) > 15:
        raise ValueError("Linux interface name must be 1 to 15 bytes")
    import fcntl

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        request = struct.pack("256s", interface.encode("utf-8"))
        try:
            result = fcntl.ioctl(sock.fileno(), 0x8915, request)  # SIOCGIFADDR
        except OSError as exc:
            if exc.errno in (19, 99):  # ENODEV / EADDRNOTAVAIL
                return None
            raise
    return socket.inet_ntoa(result[20:24])


def serve(
    viewer_host: str | None,
    viewer_port: int,
    publisher_port: int,
    publisher_token: str,
    max_bytes: int = MAX_FRAME_BYTES,
    frame_ttl_seconds: float = DEFAULT_FRAME_TTL_SECONDS,
    viewer_interface: str | None = None,
    discovery: bool = False,
) -> None:
    if viewer_host and viewer_interface:
        raise ValueError("choose either viewer_host or viewer_interface")
    if not viewer_host and not viewer_interface:
        viewer_host = "127.0.0.1"
    frames = LatestFrame(max_bytes, frame_ttl_seconds)
    initial_host = _interface_ipv4(viewer_interface) if viewer_interface else viewer_host
    if not initial_host:
        raise ValueError(f"interface {viewer_interface!r} has no IPv4 address yet")
    viewer = ViewerServer((initial_host, viewer_port), frames)
    publisher = PublisherServer(("127.0.0.1", publisher_port), frames, publisher_token)
    viewer_thread = threading.Thread(target=viewer.serve_forever, daemon=True)
    publisher_thread = threading.Thread(target=publisher.serve_forever, daemon=True)
    viewer_thread.start()
    publisher_thread.start()
    discovery_thread = None
    discovery_stop = threading.Event()
    if discovery:
        responder = DiscoveryResponder(viewer.server_port, host="0.0.0.0")
        discovery_thread = threading.Thread(
            target=responder.serve_forever, args=(discovery_stop,), daemon=True
        )
        discovery_thread.start()
    print(f"viewer listening on http://{initial_host}:{viewer.server_port}")
    print(f"local publisher listening on http://127.0.0.1:{publisher.server_port}")
    if discovery:
        print(f"tokenless UDP discovery listening on port {DISCOVERY_PORT}")

    stop_event = threading.Event()

    def follow_interface() -> None:
        nonlocal viewer, viewer_thread
        active_host = initial_host
        active_port = viewer.server_port
        while not stop_event.wait(2.0):
            try:
                new_host = _interface_ipv4(viewer_interface or "")
            except OSError:
                continue
            if not new_host or new_host == active_host:
                continue
            try:
                replacement = ViewerServer((new_host, active_port), frames)
            except (OSError, ValueError):
                continue
            replacement_thread = threading.Thread(target=replacement.serve_forever, daemon=True)
            replacement_thread.start()
            old_viewer, old_thread = viewer, viewer_thread
            viewer, viewer_thread = replacement, replacement_thread
            active_host = new_host
            old_viewer.shutdown()
            old_viewer.server_close()
            old_thread.join(timeout=REQUEST_TIMEOUT_SECONDS + 1)
            print(f"viewer rebound to http://{active_host}:{active_port}")

    watcher = None
    if viewer_interface:
        watcher = threading.Thread(target=follow_interface, daemon=True)
        watcher.start()
    try:
        while not stop_event.wait(3600):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        if watcher:
            watcher.join(timeout=3)
        for server, thread in ((viewer, viewer_thread), (publisher, publisher_thread)):
            server.shutdown()
            server.server_close()
            thread.join(timeout=REQUEST_TIMEOUT_SECONDS + 1)
        if discovery_thread:
            discovery_stop.set()
            discovery_thread.join(timeout=0.6)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve fresh JPEG frames to a private-network viewer")
    viewer_address = parser.add_mutually_exclusive_group()
    viewer_address.add_argument("--viewer-host")
    viewer_address.add_argument("--viewer-interface", help="Linux interface to follow across DHCP address changes")
    parser.add_argument("--viewer-port", type=int, default=8765)
    parser.add_argument("--publisher-port", type=int, default=8766)
    parser.add_argument("--publisher-token", default=os.environ.get("COMMA_PUBLISHER_TOKEN"))
    parser.add_argument("--max-bytes", type=int, default=MAX_FRAME_BYTES)
    parser.add_argument("--frame-ttl-seconds", type=float, default=DEFAULT_FRAME_TTL_SECONDS)
    parser.add_argument("--discovery", action="store_true", help="enable tokenless UDP discovery on port 8767")
    args = parser.parse_args(argv)
    if not args.publisher_token:
        parser.error("provide --publisher-token or COMMA_PUBLISHER_TOKEN")
    for name, port in (("--viewer-port", args.viewer_port), ("--publisher-port", args.publisher_port)):
        if not 0 <= port <= 65535:
            parser.error(f"{name} must be between 0 and 65535")
    try:
        serve(args.viewer_host, args.viewer_port, args.publisher_port, args.publisher_token,
              args.max_bytes, args.frame_ttl_seconds, args.viewer_interface,
              args.discovery)
    except ValueError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
