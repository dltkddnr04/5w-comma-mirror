from __future__ import annotations

import io
import json
import time
import unittest

from comma.frame_sender import (
    FrameError,
    LatestFrame,
    make_publisher_handler,
    make_viewer_handler,
    serve,
    _is_allowed_viewer_host,
)


JPEG_ONE = b"\xff\xd8fixture-one\xff\xd9"
JPEG_TWO = b"\xff\xd8fixture-two\xff\xd9"
TOKEN = "fixture-test-token"


class LatestFrameTests(unittest.TestCase):
    def test_latest_frame_replaces_pending_and_is_consumed_once(self) -> None:
        frames = LatestFrame()
        self.assertEqual(frames.publish(JPEG_ONE), 1)
        self.assertEqual(frames.publish(JPEG_TWO), 2)
        self.assertEqual(frames.take(), (2, JPEG_TWO))
        self.assertIsNone(frames.take())
        self.assertEqual(frames.publish(JPEG_ONE), 3)

    def test_invalid_or_oversized_jpeg_is_rejected(self) -> None:
        frames = LatestFrame(max_bytes=8)
        for payload in (b"not jpeg", b"\xff\xd8no end", b"\xff\xd8\xff\xd9x"):
            with self.subTest(payload=payload), self.assertRaises(FrameError):
                frames.publish(payload)
        self.assertIsNone(frames.take())

    def test_max_bytes_must_stay_within_global_bound(self) -> None:
        with self.assertRaises(ValueError):
            LatestFrame(max_bytes=0)

    def test_viewer_bind_is_limited_to_loopback_or_rfc1918(self) -> None:
        self.assertTrue(_is_allowed_viewer_host("127.0.0.1"))
        self.assertTrue(_is_allowed_viewer_host("10.4.5.6"))
        self.assertTrue(_is_allowed_viewer_host("172.31.1.9"))
        self.assertTrue(_is_allowed_viewer_host("192.168.1.4"))
        self.assertFalse(_is_allowed_viewer_host("0.0.0.0"))
        self.assertFalse(_is_allowed_viewer_host("8.8.8.8"))

    def test_server_requires_distinct_viewer_and_publisher_tokens(self) -> None:
        with self.assertRaisesRegex(ValueError, "tokens must be distinct"):
            serve("127.0.0.1", 8765, "shared", 8766, "shared")

    def test_expired_frame_is_discarded(self) -> None:
        frames = LatestFrame(frame_ttl_seconds=0.01)
        frames.publish(JPEG_ONE)
        time.sleep(0.02)
        self.assertIsNone(frames.take())


class FixtureHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.frames = LatestFrame()

    def request(
        self,
        method: str,
        path: str,
        body: bytes = b"",
        token: str | None = TOKEN,
        handler_factory=make_viewer_handler,
        server_token: str = TOKEN,
    ):
        headers = {"Host": "localhost", "Content-Length": str(len(body))}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        header_text = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
        raw = f"{method} {path} HTTP/1.1\r\n{header_text}\r\n".encode("ascii") + body
        request = _MemoryRequest(raw)
        server = _MemoryServer()
        handler = handler_factory(self.frames, server_token)(request, ("127.0.0.1", 54321), server)
        del handler
        response = request.output.getvalue()
        head, payload = response.split(b"\r\n\r\n", 1)
        lines = head.decode("iso-8859-1").split("\r\n")
        status = int(lines[0].split()[1])
        response_headers = {}
        for line in lines[1:]:
            name, value = line.split(":", 1)
            response_headers[name] = value.strip()
        return status, response_headers, payload

    def test_requires_token_and_returns_empty_when_unavailable(self) -> None:
        status, _, _ = self.request("GET", "/v1/frame", token=None)
        self.assertEqual(status, 401)
        status, _, _ = self.request("GET", "/v1/frame")
        self.assertEqual(status, 204)

    def test_interest_is_authenticated_and_frame_pull_opens_lease(self) -> None:
        status, _, _ = self.request(
            "GET", "/v1/capture/interest", token=None,
            handler_factory=make_publisher_handler, server_token="publisher-secret",
        )
        self.assertEqual(status, 401)
        status, _, body = self.request(
            "GET", "/v1/capture/interest", token="publisher-secret",
            handler_factory=make_publisher_handler, server_token="publisher-secret",
        )
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["interested"])

        status, _, _ = self.request(
            "POST", "/v1/capture", JPEG_ONE, token="publisher-secret",
            handler_factory=make_publisher_handler, server_token="publisher-secret",
        )
        self.assertEqual(status, 201)
        status, headers, frame = self.request(
            "GET", "/v1/frame", token="viewer-secret",
            handler_factory=make_viewer_handler, server_token="viewer-secret"
        )
        self.assertEqual(status, 200)
        self.assertTrue(headers.get("X-Frame-Epoch"))
        self.assertEqual(frame, JPEG_ONE)
        status, _, body = self.request(
            "GET", "/v1/capture/interest", token="publisher-secret",
            handler_factory=make_publisher_handler, server_token="publisher-secret",
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["interested"])

    def test_loopback_fixture_post_and_one_shot_frame_get(self) -> None:
        status, _, sequence = self.request(
            "POST", "/v1/capture", JPEG_ONE,
            handler_factory=make_publisher_handler,
        )
        self.assertEqual(status, 201)
        self.assertTrue(int(sequence) > 0)

        status, headers, body = self.request("GET", "/v1/frame", handler_factory=make_viewer_handler)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        self.assertEqual(headers.get("X-Frame-Sequence"), sequence.decode("ascii"))
        self.assertEqual(body, JPEG_ONE)

        status, _, body = self.request("GET", "/v1/frame", handler_factory=make_viewer_handler)
        self.assertEqual((status, body), (204, b""))

    def test_post_rejects_non_jpeg(self) -> None:
        status, _, _ = self.request(
            "POST", "/v1/fixture", b"not jpeg", handler_factory=make_publisher_handler
        )
        self.assertEqual(status, 400)
        self.assertIsNone(self.frames.take())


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
