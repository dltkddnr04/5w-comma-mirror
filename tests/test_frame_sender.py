from __future__ import annotations

import io
import json
import threading
import time
import unittest
from unittest.mock import patch

from comma.frame_sender import (
    DIAGNOSTIC_COUNTER_FIELDS,
    DIAGNOSTIC_DIMENSION_FIELDS,
    DIAGNOSTIC_NUMBER_FIELDS,
    MAX_CLIENTS,
    FrameError,
    LatestFrame,
    _is_allowed_viewer_host,
    make_publisher_handler,
    make_viewer_handler,
)


JPEG_ONE = b"\xff\xd8fixture-one\xff\xd9"
JPEG_TWO = b"\xff\xd8fixture-two\xff\xd9"
PUBLISH_TOKEN = "fixture-test-token"


def diagnostics_snapshot() -> dict:
    return {
        "version": 1,
        "error_code": "none",
        **{field: 0 for field in DIAGNOSTIC_COUNTER_FIELDS},
        **{field: 0 for field in DIAGNOSTIC_DIMENSION_FIELDS},
        **{field: 0.0 for field in DIAGNOSTIC_NUMBER_FIELDS},
    }


class LatestFrameTests(unittest.TestCase):
    def test_latest_frame_is_nondestructive_and_replaces_prior(self) -> None:
        frames = LatestFrame()
        self.assertEqual(frames.publish(JPEG_ONE), 1)
        self.assertEqual(frames.publish(JPEG_TWO), 2)
        self.assertEqual(frames.take(), (2, JPEG_TWO))
        self.assertEqual(frames.take(), (2, JPEG_TWO))

    def test_sequences_are_per_feed_and_driver_stays_private(self) -> None:
        frames = LatestFrame()
        self.assertEqual(frames.publish(JPEG_ONE, "ui"), 1)
        self.assertEqual(frames.publish(JPEG_TWO, "wide"), 1)
        self.assertEqual(frames.publish(JPEG_ONE, "ui"), 2)
        with self.assertRaises(FrameError):
            frames.publish(JPEG_TWO, "driver")
        metadata = {entry["id"]: entry for entry in frames.feeds_status()}
        self.assertEqual(metadata["ui"]["sequence"], 2)
        self.assertEqual(metadata["wide"]["sequence"], 1)
        self.assertFalse(metadata["driver"]["available"])
        self.assertTrue(metadata["driver"]["private"])

    def test_expired_frame_is_not_returned(self) -> None:
        frames = LatestFrame(frame_ttl_seconds=0.01)
        frames.publish(JPEG_ONE)
        time.sleep(0.02)
        self.assertIsNone(frames.take())

    def test_invalid_or_oversized_jpeg_is_rejected(self) -> None:
        frames = LatestFrame(max_bytes=8)
        for payload in (b"not jpeg", b"\xff\xd8no end", b"\xff\xd8\xff\xd9x", JPEG_ONE):
            with self.subTest(payload=payload), self.assertRaises(FrameError):
                frames.publish(payload)

    def test_shared_slot_is_safe_for_many_viewers(self) -> None:
        frames = LatestFrame()
        sequence = frames.publish(JPEG_ONE)
        results = []
        lock = threading.Lock()

        def pull():
            result = frames.request_frame()
            with lock:
                results.append(result)

        clients = [threading.Thread(target=pull) for _ in range(16)]
        for client in clients:
            client.start()
        for client in clients:
            client.join()
        self.assertEqual(results, [(sequence, JPEG_ONE)] * 16)

    def test_interest_rate_tracks_primary_secondary_and_legacy_leases(self) -> None:
        frames = LatestFrame(interest_lease_seconds=0.02)
        self.assertEqual(frames.demand_fps(), 0)
        frames.request_feed_with_age("wide", role="primary")
        self.assertEqual(frames.demand_fps(), 0)
        frames.request_feed_with_age("ui", role="secondary")
        self.assertEqual(frames.demand_fps(), 5)
        frames.request_feed_with_age("ui", role="primary")
        self.assertEqual(frames.demand_fps(), 20)
        time.sleep(0.03)
        self.assertEqual(frames.demand_fps(), 0)
        frames.request_feed_with_age("ui", legacy=True)
        self.assertEqual(frames.demand_fps(), 5)

    def test_viewer_bind_is_limited_to_loopback_or_rfc1918(self) -> None:
        for host in ("127.0.0.1", "10.4.5.6", "172.31.1.9", "192.168.1.4"):
            self.assertTrue(_is_allowed_viewer_host(host), host)
        for host in ("0.0.0.0", "8.8.8.8", "169.254.1.2", "::1"):
            self.assertFalse(_is_allowed_viewer_host(host), host)

    def test_http_worker_cap_is_bounded(self) -> None:
        self.assertEqual(MAX_CLIENTS, 8)


class HttpHandlerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frames = LatestFrame()

    def request(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        handler_factory=make_viewer_handler,
        token: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ):
        headers = {"Host": "localhost", "Content-Length": str(len(body))}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if extra_headers:
            headers.update(extra_headers)
        header_text = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        raw = f"{method} {path} HTTP/1.1\r\n{header_text}\r\n".encode("ascii") + body
        request = _MemoryRequest(raw)
        server = _MemoryServer()
        handler_type = (
            handler_factory(self.frames, PUBLISH_TOKEN)
            if handler_factory is make_publisher_handler
            else handler_factory(self.frames)
        )
        handler_type(request, ("127.0.0.1", 54321), server)
        response = request.output.getvalue()
        head, payload = response.split(b"\r\n\r\n", 1)
        lines = head.decode("iso-8859-1").split("\r\n")
        status = int(lines[0].split()[1])
        response_headers = {}
        for line in lines[1:]:
            name, value = line.split(":", 1)
            response_headers[name] = value.strip()
        return status, response_headers, payload

    def test_tokenless_viewer_returns_204_then_shared_200_and_conditional_304(self) -> None:
        status, _, body = self.request("GET", "/v1/frame")
        self.assertEqual((status, body), (204, b""))

        self.frames.publish(JPEG_ONE)
        status, headers, body = self.request("GET", "/v1/frame")
        self.assertEqual((status, body), (200, JPEG_ONE))
        self.assertTrue(headers["ETag"])
        self.assertTrue(headers["X-Frame-Epoch"])
        self.assertEqual(headers["X-Frame-Sequence"], "1")

        status, headers2, body = self.request(
            "GET", "/v1/frame", extra_headers={"If-None-Match": headers["ETag"]}
        )
        self.assertEqual((status, body), (304, b""))
        self.assertEqual(headers2["ETag"], headers["ETag"])

        status, _, body = self.request("GET", "/v1/frame")
        self.assertEqual((status, body), (200, JPEG_ONE))

        status, _, body = self.request(
            "GET", "/v1/frame", extra_headers={"Authorization": "Bearer arbitrary"}
        )
        self.assertEqual((status, body), (200, JPEG_ONE))

    def test_multifeed_endpoints_and_role_headers(self) -> None:
        self.frames.publish(JPEG_ONE, "wide")
        status, _, body = self.request("GET", "/v2/feeds")
        self.assertEqual(status, 200)
        feeds = {feed["id"]: feed for feed in json.loads(body)["feeds"]}
        self.assertEqual(set(feeds), {"ui", "wide", "narrow", "driver"})
        self.assertTrue(feeds["wide"]["available"])
        self.assertFalse(feeds["driver"]["available"])
        self.assertTrue(feeds["driver"]["private"])

        status, headers, frame = self.request(
            "GET", "/v2/frame/wide", extra_headers={"X-Feed-Role": "primary"}
        )
        self.assertEqual((status, frame), (200, JPEG_ONE))
        self.assertEqual(headers["X-Frame-Feed"], "wide")
        self.assertEqual(headers["X-Feed-Role"], "primary")
        status, _, _ = self.request("GET", "/v2/frame/driver")
        self.assertEqual(status, 404)
        status, _, _ = self.request("GET", "/v2/frame/unknown")
        self.assertEqual(status, 404)

    def test_capture_monotonic_timestamp_controls_expiration(self) -> None:
        # Some runtimes start process monotonic time near zero; use a fixed clock.
        with patch("comma.feeds.time.monotonic_ns", return_value=10_000_000_000):
            timestamp = 7_000_000_000
            status, _, _ = self.request(
                "POST", "/v2/capture/narrow", JPEG_TWO,
                handler_factory=make_publisher_handler, token=PUBLISH_TOKEN,
                extra_headers={"X-Capture-Monotonic-Ns": str(timestamp)},
            )
            self.assertEqual(status, 201)
            status, _, body = self.request("GET", "/v2/frame/narrow")
            self.assertEqual((status, body), (204, b""))
            narrow = next(feed for feed in self.frames.feeds_status() if feed["id"] == "narrow")
            self.assertGreaterEqual(narrow["capture_age_ms"], 3000)

    def test_concurrent_http_viewers_all_receive_same_latest_jpeg(self) -> None:
        self.frames.publish(JPEG_TWO)
        results = []
        lock = threading.Lock()

        def pull():
            result = self.request("GET", "/v1/frame")
            with lock:
                results.append(result)

        clients = [threading.Thread(target=pull) for _ in range(8)]
        for client in clients:
            client.start()
        for client in clients:
            client.join()
        self.assertEqual(len(results), 8)
        self.assertTrue(all(status == 200 and body == JPEG_TWO for status, _, body in results))

    def test_expired_frame_returns_204_even_if_client_etag_matches(self) -> None:
        self.frames.publish(JPEG_ONE)
        _, headers, _ = self.request("GET", "/v1/frame")
        self.frames._feeds["ui"].received_monotonic_ns = time.monotonic_ns() - int((self.frames.frame_ttl_seconds + 1) * 1_000_000_000)
        status, _, body = self.request(
            "GET", "/v1/frame", extra_headers={"If-None-Match": headers["ETag"]}
        )
        self.assertEqual((status, body), (204, b""))

    def test_web_page_and_status_endpoint_are_tokenless(self) -> None:
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["Content-Type"])
        self.assertIn(b"viewer-frame", body)
        self.assertIn(b"viewer-diagnostics", body)

        status, headers, body = self.request("GET", "/v1/status")
        status_data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(status_data["status"], "ready")
        self.assertFalse(status_data["frame_available"])

    def test_publisher_requires_token_and_accepts_bounded_jpeg(self) -> None:
        status, _, _ = self.request(
            "POST", "/v1/capture", JPEG_ONE, handler_factory=make_publisher_handler
        )
        self.assertEqual(status, 401)
        status, _, sequence = self.request(
            "POST", "/v1/capture", JPEG_ONE, handler_factory=make_publisher_handler,
            token=PUBLISH_TOKEN,
        )
        self.assertEqual(status, 201)
        self.assertEqual(sequence, b"1")

    def test_diagnostics_are_authenticated_validated_and_latest_only(self) -> None:
        first = diagnostics_snapshot()
        payload = json.dumps(first).encode()
        status, _, _ = self.request(
            "POST", "/v1/capture/diagnostics", payload,
            handler_factory=make_publisher_handler,
        )
        self.assertEqual(status, 401)
        status, _, _ = self.request(
            "POST", "/v1/capture/diagnostics", payload,
            handler_factory=make_publisher_handler, token=PUBLISH_TOKEN,
        )
        self.assertEqual(status, 204)

        status, _, stored = self.request(
            "GET", "/v1/capture/diagnostics", handler_factory=make_publisher_handler,
            token=PUBLISH_TOKEN,
        )
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(stored), first)

        second = dict(first, calls=9, uploaded=4)
        status, _, _ = self.request(
            "POST", "/v1/capture/diagnostics", json.dumps(second).encode(),
            handler_factory=make_publisher_handler, token=PUBLISH_TOKEN,
        )
        self.assertEqual(status, 204)
        status, _, body = self.request("GET", "/v1/status")
        self.assertEqual(json.loads(body)["diagnostics"], second)

        bad = dict(second, unexpected="path/token data is not allowed")
        status, _, _ = self.request(
            "POST", "/v1/capture/diagnostics", json.dumps(bad).encode(),
            handler_factory=make_publisher_handler, token=PUBLISH_TOKEN,
        )
        self.assertEqual(status, 400)
        status, _, _ = self.request(
            "POST", "/v1/capture/diagnostics", b"x" * 4097,
            handler_factory=make_publisher_handler, token=PUBLISH_TOKEN,
        )
        self.assertEqual(status, 413)


class _MemoryRequest:
    def __init__(self, incoming: bytes) -> None:
        self.incoming = io.BytesIO(incoming)
        self.output = io.BytesIO()

    def makefile(self, mode: str, *_args, **_kwargs):
        return self.incoming if "r" in mode else self.output

    def settimeout(self, _seconds: float) -> None:
        pass

    def sendall(self, data: bytes) -> None:
        self.output.write(data)


class _MemoryServer:
    server_name = "localhost"
    server_port = 8765
    timeout = 1


if __name__ == "__main__":
    unittest.main()
