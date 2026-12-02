import os
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from comma import provision, provision_system
from zoompilot import install_capture as capture_installer


class FakeRunner:
    """Emulate systemctl and execute the hook installer without shelling out."""

    def __init__(self, *, fail_start=False):
        self.calls = []
        self.fail_start = fail_start

    def __call__(self, args, **kwargs):
        args = list(args)
        self.calls.append(args)
        if args[0] == "systemctl":
            failed = self.fail_start and args[1:3] == ["enable", "--now"]
            return subprocess.CompletedProcess(args, 1 if failed else 0,
                                               stdout="", stderr="simulated start failure" if failed else "")
        if args[0] == str(provision.sys.executable) and args[1].endswith("install_capture.py"):
            action, root = args[2], Path(args[3])
            try:
                (capture_installer.install if action == "install" else capture_installer.uninstall)(root)
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            except (OSError, ValueError) as exc:
                return subprocess.CompletedProcess(args, 2, stdout="", stderr=str(exc))
        raise AssertionError(f"unexpected external command: {args}")


class ProvisionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.state = self.base / "managed"
        self.unit_dir = self.base / "units"
        self.unit_dir.mkdir()
        self.unit = self.unit_dir / provision.UNIT_NAME
        self.root = self.base / "openpilot"
        self.renderer = self.root / capture_installer.RENDERER_RELATIVE
        self.renderer.parent.mkdir(parents=True)
        self.pristine = (
            "import raylib_nb as rl\n"
            "class Gui:\n"
            "  def render(self):\n"
            "    def draw():\n"
            "        rl.end_drawing()\n"
        ).encode()
        self.renderer.write_bytes(self.pristine)
        self.renderer.chmod(0o640)
        self.renderer_mode = self.renderer.stat().st_mode & 0o777
        self.original_blob = capture_installer.UPSTREAM_BLOB
        capture_installer.UPSTREAM_BLOB = capture_installer.blob_sha(self.pristine)
        self.addCleanup(setattr, capture_installer, "UPSTREAM_BLOB", self.original_blob)
        self.user_home = self.base / "ui-home"
        self.user_home.mkdir()
        self.ui_uid = os.getuid()
        self.runner = FakeRunner()

        self.system_patches = [
            mock.patch.object(provision_system, "get_ui_user", return_value=("comma", self.ui_uid, self.user_home)),
            mock.patch.object(provision_system, "discover_openpilot_root", side_effect=lambda value=None: Path(value or self.root).resolve()),
            mock.patch.object(provision_system, "resolve_python", return_value=str(Path(provision.sys.executable))),
            mock.patch.object(provision_system, "check_capture_dependencies", return_value={"numpy": True, "pillow": True}),
            mock.patch.object(provision_system, "detect_wifi_interface", return_value={"name": "wlan0", "ipv4": "192.168.1.9"}),
        ]
        for patcher in self.system_patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def install(self, runner=None, ready=True):
        return provision.install(
            self.root, runner=runner or self.runner, state_dir=self.state,
            unit_dir=self.unit_dir, ui_user=("comma", self.ui_uid, self.user_home),
            readiness_check=lambda _address, _publisher: ready,
        )

    def test_preflight_conflict_refuses_without_mutations(self):
        self.unit.write_bytes(b"administrator-owned unit\n")
        self.unit.chmod(0o640)
        original_unit = self.unit.read_bytes()
        original_mode = self.unit.stat().st_mode & 0o777
        original_renderer = self.renderer.read_bytes()
        with self.assertRaisesRegex(provision.ProvisionError, "unowned service unit"):
            self.install()
        self.assertEqual(self.runner.calls, [])
        self.assertFalse(self.state.exists())
        self.assertEqual(self.unit.read_bytes(), original_unit)
        self.assertEqual(self.unit.stat().st_mode & 0o777, original_mode)
        self.assertEqual(self.renderer.read_bytes(), original_renderer)

    def test_success_is_idempotent_and_reuses_publisher_token(self):
        capture_path = self.user_home / provision.CAPTURE_CONFIG_RELATIVE
        capture_path.parent.mkdir(parents=True)
        capture_path.write_text('{"url":"http://127.0.0.1:8766","token":"existing-publisher-token"}\n')
        capture_path.chmod(0o600)
        existing_capture = capture_path.read_bytes()
        first = self.install()
        renderer_after_install = self.renderer.read_bytes()
        state_manifest = (self.state / provision.MANIFEST).read_bytes()
        second = self.install()
        env = (self.state / provision.ENV_FILE).read_text()
        self.assertEqual(first["viewer_token"], second["viewer_token"])
        self.assertEqual(first["address"], "192.168.1.9")
        self.assertIn("COMMA_PUBLISHER_TOKEN=existing-publisher-token\n", env)
        self.assertEqual((self.state / provision.CAPTURE_FILE).read_bytes(), provision._capture_config("existing-publisher-token"))
        self.assertEqual((self.state / provision.MANIFEST).read_bytes(), state_manifest)
        self.assertEqual(self.renderer.read_bytes(), renderer_after_install)
        self.assertEqual(capture_path.read_bytes(), existing_capture)
        self.assertEqual([call[1:3] for call in self.runner.calls if call[0] == "systemctl"],
                         [["daemon-reload"], ["enable", "--now"], ["daemon-reload"], ["enable", "--now"]])

    def test_unpinned_renderer_is_rejected_before_any_changes(self):
        unexpected = self.pristine + b"# local changes\n"
        self.renderer.write_bytes(unexpected)
        with self.assertRaisesRegex(provision.ProvisionError, "not pinned"):
            self.install()
        self.assertEqual(self.runner.calls, [])
        self.assertEqual(self.renderer.read_bytes(), unexpected)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.unit.exists())

    def test_unhealthy_sender_restores_existing_files(self):
        with self.assertRaisesRegex(provision.ProvisionError, "did not become ready"):
            self.install(ready=False)
        self.assertEqual(self.renderer.read_bytes(), self.pristine)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.unit.exists())

    def test_status_reports_endpoint_and_health_without_credentials(self):
        installed = self.install()
        with mock.patch.object(provision, "_wait_for_sender", return_value=True):
            result = provision.status(runner=self.runner, state_dir=self.state, unit_dir=self.unit_dir)
        self.assertEqual(result["enabled"], "yes")
        self.assertEqual(result["hook"], "verified")
        self.assertEqual(result["endpoint"], "192.168.1.9:8765")
        self.assertEqual(result["publisher"], "ready")
        self.assertNotIn(installed["viewer_token"], str(result))

    def test_service_start_failure_rolls_back_all_managed_changes(self):
        self.unit_dir.joinpath("unrelated.service").write_bytes(b"leave this alone\n")
        failed_runner = FakeRunner(fail_start=True)
        with self.assertRaisesRegex(provision.ProvisionError, "service start failed"):
            self.install(failed_runner)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.renderer.read_bytes(), self.pristine)
        self.assertEqual(self.renderer.stat().st_mode & 0o777, self.renderer_mode)
        self.assertEqual((self.unit_dir / "unrelated.service").read_bytes(), b"leave this alone\n")
        self.assertIn(["systemctl", "disable", "--now", provision.UNIT_NAME], failed_runner.calls)

    def test_uninstall_restores_renderer_and_preserves_unowned_files_exactly(self):
        capture_path = self.user_home / provision.CAPTURE_CONFIG_RELATIVE
        capture_path.parent.mkdir(parents=True)
        capture_path.write_bytes(b'{"url":"http://127.0.0.1:8766","token":"existing-token"}\n')
        capture_path.chmod(0o600)
        original_capture = capture_path.read_bytes()
        unrelated = self.unit_dir / "other.service"
        unrelated.write_bytes(b"another service\n")
        unrelated.chmod(0o640)
        unrelated_bytes = unrelated.read_bytes()
        unrelated_mode = unrelated.stat().st_mode & 0o777

        self.install()
        removed = provision.uninstall(
            runner=self.runner, openpilot_root=self.root, state_dir=self.state,
            unit_dir=self.unit_dir,
        )

        self.assertEqual(removed["removed"], "yes")
        self.assertFalse(self.state.exists())
        self.assertFalse(self.unit.exists())
        self.assertEqual(self.renderer.read_bytes(), self.pristine)
        self.assertEqual(self.renderer.stat().st_mode & 0o777, self.renderer_mode)
        self.assertFalse((self.root / capture_installer.HOOK_RELATIVE).exists())
        self.assertEqual(capture_path.read_bytes(), original_capture)
        self.assertEqual(unrelated.read_bytes(), unrelated_bytes)
        self.assertEqual(unrelated.stat().st_mode & 0o777, unrelated_mode)


