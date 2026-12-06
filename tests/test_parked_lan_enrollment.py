"""Tests for first-use private LAN enrollment creation and intake."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
import ipaddress
from unittest.mock import patch

from scripts import parked_sender_flow as flow
from scripts import install_webrtc_sender as sender
from zoompilot.tls_identity import certified_ipv4_addresses


OPENSSL = shutil.which("openssl")


@unittest.skipIf(OPENSSL is None, "openssl executable is unavailable")
class ParkedLANEnrollmentTests(unittest.TestCase):
    interface = "wlan0"
    bind = "192.168.25.43"
    scope = "192.168.25.0/24"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="parked-lan-enrollment-")
        self.parent = Path(self.temporary.name).resolve()
        self.parent.chmod(0o700)
        self.directory = self.parent / "enrollment"
        self.uid = os.geteuid()
        self.gid = os.getegid()
        self.openssl = Path(OPENSSL)

    def tearDown(self):
        self.temporary.cleanup()

    def create(self):
        return flow.create_initial_enrollment(
            self.directory, self.interface, self.bind, self.scope,
            service_uid=self.uid, service_gid=self.gid,
            openssl_binary=self.openssl,
        )

    @staticmethod
    def _snapshot(root):
        result = {}
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            payload = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
            result[relative] = (stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid,
                                stat.S_IFMT(info.st_mode), payload)
        return result

    def _files(self):
        private = self.directory / "private"
        self.assertEqual({path.name for path in self.directory.iterdir()},
                         {"private", flow.ENROLLMENT_EXPORT})
        self.assertEqual({path.name for path in private.iterdir()},
                         {"lan.json", "cert.pem", "key.pem"})
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(private.stat().st_mode), 0o700)
        for path in [*private.iterdir(), self.directory / flow.ENROLLMENT_EXPORT]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path.name)
        return (private / "lan.json").read_bytes(), (private / "cert.pem").read_bytes(), \
            (private / "key.pem").read_bytes(), \
            (self.directory / flow.ENROLLMENT_EXPORT).read_bytes()

    def _openssl(self, *args):
        result = subprocess.run(
            [str(self.openssl), *map(str, args)], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=20,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        )
        self.assertEqual(result.returncode, 0, "OpenSSL verification command failed")
        return result.stdout

    def test_atomic_first_creation_exact_files_secret_return_and_crypto(self):
        original_publish = flow._publish_new_directory
        observed = []

        def inspect_then_publish(source, destination):
            source, destination = Path(source), Path(destination)
            self.assertFalse(destination.exists(), "final directory appeared before atomic rename")
            self.assertEqual(source.parent, self.parent)
            self.assertTrue(source.name.startswith(".comma-mirror-enrollment-"))
            staged = source / "private"
            self.assertEqual({path.name for path in staged.iterdir()},
                             {"lan.json", "cert.pem", "key.pem"})
            self.assertTrue((source / flow.ENROLLMENT_EXPORT).is_file())
            self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o700)
            observed.append(True)
            return original_publish(source, destination)

        with patch("scripts.parked_sender_flow._publish_new_directory", side_effect=inspect_then_publish):
            returned = flow.create_initial_enrollment(
                self.directory, self.interface, self.bind, self.scope,
                service_uid=self.uid, service_gid=self.gid, openssl_binary=self.openssl,
            )

        self.assertEqual(observed, [True])
        self.assertEqual(returned[0], str(self.directory))
        self.assertRegex(returned[1], r"^[0-9a-f]{64}$")
        lan_bytes, cert_bytes, key_bytes, export_bytes = self._files()
        self.assertNotIn(cert_bytes.decode("ascii"), repr(returned))
        lan = json.loads(lan_bytes)
        export = json.loads(export_bytes)
        self.assertEqual(set(lan), {"bind", "scope", "interface", "certificate",
                                    "private_key", "browser_viewer"})
        self.assertEqual(set(export), flow.ENROLLMENT_EXPORT_FIELDS)
        self.assertEqual(lan["bind"], f"{self.bind}:8769")
        self.assertEqual(lan["scope"], self.scope)
        self.assertEqual(lan["interface"], self.interface)
        self.assertEqual(lan["certificate"], "private/cert.pem")
        self.assertEqual(lan["private_key"], "private/key.pem")
        self.assertFalse(lan["browser_viewer"])
        self.assertEqual(export["host"], self.bind)
        self.assertEqual(export["port"], 8769)
        self.assertEqual(export["endpoint"], f"https://{self.bind}:8769/v1/pair")
        self.assertEqual(export["certificate_pem"].encode("ascii"), cert_bytes)

        self.assertNotIn("token", lan)
        self.assertNotIn("credential", export)

        certificate_text = self._openssl(
            "x509", "-in", self.directory / "private/cert.pem", "-noout", "-text"
        ).decode("ascii")
        expected_sans = [str(host) for host in ipaddress.IPv4Network(self.scope).hosts()]
        self.assertEqual(re.findall(r"IP Address:([0-9.]+)", certificate_text), expected_sans)
        self.assertEqual(certified_ipv4_addresses(self.directory / "private/cert.pem"),
                         frozenset(expected_sans))
        cert_public = self._openssl("x509", "-in", self.directory / "private/cert.pem",
                                    "-pubkey", "-noout")
        key_public = self._openssl("pkey", "-in", self.directory / "private/key.pem",
                                   "-pubout")
        self.assertEqual(cert_public, key_public)

        payload, digest = flow._read_enrollment(
            self.directory, expected_uid=self.uid, expected_gid=self.gid)
        self.assertEqual(set(payload), flow.ENROLLMENT_FILES)
        self.assertEqual(payload["private/lan.json"], lan_bytes)
        self.assertEqual(payload["private/cert.pem"], cert_bytes)
        self.assertEqual(payload["private/key.pem"], key_bytes)
        expected = flow._sha(flow._canonical({
            name: hashlib.sha256(data).hexdigest() for name, data in sorted(payload.items())
        }))
        self.assertEqual(digest, expected)
        self.assertEqual(list(self.parent.glob(".comma-mirror-enrollment-*")), [])

    def test_wrong_address_scope_and_interface_refuse_without_creating_directory(self):
        cases = (
            ("192.168.26.43", self.scope, self.interface),
            (self.bind, "192.168.26.0/24", self.interface),
            (self.bind, self.scope, "bad interface"),
            ("8.8.8.8", "8.8.8.0/24", self.interface),
            ("100.64.1.2", "100.64.1.0/24", self.interface),
        )
        for bind, scope, interface in cases:
            with self.subTest(bind=bind, scope=scope, interface=interface):
                with self.assertRaises(sender.InstallError):
                    flow.create_initial_enrollment(
                        self.directory, interface, bind, scope,
                        service_uid=self.uid, service_gid=self.gid,
                        openssl_binary=self.openssl,
                    )
                self.assertFalse(self.directory.exists())
                self.assertEqual(list(self.parent.glob(".comma-mirror-enrollment-*")), [])

    def test_dynamic_identity_rejects_subnets_broader_than_254_host_sans(self):
        with self.assertRaisesRegex(sender.InstallError, "bounded /24–/30"):
            flow.create_initial_enrollment(
                self.directory, self.interface, "10.0.0.9", "10.0.0.0/16",
                service_uid=self.uid, service_gid=self.gid, openssl_binary=self.openssl)
        with self.assertRaisesRegex(sender.InstallError, "bounded /24–/30"):
            flow.create_initial_enrollment(
                self.directory, self.interface, "192.168.16.9", "192.168.16.0/20",
                service_uid=self.uid, service_gid=self.gid, openssl_binary=self.openssl)
        with self.assertRaisesRegex(sender.InstallError, "bounded /24–/30"):
            flow.create_initial_enrollment(
                self.directory, self.interface, "192.168.16.9", "192.168.16.0/23",
                service_uid=self.uid, service_gid=self.gid, openssl_binary=self.openssl)
        self.assertFalse(self.directory.exists())
        self.assertEqual(list(self.parent.glob(".comma-mirror-enrollment-*")), [])

    def test_largest_supported_scope_stays_inside_api19_and_certificate_limits(self):
        scope = "192.168.25.0/24"
        flow.create_initial_enrollment(
            self.directory, self.interface, self.bind, scope,
            service_uid=self.uid, service_gid=self.gid, openssl_binary=self.openssl)
        certificate = self.directory / "private/cert.pem"
        addresses = certified_ipv4_addresses(certificate)
        self.assertEqual(len(addresses), 254)
        self.assertIn(self.bind, addresses)
        self.assertLessEqual(certificate.stat().st_size, flow.MAX_CERT_KEY_BYTES)
        self.assertLessEqual((self.directory / flow.ENROLLMENT_EXPORT).stat().st_size,
                             flow.MAX_CERT_KEY_BYTES + flow.MAX_CONFIG_BYTES)
        # Keep the exported PEM and JSON within the API19 picker/parser limits
        # rather than merely within the sender's larger private-file bound.
        self.assertLessEqual(certificate.stat().st_size, 16 * 1024)
        self.assertLessEqual((self.directory / flow.ENROLLMENT_EXPORT).stat().st_size, 16 * 1024)

    def test_existing_enrollment_refuses_without_changing_any_bytes(self):
        self.create()
        before = self._snapshot(self.directory)
        with self.assertRaisesRegex(sender.InstallError, "already exists"):
            self.create()
        self.assertEqual(self._snapshot(self.directory), before)

    def test_tampered_viewer_export_is_rejected_on_read(self):
        self.create()
        export_path = self.directory / flow.ENROLLMENT_EXPORT
        export = json.loads(export_path.read_bytes())
        export["endpoint"] = "https://198.51.100.7:8769/v1/offer"
        export_path.write_bytes(flow._canonical(export))
        with self.assertRaises(sender.InstallError):
            flow._read_enrollment(self.directory, expected_uid=self.uid,
                                  expected_gid=self.gid)


if __name__ == "__main__":
    unittest.main()
