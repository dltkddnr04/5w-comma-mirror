import builtins
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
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
        write("/proc/1/comm", b"systemd\n")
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
            self.assertEqual(fields["init_system"]["status"], "measured")
            self.assertEqual(fields["init_system"]["value"], "systemd")
            self.assertEqual(fields["service_groups"]["status"], "unknown")
            self.assertEqual(fields["service_groups"]["details"]["configured_group_names"], ["comma", "video"])
            self.assertEqual(fields["python_executable"]["status"], "unknown")
            self.assertEqual(fields["python_version"]["status"], "unknown")
            self.assertEqual(fields["python_imports"]["status"], "unknown")
            self.assertEqual(fields["systemctl_sha256"]["value"], hashlib.sha256(systemctl.read_bytes()).hexdigest())
            self.assertEqual(fields["systemctl_path"]["details"]["uid"], systemctl.stat().st_uid)
            self.assertEqual(fields["systemctl_path"]["details"]["gid"], systemctl.stat().st_gid)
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

    def test_inactive_placement_evidence_is_truthful_and_never_video_authority(self):
        with tempfile.TemporaryDirectory(prefix="placement-evidence-test-") as temp:
            root, mountinfo, _systemctl, _node, _commit = self._fixture(temp)
            report = collector.collect(root, mountinfo)
            report["installer_fields"]["architecture"] = {
                "status": "measured", "reason": "synthetic fixture target architecture", "value": "aarch64"
            }
            placement = collector.prepare_inactive_placement_evidence(report, "20.6")
            self.assertTrue(placement["synthetic"])
            self.assertEqual(placement["schema_version"], 2)
            self.assertEqual(placement["evidence_scope"], "inactive-placement-only")
            self.assertEqual(placement["video_capability"], "unknown")
            self.assertNotIn("h264_encoder", placement)
            installer.validate_inactive_placement_evidence(placement, allow_synthetic=True)
            with self.assertRaisesRegex(installer.InstallError, "synthetic"):
                installer.validate_inactive_placement_evidence(placement)
            with self.assertRaisesRegex(installer.InstallError, "unsupported or incomplete schema"):
                installer.validate_target_evidence(placement, allow_synthetic=True)
            for altered in (dict(placement, video_capability="verified"),
                            dict(placement, agnos_release="20.7"),
                            dict(placement, evidence_scope="service-activation")):
                with self.assertRaises(installer.InstallError):
                    installer.validate_inactive_placement_evidence(altered, allow_synthetic=True)
            with self.assertRaisesRegex(ValueError, "exactly 20.6"):
                collector.prepare_inactive_placement_evidence(report, "20.7")

    def test_placement_preparation_refuses_missing_measured_facts(self):
        with tempfile.TemporaryDirectory(prefix="placement-evidence-missing-") as temp:
            root = Path(temp)
            mountinfo = root / "mountinfo"
            mountinfo.write_text("", encoding="ascii")
            report = collector.collect(root, mountinfo)
            with self.assertRaisesRegex(ValueError, "not measured"):
                collector.prepare_inactive_placement_evidence(report, "20.6")

    def test_activation_evidence_builder_uses_observed_single_session_not_claimed_capacity(self):
        report = {
            "report_kind": "diagnostic-not-install-evidence", "synthetic_root": True,
            "installer_fields": {
                "architecture": {"status": "measured", "value": "aarch64"},
                "init_system": {"status": "measured", "value": "systemd"},
                "openpilot_root": {"status": "measured", "value": "/data/openpilot"},
                "zoompilot_commit": {"status": "measured", "value": collector.OPENPILOT_COMMIT},
                "service_account": {"status": "measured", "value": "comma"},
                "service_uid": {"status": "measured", "value": 1000},
                "service_gid": {"status": "measured", "value": 44},
                "primary_group": {"status": "measured", "value": "comma"},
                "unit_directory": {"status": "measured", "value": "/run/systemd/system"},
                "systemctl_path": {"status": "measured", "value": "/usr/bin/systemctl",
                                   "details": {"uid": 0, "gid": 0, "mode": 0o755}},
                "systemctl_sha256": {"status": "measured", "value": "a" * 64},
                "data_mount": {"status": "unknown", "value": {"path": "/data", "filesystem": "ext4"},
                               "details": {"mount_flag_suggests_rw": True}},
            },
        }
        runtime = {"effective_uid": 1000, "effective_gid": 44,
                   "service_groups": ["comma", "video"], "python_version": "3.12.3",
                   "python_imports": list(collector.REQUIRED_IMPORTS)}
        v4l2 = {"driver": "msm_vidc_driver", "card": "msm_vidc_venc",
                "input_format": "NV12", "output_format": "H264", "read_only_query_succeeded": True}
        observation = {
            "schema": collector.ENCODER_OBSERVATION_SCHEMA, "operator_reviewed": True,
            "observed_at_utc": "2026-12-06T00:00:00Z",
            "method": "parked-synthetic-frame-one-session",
            "target": {"agnos_release": "20.6", "architecture": "aarch64",
                       "openpilot_root": "/data/openpilot", "zoompilot_commit": collector.OPENPILOT_COMMIT,
                       "service_uid": 1000, "service_gid": 44},
            "encoder": {"driver": "msm_vidc_driver", "card": "msm_vidc_venc",
                        "input_format": "NV12", "output_format": "H264",
                        "sps_profile": "ConstrainedBaseline", "entropy": "CAVLC",
                        "one_session_output_verified": True},
        }
        evidence = collector.prepare_activation_evidence(
            report, "20.6", observation, runtime=runtime,
            data_write_rename=True, v4l2=v4l2)
        installer.validate_target_evidence(evidence, allow_synthetic=True)
        self.assertTrue(evidence["synthetic"])
        self.assertEqual(evidence["h264_encoder"]["max_sessions"], 1)
        with self.assertRaisesRegex(installer.InstallError, "synthetic"):
            installer.validate_target_evidence(evidence)
        for altered in (
            {**observation, "encoder": {**observation["encoder"], "one_session_output_verified": False}},
            {**observation, "encoder": {**observation["encoder"], "max_sessions": 3}},
            {**observation, "target": {**observation["target"], "service_uid": 999}},
        ):
            with self.assertRaises(ValueError):
                collector.prepare_activation_evidence(
                    report, "20.6", altered, runtime=runtime,
                    data_write_rename=True, v4l2=v4l2)
        with self.assertRaises(ValueError):
            collector.prepare_activation_evidence(
                report, "20.6", observation, runtime=runtime,
                data_write_rename=False, v4l2=v4l2)

    def test_pid1_proc_reader_accepts_zero_reported_size_but_bounds_actual_bytes(self):
        with tempfile.TemporaryDirectory(prefix="proc-comm-zero-size-") as temp:
            root = Path(temp)
            path = root / "proc/1/comm"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"systemd\n")
            real_fstat = os.fstat

            def zero_size(fd):
                info = real_fstat(fd)
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink,
                                       st_dev=info.st_dev, st_ino=info.st_ino, st_size=0)

            with patch.object(collector.os, "fstat", side_effect=zero_size):
                self.assertEqual(collector.read_pid1_comm(root), b"systemd\n")
            path.write_bytes(b"x" * 4097)
            real_lstat = collector._safe_lstat

            def zero_lstat_size(path_root, absolute):
                info = real_lstat(path_root, absolute)
                return SimpleNamespace(st_mode=info.st_mode, st_nlink=info.st_nlink,
                                       st_dev=info.st_dev, st_ino=info.st_ino, st_size=0)

            with patch.object(collector, "_safe_lstat", side_effect=zero_lstat_size), \
                    patch.object(collector.os, "fstat", side_effect=zero_size):
                self.assertIsNone(collector.read_pid1_comm(root))

    def test_activation_probe_uses_root_owned_stage_and_comma_owned_private_path(self):
        data = Path("/data")
        stage = data / "5w-comma-mirror-webrtc"
        private = stage / "private"
        rows = {
            data: SimpleNamespace(st_mode=0o40755, st_uid=0, st_gid=0, st_dev=42),
            stage: SimpleNamespace(st_mode=0o40755, st_uid=0, st_gid=0, st_dev=42),
            private: SimpleNamespace(st_mode=0o40700, st_uid=1000, st_gid=1000, st_dev=42),
        }
        with patch.object(Path, "lstat", autospec=True, side_effect=lambda path: rows[path]):
            self.assertEqual(collector._staged_probe_base(data, stage, 1000, 1000), private)
            rows[private].st_dev = 43
            with self.assertRaisesRegex(ValueError, "safely staged"):
                collector._staged_probe_base(data, stage, 1000, 1000)
            rows[private].st_dev = 42
            rows[stage].st_uid = 1000
            with self.assertRaisesRegex(ValueError, "safely staged"):
                collector._staged_probe_base(data, stage, 1000, 1000)

    def test_private_data_probe_renames_and_removes_only_its_temporary_child(self):
        with tempfile.TemporaryDirectory(prefix="data-rename-probe-") as temp:
            data = Path(temp) / "data"
            data.mkdir()
            self.assertTrue(collector.probe_data_write_rename(data))
            self.assertEqual(list(data.iterdir()), [])
            with patch.object(collector.os, "geteuid", return_value=0):
                with self.assertRaisesRegex(ValueError, "not root"):
                    collector.probe_data_write_rename(data)
            self.assertEqual(list(data.iterdir()), [])

    def test_service_python_probe_is_bounded_and_never_runs_zoom_pilot_main(self):
        payload = json.dumps({"version": "3.12.3", "imports": list(collector.REQUIRED_IMPORTS)}).encode()
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            os.write(kwargs["pass_fds"][0], payload)
            return SimpleNamespace(returncode=0)

        with patch.object(collector.subprocess, "run", side_effect=fake_run):
            self.assertEqual(collector.probe_service_python(), {
                "version": "3.12.3", "imports": list(collector.REQUIRED_IMPORTS)})
        argv, kwargs = calls[0]
        self.assertEqual(argv[:4], [collector.SERVICE_PYTHON, "-E", "-s", "-B"])
        self.assertEqual(kwargs["cwd"], collector.SENDER_INSTALL_ROOT)
        self.assertEqual(kwargs["timeout"], 15)
        self.assertIn("importlib.import_module", argv[-1])
        self.assertNotIn("selfdrive.ui", argv[-1])

    def test_encoder_observation_is_bounded_private_json(self):
        observation = {"schema": collector.ENCODER_OBSERVATION_SCHEMA, "operator_reviewed": True}
        with tempfile.TemporaryDirectory(prefix="encoder-observation-") as temp:
            path = Path(temp) / "observation.json"
            path.write_text(json.dumps(observation), encoding="utf-8")
            path.chmod(0o600)
            self.assertEqual(collector.read_encoder_observation(path), observation)
            path.write_text('{"schema":"x","schema":"y"}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate"):
                collector.read_encoder_observation(path)
            path.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "owner-only"):
                collector.read_encoder_observation(path)

    def test_internal_v4l2_child_emits_bounded_json_and_exits_successfully(self):
        repository = Path(__file__).resolve().parents[1]
        code = (
            "import json,sys; "
            f"sys.path.insert(0,{str(repository)!r}); "
            "from scripts import collect_webrtc_target_evidence as m; "
            "m.probe_v4l2_readonly=lambda:{'driver':'msm_vidc_driver','card':'msm_vidc_venc',"
            "'input_format':'NV12','output_format':'H264','read_only_query_succeeded':True}; "
            "raise SystemExit(m._internal_v4l2_probe_main())"
        )
        result = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))
        self.assertLessEqual(len(result.stdout), 4096)
        value = json.loads(result.stdout)
        self.assertEqual(value["driver"], "msm_vidc_driver")
        self.assertTrue(value["read_only_query_succeeded"])

        refused = code.replace("m.probe_v4l2_readonly=lambda:",
                               "m.probe_v4l2_readonly=lambda:(_ for _ in ()).throw(ValueError('no device'));")
        result = subprocess.run([sys.executable, "-I", "-c", refused], capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"V4L2 read-only probe refused", result.stderr)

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
