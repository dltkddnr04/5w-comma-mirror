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


NONCE = bytes(range(NONCE_BYTES))


class DiscoveryProtocolTests(unittest.TestCase):
    def test_request_contains_only_protocol_header_and_nonce(self) -> None:
        request = make_request(NONCE)
        self.assertEqual(request, MAGIC + b"\x01" + NONCE)
        self.assertEqual(len(request), 21)
    def test_responder_echoes_nonce_and_http_port(self) -> None:
        request = make_request(NONCE)
        response = handle_request(request, 8765)
        self.assertIsNotNone(response)
        self.assertEqual(verify_response(response, NONCE, "192.168.1.42"), DiscoveryResult("192.168.1.42", 8765))
        self.assertEqual(response, request + b"\x22\x3d")

    def test_invalid_request_is_ignored(self) -> None:
        self.assertIsNone(handle_request(b"bad", 8765))
        self.assertIsNone(handle_request(make_request(NONCE)[:-1], 8765))
        self.assertIsNone(handle_request(MAGIC + b"\x02" + NONCE, 8765))

    def test_response_rejects_nonce_mismatch_or_malformed_port(self) -> None:
        response = handle_request(make_request(NONCE), 8765)
        self.assertIsNone(verify_response(response, b"x" * NONCE_BYTES, "192.168.1.42"))
        self.assertIsNone(verify_response(response[:-1], NONCE, "192.168.1.42"))
        zero_port = response[:-2] + b"\x00\x00"
        self.assertIsNone(verify_response(zero_port, NONCE, "192.168.1.42"))

    def test_response_requires_private_ipv4_source(self) -> None:
        response = handle_request(make_request(NONCE), 8765)
        for address in ("8.8.8.8", "127.0.0.1", "169.254.1.2", "::1"):
            with self.subTest(address=address):
                self.assertIsNone(verify_response(response, NONCE, address))

    def test_invalid_ports_are_rejected(self) -> None:
        for port in (0, -1, 65536):
            with self.subTest(port=port), self.assertRaises(ValueError):
                handle_request(make_request(NONCE), port)

    def test_fixed_discovery_port(self) -> None:
        self.assertEqual(DISCOVERY_PORT, 8767)


if __name__ == "__main__":
    unittest.main()