class ProvisionSystemTests(unittest.TestCase):
    def test_read_only_mount_is_restored_when_unit_operation_fails(self):
        with mock.patch.object(provision_system, "check_systemd_ready"), \
             mock.patch.object(provision_system, "_unit_mount_read_only", side_effect=[True, False, False, True]), \
             mock.patch.object(provision_system.os, "geteuid", return_value=0), \
             mock.patch.object(provision_system, "_run", return_value=mock.Mock(returncode=0)) as run:
            with self.assertRaisesRegex(RuntimeError, "unit write failed"):
                with provision_system.writable_unit_mount():
                    raise RuntimeError("unit write failed")
        self.assertEqual(run.call_args_list, [
            mock.call(["mount", "-o", "rw,remount", "/"], timeout=15),
            mock.call(["mount", "-o", "ro,remount", "/"], timeout=15),
        ])

    def test_sender_unit_waits_for_network_and_comma_service(self):
        unit = provision_system.sender_unit_text(
            python="/opt/venv/bin/python", user="comma", state_dir=Path("/var/lib/mirror"),
            interface="wlan0",
        )
        self.assertIn("After=network-online.target boot.service comma.service", unit)
        self.assertIn("Wants=network-online.target", unit)

    def test_sender_unit_rejects_non_private_viewer_host(self):
        with self.assertRaisesRegex(ValueError, "RFC1918"):
            provision_system.sender_unit_text(
                python="/usr/bin/python3", user="comma", state_dir=Path("/var/lib/mirror"),
                interface="", viewer_host="8.8.8.8",
            )

    def test_detect_wifi_interface_rejects_ambiguous_private_interfaces(self):
        entries = [Path("/sys/class/net/wlan0"), Path("/sys/class/net/wlan1")]

        def is_dir(path):
            return path == Path("/sys/class/net")

        def iterdir(path):
            if path == Path("/sys/class/net"):
                return iter(entries)
            raise AssertionError(f"unexpected directory listing: {path}")

        def exists(path):
            return path.name == "wireless"

        with mock.patch.object(Path, "is_dir", is_dir), \
             mock.patch.object(Path, "iterdir", iterdir), \
             mock.patch.object(Path, "exists", exists), \
             mock.patch.object(provision_system, "_ipv4", side_effect={"wlan0": "192.168.1.5", "wlan1": "10.0.0.5"}.get):
            with self.assertRaisesRegex(ValueError, "multiple addressed Wi-Fi interfaces"):
                provision_system.detect_wifi_interface()

    def test_ipv4_helper_refuses_public_address(self):
        class FakeSocket:
            def __init__(self, *_args):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def fileno(self):
                return 7

        public = socket.inet_aton("8.8.8.8")
        with mock.patch("socket.socket", FakeSocket), \
             mock.patch("fcntl.ioctl", return_value=b"\0" * 20 + public):
            self.assertIsNone(provision_system._ipv4("wlan0"))

    def test_resolve_python_preserves_venv_symlink_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "python-real"
            target.write_text("#!/bin/sh\nexit 0\n")
            target.chmod(0o755)
            venv = root / ".venv" / "bin"
            venv.mkdir(parents=True)
            alias = venv / "python"
            alias.symlink_to(target)
            with mock.patch.object(provision_system, "_service_properties", return_value={}), \
                 mock.patch.object(provision_system, "AGNOS_PYTHON", root / "missing-python"), \
                 mock.patch.object(provision_system.sys, "executable", str(root / "missing-executable")):
                self.assertEqual(provision_system.resolve_python(root), str(alias))


if __name__ == "__main__":
    unittest.main()
