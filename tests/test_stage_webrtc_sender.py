from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from unittest.mock import patch, Mock

from scripts import stage_webrtc_sender as sender
from zoompilot.feed_dispatcher import MirrorIntegrationProcess, _parse_args


class SenderStageTest(unittest.TestCase):
    def test_stage_status_no_clobber_and_remove(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "staged"
            binary = base / "fixture"
            binary.write_bytes(b"synthetic binary fixture")
            with patch.object(sender, "validate_binary", return_value=None):
                sender.stage(root, binary)
                initial = sender.status(root)
                self.assertEqual(sender.stage(root, binary), initial)
                self.assertEqual(sender.status(root), initial)
            self.assertTrue(initial["private_directory_empty"])
            self.assertEqual(stat.S_IMODE((root / "private").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((root / "bin/mirror-integration").stat().st_mode), 0o755)
            unit = (root / f"{sender.NAME}.service").read_text()
            self.assertNotIn("[Install]", unit)
            self.assertEqual(unit, sender.UNIT)
            self.assertIn("/private/approved", unit)
            self.assertIn("/private/lan.json", unit)
            self.assertIn("User=comma", unit)
            self.assertIn("--lan-config", unit)
            self.assertIn("--approval-marker", unit)
            self.assertIn("Restart=no", unit)
            self.assertIn("TimeoutStopSec=15s", unit)
            self.assertFalse(list((root / "private").iterdir()))
            self.assertFalse(any(token in unit for token in ("Bearer ", "token=", "password=")))
            (root / "private/lan.json").write_text("{}")
            with patch.object(sender, "validate_binary", return_value=None):
                self.assertFalse(sender.stage(root, binary)["private_directory_empty"])
            self.assertEqual((root / "private/lan.json").read_text(), "{}")
            with self.assertRaises(ValueError):
                sender.remove(root)
            (root / "private/lan.json").unlink()
            sender.remove(root)
            sender.remove(root)
            self.assertFalse(root.exists())
            self.assertTrue(binary.exists())

    def test_compatibility_rejection_happens_before_any_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, binary = base / "staged", base / "wrong-binary"
            binary.write_bytes(b"not the pinned Linux ARM64 sender")
            metadata = Mock(stdout="path\tother/module\nbuild\tGOOS=linux\nbuild\tGOARCH=arm64\nbuild\tCGO_ENABLED=0\n")
            with patch.object(sender.subprocess, "run", return_value=metadata):
                with self.assertRaisesRegex(ValueError, "expected the Linux ARM64 static"):
                    sender.stage(root, binary)
            self.assertFalse(root.exists())

    def test_staging_contains_only_pinned_capture_and_sender_files(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, binary = base / "staged", base / "fixture"
            binary.write_bytes(b"synthetic binary fixture")
            with patch.object(sender, "validate_binary", return_value=None):
                sender.stage(root, binary)
            self.assertEqual((root / f"{sender.NAME}.service").read_text(), sender.UNIT)
            self.assertEqual(set(sender.SOURCES), {
                path.relative_to(root).as_posix() for path in root.rglob("*.py")
            })
            self.assertFalse((root / "private/lan.json").exists())
            self.assertFalse((root / "private/approved").exists())
            self.assertFalse((root / "etc/systemd/system").exists())
            self.assertTrue(sender.status(root)["private_directory_empty"])

    def test_fake_root_registration_or_start_failure_restores_only_project_paths(self):
        class FakeServiceManager:
            def __init__(self, root, failure):
                self.root, self.failure, self.events = root, failure, []
                self.registered = {"unrelated.service"}
                self.active = {"unrelated.service"}
                self.before = (set(self.registered), set(self.active))

            def register(self, unit_source):
                self.events.append("register")
                self.registered.add(unit_source.name)
                target = self.root / "etc/systemd/system" / unit_source.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(unit_source, target)
                if self.failure == "register":
                    raise RuntimeError("simulated daemon-reload failure")

            def start(self, unit):
                self.events.append("start")
                self.active.add(unit)
                if self.failure == "start":
                    raise RuntimeError("simulated service start failure")

            def rollback(self):
                self.events.append("rollback")
                self.registered, self.active = map(set, self.before)

        def snapshot(root):
            return {path.relative_to(root).as_posix(): (
                    path.is_dir(), path.read_bytes() if path.is_file() else None,
                    stat.S_IMODE(path.stat().st_mode)) for path in root.rglob("*")}

        def restore(root, before):
            for path in sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True):
                if path.relative_to(root).as_posix() not in before:
                    if path.is_dir():
                        path.rmdir()
                    else:
                        path.unlink()
            for relative, (is_dir, content, mode) in sorted(
                    before.items(), key=lambda item: len(Path(item[0]).parts)):
                path = root / relative
                if is_dir:
                    path.mkdir(parents=True, exist_ok=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(content)
                path.chmod(mode)

        def fake_install(staged, fake_root, manager):
            before = snapshot(fake_root)
            owned = fake_root / "data" / sender.NAME
            try:
                shutil.copytree(staged, owned)
                manager.register(owned / f"{sender.NAME}.service")
                manager.start(f"{sender.NAME}.service")
            except Exception:
                manager.rollback()
                restore(fake_root, before)
                raise

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            staged, binary = base / "staged", base / "fixture"
            binary.write_bytes(b"synthetic binary fixture")
            with patch.object(sender, "validate_binary", return_value=None):
                sender.stage(staged, binary)
            for failure, expected_events in (("register", ["register"]),
                                             ("start", ["register", "start"])):
                fake_root = base / f"fake-root-{failure}"
                unrelated = fake_root / "data/openpilot/custom.py"
                unrelated.parent.mkdir(parents=True)
                unrelated.write_bytes(b"user-owned ZoomPilot bytes")
                unrelated.chmod(0o640)
                old_unit = fake_root / "etc/systemd/system/unrelated.service"
                old_unit.parent.mkdir(parents=True)
                old_unit.write_text("[Service]\nExecStart=/user/owned\n")
                before = snapshot(fake_root)
                manager = FakeServiceManager(fake_root, failure)
                old_services = (set(manager.registered), set(manager.active))
                with self.assertRaisesRegex(RuntimeError, "simulated"):
                    fake_install(staged, fake_root, manager)
                self.assertEqual(manager.events, expected_events + ["rollback"])
                self.assertEqual((manager.registered, manager.active), old_services)
                self.assertEqual(snapshot(fake_root), before)

    def test_partial_copy_is_cleaned_up(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            with patch.object(sender, "validate_binary", return_value=None), \
                    patch.object(sender.shutil, "copyfile", side_effect=OSError("fixture failure")):
                with self.assertRaisesRegex(OSError, "fixture failure"):
                    sender.stage(base / "staged", base / "fixture")
            self.assertEqual(list(base.iterdir()), [])

    def test_lan_config_forwarded_only_when_requested(self):
        defaults = MirrorIntegrationProcess().command()
        self.assertNotIn("--lan-config", defaults)
        process = MirrorIntegrationProcess(lan_config=Path("/fixture/lan.json"))
        self.assertEqual(process.command()[-2:], ["--lan-config", "/fixture/lan.json"])
        with self.assertRaises(SystemExit):
            _parse_args(["--synthetic", "--encoder", "libx264", "--lan-config", "/fixture/lan.json"])
