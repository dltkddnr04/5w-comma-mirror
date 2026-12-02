from __future__ import annotations

import unittest

from comma.discovery import (
    DISCOVERY_PORT,
    MAGIC,
    NONCE_BYTES,
    DiscoveryResult,
    handle_request,
    make_request,
    verify_response,
)


TOKEN = "parked-viewer-test-token"
NONCE = bytes(range(NONCE_BYTES))


class DiscoveryProtocolTests(unittest.TestCase):
    def test_request_contains_only_protocol_header_and_nonce(self) -> None:
        request = make_request(NONCE)
        self.assertEqual(request, MAGIC + b"\x01" + NONCE)
        self.assertEqual(len(request), 21)
        self.assertNotIn(TOKEN.encode(), request)

    def test_responder_authenticates_http_port_and_nonce(self) -> None:
        request = make_request(NONCE)
        response = handle_request(request, TOKEN, 8765)
        self.assertIsNotNone(response)
        self.assertEqual(verify_response(response, NONCE, TOKEN, "192.168.1.42"), DiscoveryResult("192.168.1.42", 8765))

    def test_invalid_request_is_ignored(self) -> None:
        self.assertIsNone(handle_request(b"bad", TOKEN, 8765))
        self.assertIsNone(handle_request(make_request(NONCE)[:-1], TOKEN, 8765))
        self.assertIsNone(handle_request(MAGIC + b"\x02" + NONCE, TOKEN, 8765))

    def test_response_rejects_wrong_token_nonce_or_tampering(self) -> None:
        response = handle_request(make_request(NONCE), TOKEN, 8765)
        self.assertIsNone(verify_response(response, NONCE, "wrong-token", "192.168.1.42"))
        self.assertIsNone(verify_response(response, b"x" * NONCE_BYTES, TOKEN, "192.168.1.42"))
        changed = response[:-1] + bytes((response[-1] ^ 1,))
        self.assertIsNone(verify_response(changed, NONCE, TOKEN, "192.168.1.42"))

    def test_response_requires_private_ipv4_source(self) -> None:
        response = handle_request(make_request(NONCE), TOKEN, 8765)
        for address in ("8.8.8.8", "127.0.0.1", "169.254.1.2", "::1"):
            with self.subTest(address=address):
                self.assertIsNone(verify_response(response, NONCE, TOKEN, address))

    def test_invalid_ports_and_tokens_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            handle_request(make_request(NONCE), "", 8765)
        for port in (0, -1, 65536):
            with self.subTest(port=port), self.assertRaises(ValueError):
                handle_request(make_request(NONCE), TOKEN, port)

    def test_fixed_discovery_port(self) -> None:
        self.assertEqual(DISCOVERY_PORT, 8767)


if __name__ == "__main__":
    unittest.main()
