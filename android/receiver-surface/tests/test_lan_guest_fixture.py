from contextlib import ExitStack
import ipaddress
import json
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

SOURCE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SOURCE))
import lan_guest_fixture as fixture


class GuestFixtureTest(unittest.TestCase):
    def test_server_fixture_uses_pairing_and_contains_no_static_bearer(self):
        with tempfile.TemporaryDirectory() as temporary:
            stage = Path(temporary)
            scope = ipaddress.IPv4Network("192.168.240.0/30")
            lan, exported = fixture.prepare(stage, SimpleNamespace(
                host="192.168.240.1", guest="192.168.240.2", interface="cmtest"), scope)
            config = json.loads(lan.read_text())
            enrollment = json.loads(exported)
            self.assertNotIn("token", config)
            self.assertEqual(config["bind"], "192.168.240.1:8769")
            self.assertEqual(enrollment["pairing_endpoint"], "https://192.168.240.1:8769/v1/pair")
            self.assertNotIn("token", enrollment)
            self.assertNotIn("wrong_token", enrollment)

    def test_legacy_shell_status_is_mandatory_and_checked(self):
        guest = fixture.Emulator.__new__(fixture.Emulator)
        guest.adb = ["adb", "-s", "emulator-5554"]
        with patch.object(fixture, "command", return_value=b"done\r\n\r\nCOMMA_GUEST_COMMAND_STATUS=0\r\n"):
            self.assertEqual(guest.shell("test-command"), "done")
        with patch.object(fixture, "command", return_value=b"failure\nCOMMA_GUEST_COMMAND_STATUS=1\n"):
            self.assertEqual(guest.shell("test-command", check=False), ("failure", 1))
            with self.assertRaisesRegex(ValueError, "status 1"):
                guest.shell("test-command")
        with patch.object(fixture, "command", return_value=b"Success\n"):
            with self.assertRaisesRegex(ValueError, "status sentinel"):
                guest.shell("test-command")

    def test_rejects_non_emulator_before_adb(self):
        with patch.object(fixture, "command") as command:
            with self.assertRaisesRegex(ValueError, "emulator serial"):
                fixture.Emulator("tcp-device:5555")
            command.assert_not_called()

    def test_legacy_qemu_addresses_require_known_interface_and_are_cleaned(self):
        guest = Mock()
        guest.shell.side_effect = [
            "inet 10.0.2.15/24 scope global eth0",
            "inet 10.0.2.15/24 scope global eth0",
            "", "", "", "local 192.168.240.1 dev lo src 192.168.240.2", ("", 0), ("", 0),
        ]
        with ExitStack() as cleanup:
            fixture.make_link(guest, "eth0", cleanup, legacy=True)
        self.assertEqual([c.args[0] for c in guest.shell.call_args_list][-2:], [
            "ip addr del 192.168.240.2/30 dev eth0", "ip addr del 192.168.240.1/30 dev eth0",
        ])
        guest.shell.reset_mock(side_effect=True)
        guest.shell.return_value = "inet 10.0.3.15/24 scope global eth0"
        with ExitStack() as cleanup, self.assertRaisesRegex(ValueError, "QEMU NAT eth0"):
            fixture.make_link(guest, "eth0", cleanup, legacy=True)
        self.assertEqual(guest.shell.call_count, 2)

    def test_rejects_dynamic_or_wrong_architecture(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "probe"
            header = bytearray(52)
            header[:7] = b"\x7fELF\x01\x01\x01"
            struct.pack_into("<HH", header, 16, 2, 3)
            struct.pack_into("<I", header, 28, 52)
            struct.pack_into("<HH", header, 42, 32, 1)
            path.write_bytes(header + struct.pack("<I", 1) + bytes(28))
            fixture.static_i386(path)
            path.write_bytes(header + struct.pack("<I", 3) + bytes(28))
            with self.assertRaisesRegex(ValueError, "ELF interpreter"):
                fixture.static_i386(path)
            struct.pack_into("<H", header, 18, 40)
            path.write_bytes(header + struct.pack("<I", 1) + bytes(28))
            with self.assertRaisesRegex(ValueError, "i386"):
                fixture.static_i386(path)

    def test_product_ui_requires_separate_debuggable_api19_x86_package(self):
        package = "io.github.dltkddnr04.commamirror.productuismoke"
        metadata = (f"package: name='{package}' versionCode='' versionName=''\n"
                    "sdkVersion:'19'\napplication-debuggable\nnative-code: 'x86'\n")
        fixture.check_test_package(metadata, package, product_ui=True)
        for bad in (metadata.replace(package, fixture.PACKAGE),
                    metadata.replace(package, package.removesuffix(".productuismoke")),
                    metadata.replace("application-debuggable\n", ""),
                    metadata.replace("'19'", "'21'"),
                    metadata.replace("'x86'", "'armeabi-v7a'"),
                    metadata.replace("'x86'", "'x86' 'armeabi-v7a'")):
            with self.subTest(badging=bad), self.assertRaises(ValueError):
                fixture.check_test_package(bad, package, product_ui=True)
