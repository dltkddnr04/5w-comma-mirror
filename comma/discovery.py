"""Small nonce-based UDP discovery protocol for a local frame viewer.

Requests contain only a fresh nonce. A responder proves possession of the
nonce in its reply; the requester uses the responder's source IPv4 address as
the HTTP host. The viewer endpoint itself is intended for a trusted private
network and uses no external authentication.
"""

from __future__ import annotations

import ipaddress
import secrets
import socket
import struct
import threading


DISCOVERY_PORT = 8767
DISCOVERY_TIMEOUT_SECONDS = 0.8
MAGIC = b"C5WD"
VERSION = 1
NONCE_BYTES = 16
REQUEST_BYTES = len(MAGIC) + 1 + NONCE_BYTES
RESPONSE_BYTES = REQUEST_BYTES + 2


class DiscoveryResult:
    """A verified private IPv4 endpoint advertised by a responder."""

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port

    def __eq__(self, other: object) -> bool:
        return isinstance(other, DiscoveryResult) and (self.host, self.port) == (other.host, other.port)

    def __repr__(self) -> str:
        return f"DiscoveryResult(host={self.host!r}, port={self.port!r})"


def make_request(nonce: bytes | None = None) -> bytes:
    """Make a discovery request; the nonce is random unless supplied for tests."""
    nonce = secrets.token_bytes(NONCE_BYTES) if nonce is None else nonce
    if len(nonce) != NONCE_BYTES:
        raise ValueError(f"nonce must be exactly {NONCE_BYTES} bytes")
    return MAGIC + bytes((VERSION,)) + nonce


def handle_request(data: bytes, http_port: int) -> bytes | None:
    """Return a nonce-bound port response for a valid request, otherwise None."""
    if not 1 <= http_port <= 65535:
        raise ValueError("HTTP port must be between 1 and 65535")
    if len(data) != REQUEST_BYTES or data[:4] != MAGIC or data[4] != VERSION:
        return None
    return data + struct.pack("!H", http_port)


def _is_private_ipv4(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if not isinstance(address, ipaddress.IPv4Address):
        return False
    return any(address in network for network in (
        ipaddress.ip_network("10.0.0.0/8"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("192.168.0.0/16"),
    ))


def verify_response(data: bytes, nonce: bytes, source_ip: str) -> DiscoveryResult | None:
    """Verify the response and bind its endpoint to the datagram source IPv4."""
    if len(nonce) != NONCE_BYTES or len(data) != RESPONSE_BYTES:
        return None
    if data[:4] != MAGIC or data[4] != VERSION or data[5:21] != nonce:
        return None
    if not _is_private_ipv4(source_ip):
        return None
    port = struct.unpack("!H", data[21:23])[0]
    if port == 0:
        return None
    return DiscoveryResult(source_ip, port)


class DiscoveryResponder:
    """Serve discovery requests on the local network until stopped.

    Run ``serve_forever`` on a background thread. Broadcast discovery can be
    suppressed by some access points; a caller should retain manual settings.
    """

    def __init__(self, http_port: int, host: str = "0.0.0.0", port: int = DISCOVERY_PORT) -> None:
        if not 1 <= http_port <= 65535:
            raise ValueError("HTTP port must be between 1 and 65535")
        if not 0 <= port <= 65535:
            raise ValueError("UDP port must be between 0 and 65535")
        self.http_port = http_port
        self.host = host
        self.port = port

    def serve_forever(self, stop_event: threading.Event | None = None) -> None:
        """Receive small requests with bounded polling and answer their source."""
        stop_event = stop_event or threading.Event()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.5)
            sock.bind((self.host, self.port))
            while not stop_event.is_set():
                try:
                    data, address = sock.recvfrom(128)
                except socket.timeout:
                    continue
                if not _is_private_ipv4(address[0]):
                    continue
                response = handle_request(data, self.http_port)
                if response is not None:
                    try:
                        sock.sendto(response, address)
                    except OSError:
                        continue
