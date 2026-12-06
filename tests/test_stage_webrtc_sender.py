import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

from scripts import stage_webrtc_sender as sender
from zoompilot.feed_dispatcher import MirrorIntegrationProcess, _parse_args


def _stage(root, binary):
    helper = root.parent / f"{root.name}-encoder-fixture"
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    header[16:18] = (3).to_bytes(2, "little")
    header[18:20] = (183).to_bytes(2, "little")
    header[20:24] = (1).to_bytes(4, "little")
    helper.write_bytes(bytes(header) + b"synthetic native encoder fixture")
    return sender.stage(root, binary, helper)


class SenderStageTest(unittest.TestCase):
    def test_stage_status_no_clobber_and_remove(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = base / "staged"
            binary = base / "fixture"
            binary.write_bytes(b"synthetic binary fixture")
            with patch.object(sender, "validate_binary", return_value=None):
                _stage(root, binary)
                initial = sender.status(root)
                self.assertEqual(_stage(root, binary), initial)
                self.assertEqual(sender.status(root), initial)
            self.assertTrue(initial["private_directory_empty"])
            self.assertFalse(initial["activation_default"])
            self.assertEqual(len(initial["manifest_sha256"]), 64)
            self.assertEqual(initial["binary_sha256"], sender._sha256(root / "bin/mirror-integration"))
            self.assertEqual(stat.S_IMODE((root / "private").stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE((root / "bin/mirror-integration").stat().st_mode), 0o755)
            unit = (root / f"{sender.NAME}.service").read_text()
            self.assertNotIn("[Install]", unit)
            self.assertEqual(unit, sender.UNIT)
            self.assertIn("/private/approved", unit)
            self.assertIn("/private/lan.json", unit)
            self.assertIn("User=comma", unit)
            self.assertIn("--lan-config", unit)
            self.assertIn("--mici-socket /data/5w-comma-mirror-webrtc/private/mici.sock", unit)
            self.assertIn("--approval-marker", unit)
            self.assertIn("Restart=on-failure", unit)
            self.assertIn("TimeoutStopSec=15s", unit)
            self.assertFalse(list((root / "private").iterdir()))
            self.assertFalse(any(token in unit for token in ("Bearer ", "token=", "password=")))
            (root / "private/lan.json").write_text("{}")
            with patch.object(sender, "validate_binary", return_value=None):
                self.assertFalse(_stage(root, binary)["private_directory_empty"])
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
                    _stage(root, binary)
            self.assertFalse(root.exists())

    def test_staging_contains_only_pinned_capture_and_sender_files(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, binary = base / "staged", base / "fixture"
            binary.write_bytes(b"synthetic binary fixture")
            with patch.object(sender, "validate_binary", return_value=None):
                _stage(root, binary)
            self.assertEqual((root / f"{sender.NAME}.service").read_text(), sender.UNIT)
            self.assertEqual(set(sender.SOURCES), {
                path.relative_to(root).as_posix() for path in root.rglob("*.py")
            })
            self.assertFalse((root / "private/lan.json").exists())
            self.assertFalse((root / "private/approved").exists())
            self.assertFalse((root / "etc/systemd/system").exists())
            self.assertNotIn("zoompilot/ffmpeg_backend.py", sender.SOURCES)
            self.assertIn("zoompilot/h264_access_unit.py", sender.SOURCES)
            state = sender.status(root)
            manifest = json.loads((root / sender.MANIFEST).read_text())
            self.assertTrue(state["private_directory_empty"])
            self.assertFalse(state["activation_default"])
            self.assertEqual(manifest["classification"], "unsigned-stage-untrusted")
            self.assertEqual(manifest["target"], {"os": "linux", "architecture": "arm64", "cgo": False})
            self.assertNotIn("private/lan.json", json.dumps(manifest))
            self.assertNotIn(sender.MANIFEST, manifest["files"])

            # A clean production stage imports without loading the synthetic
            # FFmpeg module, and its explicit fixture CLI fails closed because
            # that test-only module is deliberately absent from the bundle.
            env = dict(os.environ, PYTHONPATH=str(root), PYTHONDONTWRITEBYTECODE="1")
            imported = subprocess.run(
                [sys.executable, "-c", "import sys; import zoompilot.feed_dispatcher; "
                 "assert 'zoompilot.ffmpeg_backend' not in sys.modules"],
                cwd=root, env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(imported.returncode, 0, imported.stderr)
            synthetic = subprocess.run(
                [sys.executable, "-m", "zoompilot.feed_dispatcher", "--synthetic",
                 "--encoder", "libx264", "--probe-only"],
                cwd=root, env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(synthetic.returncode, 2)
            self.assertIn("synthetic FFmpeg backend is not included", synthetic.stderr)

    def test_manifest_fails_closed_on_tamper_extra_files_and_private_state_is_excluded(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, binary = base / "staged", base / "fixture"
            binary.write_bytes(b"synthetic binary fixture")
            with patch.object(sender, "validate_binary", return_value=None):
                _stage(root, binary)
            original_manifest_digest = sender.status(root)["manifest_sha256"]
            (root / "private/operator-fixture.txt").write_text("synthetic-private", encoding="utf-8")
            # Private files are excluded from the staged payload manifest but
            # status reports their presence; the manifest remains byte-stable.
            manifest_digest = sender.status(root)["manifest_sha256"]
            self.assertEqual(manifest_digest, original_manifest_digest)
            (root / "private/operator-fixture.txt").unlink()

            (root / "comma/media_contract.py").write_bytes(b"changed source")
            with self.assertRaisesRegex(ValueError, "ownership manifest"):
                sender.status(root)

            # Restore the source and verify an unowned file is rejected even
            # if every known file is intact.
            (root / "comma/media_contract.py").write_bytes((sender.REPO / "comma/media_contract.py").read_bytes())
            (root / "unowned.txt").write_text("outside the staged inventory", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "inventory changed"):
                sender.status(root)

    def test_manifest_rejects_unsafe_mode_even_if_contents_match(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root, binary = base / "staged", base / "fixture"
            binary.write_bytes(b"synthetic binary fixture")
            with patch.object(sender, "validate_binary", return_value=None):
                _stage(root, binary)
            target = root / "bin/mirror-integration"
            target.chmod(0o777)
            with self.assertRaisesRegex(ValueError, "permissions"):
                sender.status(root)
            target.chmod(0o4755)
            if stat.S_IMODE(target.stat().st_mode) & 0o7000:
                with self.assertRaisesRegex(ValueError, "permissions"):
                    sender.status(root)
            target.chmod(0o755)
            root.chmod(0o777)
            with self.assertRaisesRegex(ValueError, "root directory permissions"):
                sender.status(root)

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
                _stage(staged, binary)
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
                    _stage(base / "staged", base / "fixture")
            self.assertFalse((base / "staged").exists())
            self.assertTrue((base / "staged-encoder-fixture").is_file())

    def test_lan_config_forwarded_only_when_requested(self):
        defaults = MirrorIntegrationProcess().command()
        self.assertNotIn("--lan-config", defaults)
        process = MirrorIntegrationProcess(lan_config=Path("/fixture/lan.json"))
        self.assertEqual(process.command()[-2:], ["--lan-config", "/fixture/lan.json"])
        with self.assertRaises(SystemExit):
            _parse_args(["--synthetic", "--encoder", "libx264", "--lan-config", "/fixture/lan.json"])
