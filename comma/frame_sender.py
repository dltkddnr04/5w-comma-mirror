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
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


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


def make_handler(frames: LatestFrame, token: str, fixture_enabled: bool = True):
    """Compatibility handler used by in-memory unit tests and local fixtures."""
    parent = _base_handler(token)
    viewer = make_viewer_handler(frames, token)
    publisher = make_publisher_handler(frames, token)

    class Handler(parent):
        def do_GET(self) -> None:  # noqa: N802
            viewer.do_GET(self)

        def do_POST(self) -> None:  # noqa: N802
            if not fixture_enabled or not _is_loopback(self.client_address[0]):
                self._reply(403)
                return
            publisher.do_POST(self)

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
        if not _is_loopback(address[0]):
            try:
                parsed = ipaddress.ip_address(address[0])
            except ValueError as exc:
                raise ValueError("viewer bind must be loopback or a private IPv4/IPv6 address") from exc
            if not parsed.is_private:
                raise ValueError("viewer bind must be loopback or a private IPv4/IPv6 address")
        super().__init__(address, make_viewer_handler(frames, token))


class FixtureServer(PublisherServer):
    """Legacy alias for the loopback-only fixture publisher."""

    pass


def serve(
    viewer_host: str,
    viewer_port: int,
    viewer_token: str,
    publisher_port: int,
    publisher_token: str,
    max_bytes: int = MAX_FRAME_BYTES,
    frame_ttl_seconds: float = DEFAULT_FRAME_TTL_SECONDS,
) -> None:
    frames = LatestFrame(max_bytes, frame_ttl_seconds)
    viewer = ViewerServer((viewer_host, viewer_port), frames, viewer_token)
    publisher = PublisherServer(("127.0.0.1", publisher_port), frames, publisher_token)
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in (viewer, publisher)]
    for thread in threads:
        thread.start()
    print(f"viewer listening on http://{viewer_host}:{viewer.server_port}")
    print(f"local publisher listening on http://127.0.0.1:{publisher.server_port}")
    try:
        for thread in threads:
            thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        for server in (viewer, publisher):
            server.shutdown()
            server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Serve bounded one-shot JPEG fixtures")
    parser.add_argument("--viewer-host", default="127.0.0.1")
    parser.add_argument("--viewer-port", type=int, default=8765)
    parser.add_argument("--viewer-token", default=os.environ.get("COMMA_VIEWER_TOKEN"))
    parser.add_argument("--publisher-port", type=int, default=8766)
    parser.add_argument("--publisher-token", default=os.environ.get("COMMA_PUBLISHER_TOKEN"))
    parser.add_argument("--max-bytes", type=int, default=MAX_FRAME_BYTES)
    parser.add_argument("--frame-ttl-seconds", type=float, default=DEFAULT_FRAME_TTL_SECONDS)
    args = parser.parse_args(argv)
    if not args.viewer_token or not args.publisher_token:
        parser.error("provide --viewer-token and --publisher-token (or corresponding environment variables)")
    for name, port in (("--viewer-port", args.viewer_port), ("--publisher-port", args.publisher_port)):
        if not 0 <= port <= 65535:
            parser.error(f"{name} must be between 0 and 65535")
    try:
        serve(args.viewer_host, args.viewer_port, args.viewer_token, args.publisher_port,
              args.publisher_token, args.max_bytes, args.frame_ttl_seconds)
    except ValueError as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
