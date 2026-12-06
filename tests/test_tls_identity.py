"""Strict certificate identity tests for DHCP rebinds within one enrolled LAN."""

import shutil
import subprocess
import tempfile
from pathlib import Path
import unittest

from zoompilot.tls_identity import certified_ipv4_addresses


OPENSSL = shutil.which("openssl")


@unittest.skipIf(OPENSSL is None, "openssl executable is unavailable")
class TLSIdentityTests(unittest.TestCase):
    def create_certificate(self, san, destination):
        key = destination.with_suffix(".key")
        result = subprocess.run(
            [OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-nodes",
             "-days", "2", "-subj", "/CN=synthetic-comma-mirror",
             "-addext", "subjectAltName=" + san,
             "-keyout", str(key), "-out", str(destination)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=False, timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def test_returns_only_the_exact_private_ipv4_san_set(self):
        with tempfile.TemporaryDirectory(prefix="tls-id-") as directory:
            certificate = Path(directory) / "cert.pem"
            self.create_certificate("IP:192.168.25.2,IP:192.168.25.3,IP:192.168.25.4", certificate)
            self.assertEqual(certified_ipv4_addresses(certificate),
                             frozenset({"192.168.25.2", "192.168.25.3", "192.168.25.4"}))

    def test_dns_duplicate_and_public_sans_fail_closed(self):
        for san in (
            "IP:192.168.25.2,DNS:comma-mirror.local",
            "IP:192.168.25.2,IP:192.168.25.2",
            "IP:192.168.25.2,IP:8.8.8.8",
        ):
            with self.subTest(san=san), tempfile.TemporaryDirectory(prefix="tls-id-") as directory:
                certificate = Path(directory) / "cert.pem"
                self.create_certificate(san, certificate)
                with self.assertRaises(ValueError):
                    certified_ipv4_addresses(certificate)

    def test_certificate_file_size_and_symlink_are_bounded(self):
        with tempfile.TemporaryDirectory(prefix="tls-id-") as directory:
            root = Path(directory)
            oversized = root / "oversized.pem"
            oversized.write_bytes(b"x" * (128 * 1024 + 1))
            with self.assertRaises(ValueError):
                certified_ipv4_addresses(oversized)
            target = root / "target.pem"
            target.write_bytes(b"not a cert")
            link = root / "link.pem"
            link.symlink_to(target)
            with self.assertRaises(ValueError):
                certified_ipv4_addresses(link)


if __name__ == "__main__":
    unittest.main()
