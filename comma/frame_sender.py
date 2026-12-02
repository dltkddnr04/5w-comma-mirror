"""Bounded, one-shot JPEG fixture transport over a small HTTP API.

The sender is deliberately a fixture transport: it accepts JPEG bytes into a
single in-memory slot and serves each accepted frame at most once. Bind the
fixture endpoint to loopback (the default) and use a dedicated bearer token.
"""

from __future__ import annotations

import argparse
import hmac
import ipaddress
import json
import os
import socket
import struct
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from comma.discovery import DISCOVERY_PORT, DiscoveryResponder


MAX_FRAME_BYTES = 8 * 1024 * 1024
DEFAULT_FRAME_TTL_SECONDS = 2.0
MAX_CLIENTS = 8
REQUEST_TIMEOUT_SECONDS = 3.0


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
        self._pending: tuple[int, bytes, float] | None = None
        self._interest_until = 0.0

    def publish(self, jpeg: bytes) -> int:
        """Replace any pending fixture and return its new sequence number."""
        if not isinstance(jpeg, bytes):
            raise FrameError("frame must be bytes")
        if len(jpeg) > self.max_bytes:
            raise FrameError("frame exceeds configured byte limit")
        if len(jpeg) < 4 or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
            raise FrameError("frame must contain JPEG SOI and EOI markers")
        with self._lock:
            self._sequence += 1
            self._pending = (self._sequence, jpeg, time.monotonic())
            return self._sequence

    def take(self) -> tuple[int, bytes] | None:
        """Consume the latest frame once, or return None when unavailable."""
        with self._lock:
            frame = self._pending
            self._pending = None
            if frame is None or time.monotonic() - frame[2] >= self.frame_ttl_seconds:
                return None
            return frame[0], frame[1]

    def request_frame(self) -> tuple[int, bytes] | None:
        """Signal capture interest and consume the current pending frame."""
        with self._lock:
            self._interest_until = time.monotonic() + self.interest_lease_seconds
            frame = self._pending
            self._pending = None
            if frame is None or time.monotonic() - frame[2] >= self.frame_ttl_seconds:
                return None
            return frame[0], frame[1]

    def interested(self) -> bool:
        with self._lock:
            return time.monotonic() < self._interest_until


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _is_allowed_viewer_host(host: str) -> bool:
    if _is_loopback(host):
        return True
    try:
        address = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        return False
    return any(
        address in ipaddress.IPv4Network(network)
        for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
    )


def _authorized(headers, token_bytes: bytes) -> bool:
    supplied = headers.get("Authorization", "")
    return hmac.compare_digest(supplied.encode("utf-8"), b"Bearer " + token_bytes)


def _base_handler(token: str):
    if not token:
        raise ValueError("a non-empty bearer token is required")
    token_bytes = token.encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        server_version = "CommaFixture/1.0"
        sys_version = ""

        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(REQUEST_TIMEOUT_SECONDS)

        def _authorized(self) -> bool:
            return _authorized(self.headers, token_bytes)

        def _reply(self, status: int, body: bytes = b"", content_type: str = "text/plain") -> None:
            self.send_response(status)
            if body:
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
            else:
                self.send_header("Content-Length", "0")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    return Handler


def make_viewer_handler(frames: LatestFrame, token: str):
    class Handler(_base_handler(token)):
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if not self._authorized():
                self._reply(401)
                return
            if self.path == "/v1/capture/interest":
                body = json.dumps({"interested": frames.interested()}).encode("ascii")
                self._reply(200, body, "application/json")
                return
            if self.path != "/v1/frame":
                self._reply(404)
                return
            frame = frames.request_frame()
            if frame is None:
                self._reply(204)
                return
            sequence, jpeg = frame
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(jpeg)))
            self.send_header("X-Frame-Sequence", str(sequence))
            self.send_header("X-Frame-Epoch", frames.epoch)
            self.end_headers()
            self.wfile.write(jpeg)

    return Handler


