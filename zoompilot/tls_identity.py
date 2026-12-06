"""Small strict helper for the sender's enrolled TLS identity certificate."""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
import ssl
import stat
import tempfile


MAX_CERTIFICATE_BYTES = 128 * 1024
MAX_CERTIFICATE_IP_SANS = 4094
_PRIVATE_NETWORKS = tuple(ipaddress.IPv4Network(value) for value in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
))


def certified_ipv4_addresses(path: Path) -> frozenset[str]:
    """Return the bounded IPv4 SAN set, rejecting every other SAN form.

    The certificate is a pinned device identity. Its IP SANs are constrained
    to RFC1918 addresses and are used only as additional endpoint names for
    the same key; they do not broaden the sender's bind interface or subnet.
    """
    certificate = Path(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(certificate, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | nofollow)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_size <= 0 or info.st_size > MAX_CERTIFICATE_BYTES):
                raise ValueError("TLS identity certificate is not a bounded regular file")
            chunks = []
            remaining = MAX_CERTIFICATE_BYTES + 1
            while remaining:
                chunk = os.read(fd, min(16 * 1024, remaining))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            raw = b"".join(chunks)
            if len(raw) != info.st_size or len(raw) > MAX_CERTIFICATE_BYTES:
                raise ValueError("TLS identity certificate changed while reading")
        finally:
            os.close(fd)
        if not raw.startswith(b"-----BEGIN CERTIFICATE-----"):
            raise ValueError("TLS identity certificate is not PEM")
        # CPython exposes the OpenSSL certificate decoder for test support.
        # Parse a private temporary copy of the already bounded public cert so
        # the path inspected by OpenSSL cannot be swapped by a symlink race.
        with tempfile.NamedTemporaryFile(prefix="comma-mirror-cert-", suffix=".pem") as temporary:
            os.chmod(temporary.name, 0o600)
            temporary.write(raw)
            temporary.flush()
            decoded = ssl._ssl._test_decode_cert(temporary.name)
    except (OSError, ValueError, ssl.SSLError, AttributeError) as exc:
        raise ValueError("TLS identity certificate is missing or invalid") from exc
    names = decoded.get("subjectAltName", ())
    if not names or len(names) > MAX_CERTIFICATE_IP_SANS:
        raise ValueError("TLS identity certificate has no bounded IP SAN set")
    addresses = []
    for kind, value in names:
        if kind != "IP Address":
            raise ValueError("TLS identity certificate contains a non-IP SAN")
        try:
            address = ipaddress.IPv4Address(value)
        except ipaddress.AddressValueError as exc:
            raise ValueError("TLS identity certificate contains a non-IPv4 SAN") from exc
        if not any(address in network for network in _PRIVATE_NETWORKS):
            raise ValueError("TLS identity certificate SAN is outside private IPv4 space")
        addresses.append(str(address))
    if len(set(addresses)) != len(addresses):
        raise ValueError("TLS identity certificate contains duplicate IP SANs")
    return frozenset(addresses)
