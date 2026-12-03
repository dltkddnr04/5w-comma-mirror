import os
import json
import pwd
import shutil
import socket
import subprocess
import sys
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
        self.start_failures_remaining = 1 if fail_start else 0

    def __call__(self, args, **kwargs):
        args = list(args)
        self.calls.append(args)
        if args[0] == "systemctl":
            failed = args[1:3] == ["enable", "--now"] and self.start_failures_remaining > 0
            if failed:
                self.start_failures_remaining -= 1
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
        self.preview2_sources = {
            name: subprocess.check_output(["git", "show", f"v0.1.0-preview.2:comma/{name}"])
            for name in provision_system.PREVIEW2_MODULE_BLOBS
        }
        self.preview2_capture_helper = subprocess.run(
            ["git", "show", "v0.1.0-preview.2:zoompilot/capture_hook.py"],
            check=True, capture_output=True,
        ).stdout
        self.assertEqual(provision._git_blob_sha(self.preview2_capture_helper),
                         provision_system.PREVIEW2_CAPTURE_HELPER_BLOB)
        self.preview3_sources = {
            name: subprocess.check_output(["git", "show", f"v0.1.0-preview.3:comma/{name}"])
            for name in provision_system.PREVIEW3_MODULE_BLOBS
        }
        for name, contents in self.preview3_sources.items():
            self.assertEqual(provision._git_blob_sha(contents), provision_system.PREVIEW3_MODULE_BLOBS[name])
        self.preview3_capture_helper = subprocess.run(
            ["git", "show", "v0.1.0-preview.3:zoompilot/capture_hook.py"],
            check=True, capture_output=True,
        ).stdout
        self.assertEqual(provision._git_blob_sha(self.preview3_capture_helper),
                         provision_system.PREVIEW3_CAPTURE_HELPER_BLOB)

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

    def install(self, runner=None, ready=True, *, interface=None, viewer_host=None):
        return provision.install(
            self.root, runner=runner or self.runner, state_dir=self.state,
            unit_dir=self.unit_dir, ui_user=("comma", self.ui_uid, self.user_home),
            interface=interface, viewer_host=viewer_host,
            readiness_check=lambda _address: ready,
        )

    def make_preview2_install(self, state_mode, *, interface="wlan0", viewer_host=None):
        """Create the preview.2 v1 state shape with its original two-token env."""
        capture_installer.install(self.root)
        helper = self.root / capture_installer.HOOK_RELATIVE
        helper.write_bytes(self.preview2_capture_helper)
        self.state.mkdir(mode=state_mode)
        self.state.chmod(state_mode)
        package = self.state / provision.PACKAGE_DIR
        package.mkdir(mode=0o755)
        for name, contents in self.preview2_sources.items():
            (package / name).write_bytes(contents)
            (package / name).chmod(0o644)
        (self.state / provision.ENV_FILE).write_text(
            "COMMA_VIEWER_TOKEN=preview2-viewer-token\n"
            "COMMA_PUBLISHER_TOKEN=preview2-publisher-token\n"
        )
        (self.state / provision.ENV_FILE).chmod(0o600)
        (self.state / provision.CAPTURE_FILE).write_bytes(
            provision._capture_config("preview2-publisher-token")
        )
        (self.state / provision.CAPTURE_FILE).chmod(0o600)
        legacy_manifest = {
            "version": 1,
            "openpilot_root": str(self.root.resolve()),
            "unit_path": str(self.unit),
            "user": "comma",
            "uid": self.ui_uid,
            "interface": interface,
            "viewer_host": viewer_host,
            "viewer_token": "preview2-viewer-token",
            "publisher_token": "preview2-publisher-token",
        }
        (self.state / provision.MANIFEST).write_text(
            json.dumps(legacy_manifest, sort_keys=True, separators=(",", ":")) + "\n"
        )
        (self.state / provision.MANIFEST).chmod(0o600)
        old_unit = provision_system.sender_unit_text_preview2(
            python=str(Path(provision.sys.executable)), user="comma", state_dir=self.state,
            interface=interface, viewer_host=viewer_host,
        )
        self.unit.write_text(old_unit)
        self.unit.chmod(0o644)

    def make_preview3_install(self, state_mode=0o755, *, interface="wlan0", viewer_host=None):
        """Create an authentic manifest v2 install from the preview.3 tag."""
        capture_installer.install(self.root)
        helper = self.root / capture_installer.HOOK_RELATIVE
        helper.write_bytes(self.preview3_capture_helper)
        self.state.mkdir(mode=state_mode)
        self.state.chmod(state_mode)
        package = self.state / provision.PACKAGE_DIR
        package.mkdir(mode=0o755)
        for name, contents in self.preview3_sources.items():
            module = package / name
            module.write_bytes(contents)
            module.chmod(0o644)
        (self.state / provision.ENV_FILE).write_text(
            "COMMA_PUBLISHER_TOKEN=preview3-publisher-token\n"
        )
        (self.state / provision.ENV_FILE).chmod(0o600)
        (self.state / provision.CAPTURE_FILE).write_bytes(
            provision._capture_config("preview3-publisher-token")
        )
        (self.state / provision.CAPTURE_FILE).chmod(0o600)
        manifest = {
            "version": 2,
            "openpilot_root": str(self.root.resolve()),
            "unit_path": str(self.unit),
            "user": "comma",
            "uid": self.ui_uid,
            "interface": interface,
            "viewer_host": viewer_host,
            "publisher_token": "preview3-publisher-token",
        }
        (self.state / provision.MANIFEST).write_text(
            json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n"
        )
        (self.state / provision.MANIFEST).chmod(0o600)
        old_unit = provision_system.sender_unit_text(
            python=str(Path(provision.sys.executable)), user="comma", state_dir=self.state,
            interface=interface, viewer_host=viewer_host,
        )
        self.unit.write_text(old_unit)
        self.unit.chmod(0o644)

    @staticmethod
    def snapshot_tree(*roots):
        snapshot = {}
        for root in roots:
            if not root.exists():
                snapshot[root] = None
                continue
            paths = [root, *sorted(root.rglob("*"))]
            for path in paths:
                metadata = path.lstat()
                snapshot[path] = (
                    metadata.st_mode & 0o777,
                    metadata.st_uid,
                    metadata.st_gid,
                    path.read_bytes() if path.is_file() and not path.is_symlink() else None,
                    path.is_symlink(),
                    os.readlink(path) if path.is_symlink() else None,
                )
        return snapshot

    def assert_snapshot_equal(self, expected):
        # Rebuild each expected root recursively, including absent roots.
        roots = {path for path in expected if path in (self.state, self.unit, self.root)}
        actual = self.snapshot_tree(*roots)
        self.assertEqual(actual, expected)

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
        self.assertNotIn("viewer_token", first)
        self.assertNotIn("viewer_token", second)
        self.assertEqual(first["address"], second["address"])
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
        self.assertNotIn("viewer_token", installed)

    def test_readiness_probes_advertised_private_address_and_reads_full_status(self):
        address = "198.51.100.42"
        status = {"status": "ready", "diagnostics": "x" * 2048}
        body = json.dumps(status).encode()

        class Response:
            status = 200

            def read(self, limit):
                self.asserted_limit = limit
                return body[:limit]

        response = Response()
        connection = mock.Mock()
        connection.getresponse.return_value = response
        with mock.patch.object(provision.http.client, "HTTPConnection", return_value=connection) as connect:
            self.assertTrue(provision._wait_for_sender(address, timeout=0.1))
        connect.assert_called_once_with(address, 8765, timeout=1.0)
        connection.request.assert_called_once_with("GET", "/v1/status")
        self.assertGreaterEqual(response.asserted_limit, len(body))
        connection.close.assert_called_once_with()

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

    def test_preview2_install_migrates_both_root_modes_and_bind_modes(self):
        cases = (
            (0o711, "wlan0", None),
            (0o755, "", "192.168.1.45"),
        )
        for state_mode, interface, viewer_host in cases:
            with self.subTest(state_mode=oct(state_mode), viewer_host=viewer_host):
                self.make_preview2_install(state_mode, interface=interface, viewer_host=viewer_host)
                result = self.install(interface=interface, viewer_host=viewer_host)
                manifest = json.loads((self.state / provision.MANIFEST).read_text())
                env = (self.state / provision.ENV_FILE).read_text()
                self.assertEqual(self.state.stat().st_mode & 0o777, 0o755)
                self.assertEqual(manifest["version"], 3)
                self.assertNotIn("viewer_token", manifest)
                self.assertEqual(manifest["publisher_token"], "preview2-publisher-token")
                self.assertEqual(
                    (self.root / capture_installer.HOOK_RELATIVE).read_bytes(),
                    capture_installer.hook_path().read_bytes(),
                )
                self.assertNotIn("COMMA_VIEWER_TOKEN", env)
                self.assertIn("COMMA_PUBLISHER_TOKEN=preview2-publisher-token\n", env)
                self.assertNotIn("viewer_token", result)
                self.assertEqual(manifest["interface"], interface)
                self.assertEqual(manifest["viewer_host"], viewer_host)
                if viewer_host:
                    self.assertIn("--viewer-host 192.168.1.45", self.unit.read_text())
                else:
                    self.assertIn("--viewer-interface wlan0", self.unit.read_text())
                provision.uninstall(
                    runner=self.runner, openpilot_root=self.root, state_dir=self.state,
                    unit_dir=self.unit_dir,
                )
                self.assertEqual(self.renderer.read_bytes(), self.pristine)

    def test_preview2_migration_failure_restores_every_file_and_mode(self):
        self.make_preview2_install(0o755, interface="", viewer_host="192.168.1.45")
        before = self.snapshot_tree(self.state, self.unit, self.root)
        failing_runner = FakeRunner(fail_start=True)
        with mock.patch.object(provision, "_wait_for_preview2_sender", return_value=True):
            with self.assertRaisesRegex(provision.ProvisionError, "service start failed"):
                self.install(failing_runner, interface="", viewer_host="192.168.1.45")
        self.assert_snapshot_equal(before)
        self.assertEqual(
            (self.root / capture_installer.HOOK_RELATIVE).read_bytes(),
            self.preview2_capture_helper,
        )
        self.assertIn(["systemctl", "enable", "--now", provision.UNIT_NAME], failing_runner.calls)
        self.assertGreaterEqual(
            sum(call == ["systemctl", "enable", "--now", provision.UNIT_NAME] for call in failing_runner.calls),
            2,
            "rollback should restart the preview.2 service after restoring its files",
        )

    def test_preview3_install_updates_multi_feed_source_and_capture_helper_only(self):
        self.make_preview3_install()
        capture_path = self.state / provision.CAPTURE_FILE
        env_path = self.state / provision.ENV_FILE
        user_config = self.user_home / provision.CAPTURE_CONFIG_RELATIVE
        user_config.parent.mkdir(parents=True)
        user_config.write_bytes(b'{"url":"http://127.0.0.1:8766","token":"preserved-user-token"}\n')
        user_config.chmod(0o600)
        before_capture = capture_path.read_bytes()
        before_env = env_path.read_bytes()
        before_user_config = user_config.read_bytes()
        before_unit = self.unit.read_bytes()
        before_unit_mode = self.unit.stat().st_mode & 0o777
        old_helper = self.preview3_capture_helper

        result = self.install()

        manifest = json.loads((self.state / provision.MANIFEST).read_text())
        self.assertEqual(manifest["version"], 3)
        self.assertEqual(manifest["publisher_token"], "preview3-publisher-token")
        self.assertNotIn("viewer_token", manifest)
        self.assertNotIn("viewer_token", result)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o755)
        self.assertEqual({path.name for path in (self.state / provision.PACKAGE_DIR).iterdir()},
                         set(provision.PACKAGE_FILES))
        for name in provision.PACKAGE_FILES:
            self.assertEqual((self.state / provision.PACKAGE_DIR / name).read_bytes(),
                             (Path(provision.__file__).parent / name).read_bytes())
        self.assertEqual(capture_path.read_bytes(), before_capture)
        self.assertEqual(env_path.read_bytes(), before_env)
        self.assertEqual(user_config.read_bytes(), before_user_config)
        self.assertEqual(self.unit.read_bytes(), before_unit)
        self.assertEqual(self.unit.stat().st_mode & 0o777, before_unit_mode)
        self.assertEqual((self.root / capture_installer.HOOK_RELATIVE).read_bytes(),
                         capture_installer.hook_path().read_bytes())
        self.assertNotEqual((self.root / capture_installer.HOOK_RELATIVE).read_bytes(), old_helper)

        provision.uninstall(runner=self.runner, openpilot_root=self.root,
                            state_dir=self.state, unit_dir=self.unit_dir)
        self.assertEqual(self.renderer.read_bytes(), self.pristine)

    def test_preview3_update_failure_restores_source_helper_manifest_and_modes(self):
        self.make_preview3_install(state_mode=0o711)
        before = self.snapshot_tree(self.state, self.unit, self.root)

        with self.assertRaisesRegex(provision.ProvisionError, "rolled back"):
            self.install(ready=False)

        self.assert_snapshot_equal(before)
        self.assertEqual((self.root / capture_installer.HOOK_RELATIVE).read_bytes(),
                         self.preview3_capture_helper)
        starts = [call for call in self.runner.calls if call[:2] == ["systemctl", "start"]]
        self.assertGreaterEqual(len(starts), 2, "rollback should restart the old preview.3 service")

    @unittest.skipUnless(sys.platform == "linux", "the deployed sender import runs on Linux")
    def test_staged_sender_imports_as_unprivileged_user(self):
        if os.geteuid() != 0:
            self.skipTest("CI runs this permission check under sudo")
        try:
            nobody = pwd.getpwnam("nobody")
        except KeyError:
            self.skipTest("no nobody account is available")
        if not shutil.which("runuser"):
            self.skipTest("runuser is unavailable")
        self.base.chmod(0o755)
        provision.install(
            self.root, runner=self.runner, state_dir=self.state, unit_dir=self.unit_dir,
            ui_user=(nobody.pw_name, nobody.pw_uid, self.user_home),
            readiness_check=lambda _address: True,
        )
        env = dict(os.environ)
        env["PYTHONPATH"] = str(self.state)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        script = "import comma.frame_sender; assert hasattr(comma.frame_sender, 'ViewerServer')"
        command = ["runuser", "-u", nobody.pw_name, "--", sys.executable, "-B", "-c", script]
        self.state.chmod(0o711)
        denied = subprocess.run(command, env=env, cwd=self.base, capture_output=True, text=True)
        self.assertNotEqual(denied.returncode, 0, "0711 root-owned staging must not expose module names")
        self.state.chmod(0o755)
        subprocess.run(command, check=True, env=env, cwd=self.base, capture_output=True, text=True)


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