def make_publisher_handler(frames: LatestFrame, token: str):
    class Handler(_base_handler(token)):
        def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
            if self.path != "/v1/capture/interest":
                self._reply(404)
                return
            if not self._authorized():
                self._reply(401)
                return
            body = json.dumps({"interested": frames.interested()}).encode("ascii")
            self._reply(200, body, "application/json")

        def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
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
    def __init__(self, address: tuple[str, int], frames: LatestFrame, token: str):
        if not _is_allowed_viewer_host(address[0]):
            raise ValueError("viewer bind must be loopback or an RFC1918 IPv4 address")
        super().__init__(address, make_viewer_handler(frames, token))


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
    viewer_token: str,
    publisher_port: int,
    publisher_token: str,
    max_bytes: int = MAX_FRAME_BYTES,
    frame_ttl_seconds: float = DEFAULT_FRAME_TTL_SECONDS,
    viewer_interface: str | None = None,
    discovery: bool = False,
) -> None:
    if hmac.compare_digest(viewer_token.encode("utf-8"), publisher_token.encode("utf-8")):
        raise ValueError("viewer and publisher tokens must be distinct")
    if viewer_host and viewer_interface:
        raise ValueError("choose either viewer_host or viewer_interface")
    if not viewer_host and not viewer_interface:
        viewer_host = "127.0.0.1"
    frames = LatestFrame(max_bytes, frame_ttl_seconds)
    initial_host = _interface_ipv4(viewer_interface) if viewer_interface else viewer_host
    if not initial_host:
        raise ValueError(f"interface {viewer_interface!r} has no IPv4 address yet")
    viewer = ViewerServer((initial_host, viewer_port), frames, viewer_token)
    publisher = PublisherServer(("127.0.0.1", publisher_port), frames, publisher_token)
    viewer_thread = threading.Thread(target=viewer.serve_forever, daemon=True)
    publisher_thread = threading.Thread(target=publisher.serve_forever, daemon=True)
    viewer_thread.start()
    publisher_thread.start()
    discovery_thread = None
    discovery_stop = threading.Event()
    if discovery:
        responder = DiscoveryResponder(viewer_token, viewer.server_port, host="0.0.0.0")
        discovery_thread = threading.Thread(
            target=responder.serve_forever, args=(discovery_stop,), daemon=True
        )
        discovery_thread.start()
    print(f"viewer listening on http://{initial_host}:{viewer.server_port}")
    print(f"local publisher listening on http://127.0.0.1:{publisher.server_port}")
    if discovery:
        print(f"authenticated UDP discovery listening on port {DISCOVERY_PORT}")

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
                replacement = ViewerServer((new_host, active_port), frames, viewer_token)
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
    parser = argparse.ArgumentParser(description="Serve bounded one-shot JPEG fixtures")
    viewer_address = parser.add_mutually_exclusive_group()
    viewer_address.add_argument("--viewer-host")
    viewer_address.add_argument("--viewer-interface", help="Linux interface to follow across DHCP address changes")
    parser.add_argument("--viewer-port", type=int, default=8765)
    parser.add_argument("--viewer-token", default=os.environ.get("COMMA_VIEWER_TOKEN"))
    parser.add_argument("--publisher-port", type=int, default=8766)
    parser.add_argument("--publisher-token", default=os.environ.get("COMMA_PUBLISHER_TOKEN"))
    parser.add_argument("--max-bytes", type=int, default=MAX_FRAME_BYTES)
    parser.add_argument("--frame-ttl-seconds", type=float, default=DEFAULT_FRAME_TTL_SECONDS)
    parser.add_argument("--discovery", action="store_true", help="enable authenticated UDP discovery on port 8767")
    args = parser.parse_args(argv)
    if not args.viewer_token or not args.publisher_token:
        parser.error("provide --viewer-token and --publisher-token (or corresponding environment variables)")
    for name, port in (("--viewer-port", args.viewer_port), ("--publisher-port", args.publisher_port)):
        if not 0 <= port <= 65535:
            parser.error(f"{name} must be between 0 and 65535")
    try:
        serve(args.viewer_host, args.viewer_port, args.viewer_token, args.publisher_port,
              args.publisher_token, args.max_bytes, args.frame_ttl_seconds, args.viewer_interface,
              args.discovery)
    except ValueError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
