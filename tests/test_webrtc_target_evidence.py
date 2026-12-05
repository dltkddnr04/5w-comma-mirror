import builtins
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts import collect_webrtc_target_evidence as collector
from scripts import install_webrtc_sender as installer


INSTALL_FIELDS = {
    "schema_version", "synthetic", "agnos_release", "architecture", "init_system",
    "openpilot_root", "zoompilot_commit", "service_account", "service_uid", "service_gid",
    "primary_group", "service_groups", "python_executable", "python_version", "python_imports",
    "data_mount", "unit_directory", "systemctl_path", "systemctl_sha256", "h264_encoder",
}


class ReadOnlyTargetEvidenceTests(unittest.TestCase):
    def _fixture(self, base):
        root = Path(base)
        def write(relative, data):
            path = root / relative.lstrip("/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return path

        write("/etc/os-release", b'ID=agnos\nVERSION_ID="20.6"\n')
        write("/etc/passwd", b"root:x:0:0:root:/root:/bin/sh\ncomma:x:1000:44:comma:/data:/bin/sh\n")
        write("/etc/group", b"root:x:0:\ncomma:x:1000:comma\nvideo:x:44:comma\n")
        (root / "run/systemd/system").mkdir(parents=True)
        (root / "etc/systemd/system").mkdir(parents=True)
        (root / "data/openpilot/.git/refs/heads").mkdir(parents=True)
        write("/data/openpilot/.git/HEAD", b"ref: refs/heads/main\n")
        commit = "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0"
        write("/data/openpilot/.git/refs/heads/main", (commit + "\n").encode())
        for relative in (
            "/data/openpilot/openpilot/cereal/messaging.py",
            "/data/openpilot/openpilot/cereal/visionipc.py",
            "/data/openpilot/msgq/visionipc.py",
        ):
            write(relative, b"# fixture path only; never imported\n")
        systemctl = write("/usr/bin/systemctl", b"synthetic systemctl bytes; never executed\n")
        (root / "dev/v4l/by-path").mkdir(parents=True)
        node = root / collector.EXPECTED_ENCODER["device_path"].lstrip("/")
        node.write_bytes(b"metadata-only synthetic node placeholder")
        mountinfo = root / "fixture-mountinfo"
        mountinfo.write_text("36 25 8:1 / /data rw,relatime - ext4 /dev/sda1 rw\n", encoding="ascii")
        return root, mountinfo, systemctl, node, commit

    def _snapshot(self, root):
        result = {}
        for path in root.rglob("*"):
            if path.is_file() and not path.is_symlink():
                result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
        return result

    def test_fake_root_reports_exact_installer_fields_but_never_claims_eligibility(self):
        with tempfile.TemporaryDirectory(prefix="readonly-target-report-") as temp:
            root, mountinfo, systemctl, node, commit = self._fixture(temp)
            before = self._snapshot(root)
            original_open = os.open
            original_path_open = Path.open

            def guard_path_open(path, mode="r", *args, **kwargs):
                rendered = str(path)
                if any(char in mode for char in "wax+"):
                    raise AssertionError("collector attempted a write")
                if "/dev/video" in rendered or "/dev/v4l" in rendered:
                    raise AssertionError("collector opened a V4L path")
                return original_path_open(path, mode, *args, **kwargs)

            def guard_os_open(path, flags, *args, **kwargs):
                rendered = str(path)
                if flags & os.O_ACCMODE != os.O_RDONLY:
                    raise AssertionError("collector attempted a non-read-only open")
                if "/dev/video" in rendered or "/dev/v4l" in rendered:
                    raise AssertionError("collector opened a V4L path")
                return original_open(path, flags, *args, **kwargs)

            with patch("os.open", side_effect=guard_os_open), \
                 patch.object(Path, "open", new=guard_path_open), \
                 patch.object(Path, "write_bytes", side_effect=AssertionError("write_bytes called")), \
                 patch.object(Path, "write_text", side_effect=AssertionError("write_text called")), \
                 patch.object(Path, "mkdir", side_effect=AssertionError("Path.mkdir called")), \
                 patch("os.mkdir", side_effect=AssertionError("mkdir called")), \
                 patch("os.makedirs", side_effect=AssertionError("makedirs called")), \
                 patch("os.rename", side_effect=AssertionError("rename called")), \
                 patch("os.replace", side_effect=AssertionError("replace called")), \
                 patch("os.unlink", side_effect=AssertionError("unlink called")), \
                 patch.object(subprocess, "run", side_effect=AssertionError("subprocess called")), \
                 patch.object(subprocess, "Popen", side_effect=AssertionError("subprocess called")), \
                 patch.object(socket, "socket", side_effect=AssertionError("network called")), \
                 patch.object(socket, "create_connection", side_effect=AssertionError("network called")):
                report = collector.collect(root, mountinfo)

            self.assertEqual(set(report["installer_fields"]), INSTALL_FIELDS)
            self.assertEqual(report["report_schema"], collector.REPORT_SCHEMA)
            self.assertEqual(report["report_kind"], "diagnostic-not-install-evidence")
            self.assertFalse(report["installer_evidence_eligible"])
            self.assertTrue(report["synthetic_root"])
            fields = report["installer_fields"]
            self.assertEqual(fields["agnos_release"]["status"], "unknown")
            self.assertEqual(report["host_diagnostics"]["os_release_version"], "20.6")
            self.assertEqual(fields["architecture"]["status"], "unknown")
            self.assertEqual(fields["zoompilot_commit"]["value"], commit)
            self.assertEqual(fields["service_uid"]["value"], 1000)
            self.assertEqual(fields["service_gid"]["value"], 44)
            self.assertEqual(fields["service_groups"]["status"], "unknown")
            self.assertEqual(fields["service_groups"]["details"]["configured_group_names"], ["comma", "video"])
            self.assertEqual(fields["python_executable"]["status"], "unknown")
            self.assertEqual(fields["python_version"]["status"], "unknown")
            self.assertEqual(fields["python_imports"]["status"], "unknown")
            self.assertEqual(fields["systemctl_sha256"]["value"], hashlib.sha256(systemctl.read_bytes()).hexdigest())
            self.assertEqual(fields["data_mount"]["status"], "unknown")
            self.assertEqual(fields["data_mount"]["value"]["writable"], "unknown")
            self.assertEqual(fields["data_mount"]["value"]["atomic_rename"], "unknown")
            self.assertEqual(fields["h264_encoder"]["status"], "unknown")
            self.assertTrue(all(item["status"] == "unknown" for name, item in fields["h264_encoder"]["value"].items()
                                if name in {"driver", "card", "input_format", "output_format", "requested_profile",
                                            "requested_entropy", "available", "service_access", "max_sessions"}))
            self.assertEqual(report["safety"]["network_used"], False)
            self.assertEqual(report["safety"]["systemctl_executed"], False)
            self.assertEqual(report["safety"]["v4l_device_opened_or_streamed"], False)
            self.assertEqual(self._snapshot(root), before)
            with self.assertRaises(installer.InstallError):
                installer.validate_target_evidence(report)

    def test_missing_facts_stay_missing_or_unknown_and_stdout_cli_has_no_output_option(self):
        with tempfile.TemporaryDirectory(prefix="readonly-target-empty-") as temp:
            root = Path(temp)
            mountinfo = root / "mountinfo"
            mountinfo.write_text("", encoding="ascii")
            report = collector.collect(root, mountinfo)
            fields = report["installer_fields"]
            self.assertEqual(fields["agnos_release"]["status"], "unknown")
            self.assertEqual(fields["service_account"]["status"], "missing")
            self.assertEqual(fields["zoompilot_commit"]["status"], "unknown")
            self.assertEqual(fields["h264_encoder"]["status"], "unknown")
            self.assertFalse(report["installer_evidence_eligible"])

        with self.assertRaises(SystemExit):
            collector.main(["--output", "/tmp/forbidden-output.json"])

    def test_collector_never_imports_zoompilot(self):
        with tempfile.TemporaryDirectory(prefix="readonly-target-import-") as temp:
            root, mountinfo, *_ = self._fixture(temp)
            real_import = builtins.__import__

            def guarded_import(name, *args, **kwargs):
                if name == "zoompilot" or name.startswith("zoompilot."):
                    raise AssertionError("ZoomPilot import attempted")
                return real_import(name, *args, **kwargs)

            with patch("builtins.__import__", side_effect=guarded_import):
                report = collector.collect(root, mountinfo)
            self.assertFalse(report["safety"]["zoompilot_imported_or_executed"])


if __name__ == "__main__":
    unittest.main()
