import builtins
from contextlib import nullcontext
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
from zoompilot import native_v4l2_backend
from zoompilot.native_v4l2_backend import _INPUT_HEADER, _OUTPUT_HEADER


INSTALL_FIELDS = {
    "schema_version", "synthetic", "agnos_release", "architecture", "init_system",
    "openpilot_root", "zoompilot_commit", "service_account", "service_uid", "service_gid",
    "primary_group", "service_groups", "python_executable", "python_version", "python_imports",
    "data_mount", "unit_directory", "systemctl_path", "systemctl_sha256", "h264_encoder",
}


class ReadOnlyTargetEvidenceTests(unittest.TestCase):
    def test_pinned_v4l2_accepts_exact_qualcomm_split_queue_caps_only(self):
        # AGNOS MSM VIDC reports OUTPUT_MPLANE|CAPTURE_MPLANE|STREAMING as
        # device_caps instead of the combined M2M_MPLANE bit.
        collector._validate_pinned_v4l2_capabilities(
            "msm_vidc_driver", "msm_vidc_venc", 0x04203000)
        self.assertEqual(collector._effective_v4l2_capabilities(
            collector.V4L2_CAP_DEVICE_CAPS, 0x04203000), 0x04203000)
        self.assertEqual(collector._effective_v4l2_capabilities(
            collector.V4L2_CAP_STREAMING, 0x04203000), collector.V4L2_CAP_STREAMING)
        collector._validate_pinned_v4l2_capabilities(
            "msm_vidc_driver", "msm_vidc_venc",
            collector.V4L2_CAP_STREAMING | collector.V4L2_CAP_VIDEO_M2M_MPLANE)
        for caps in (
            collector.V4L2_CAP_STREAMING | collector.V4L2_CAP_VIDEO_OUTPUT_MPLANE,
            collector.V4L2_CAP_STREAMING | collector.V4L2_CAP_VIDEO_CAPTURE_MPLANE,
            collector.V4L2_CAP_VIDEO_OUTPUT_MPLANE | collector.V4L2_CAP_VIDEO_CAPTURE_MPLANE,
        ):
            with self.subTest(caps=hex(caps)), self.assertRaisesRegex(ValueError, "capability"):
                collector._validate_pinned_v4l2_capabilities(
                    "msm_vidc_driver", "msm_vidc_venc", caps)
        for driver, card in (("other_driver", "msm_vidc_venc"),
                             ("msm_vidc_driver", "other_card")):
            with self.subTest(driver=driver, card=card), self.assertRaisesRegex(ValueError, "identity"):
                collector._validate_pinned_v4l2_capabilities(
                    driver, card, 0x04203000)

    @staticmethod
    def _cmro(kind, *, captured, epoch, sequence=1, config=b"", payload=b""):
        width, height = 536, 240
        epoch_bytes = epoch.encode("ascii")
        header = _OUTPUT_HEADER.pack(b"CMRO", 1, kind, 0, 0, width, height, sequence,
                                     captured, len(epoch_bytes), len(config), len(payload))
        body = header + epoch_bytes + config + payload
        return len(body).to_bytes(4, "big") + body

    @staticmethod
    def _target_report():
        commit = collector.OPENPILOT_COMMIT
        values = {
            "architecture": "aarch64", "init_system": "systemd",
            "openpilot_root": "/data/openpilot", "zoompilot_commit": commit,
            "service_account": "comma", "service_uid": 1000, "service_gid": 44,
            "unit_directory": "/run/systemd/system",
        }
        return {"installer_fields": {
            name: {"status": "measured", "value": value} for name, value in values.items()
        }}

    def test_probe_guard_refuses_a_concurrent_local_proof(self):
        with tempfile.TemporaryDirectory(prefix="encoder-probe-guard-") as temp:
            helper = Path(temp) / "test-helper"
            helper.write_bytes(b"fixture; never executed")
            with patch.object(collector, "SENDER_INSTALL_ROOT", temp):
                with collector._local_probe_guard(helper):
                    with self.assertRaisesRegex(ValueError, "another local encoder probe"):
                        with collector._local_probe_guard(helper):
                            self.fail("a second probe obtained the lock")
                private = Path(temp) / "private"
                private.mkdir()
                (private / "approved").write_text("fixture marker")
                with self.assertRaisesRegex(ValueError, "registered or approved"):
                    with collector._local_probe_guard(helper):
                        self.fail("a probe ran with the Sender approval marker")

    def test_ion_preflight_checks_exact_node_and_effective_open_without_allocating(self):
        gpu_gid = 44
        node = SimpleNamespace(st_mode=collector.stat.S_IFCHR | 0o660, st_uid=0,
                               st_gid=gpu_gid, st_dev=1, st_ino=2, st_rdev=3)
        with patch.object(collector.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=gpu_gid)), \
                patch.object(collector.os, "lstat", return_value=node), \
                patch.object(collector.os, "open", return_value=17) as open_file, \
                patch.object(collector.os, "fstat", return_value=node), \
                patch.object(collector.os, "close") as close_file:
            self.assertIsNone(collector.probe_ion_device_access())
        self.assertEqual(open_file.call_args.args[0], "/dev/ion")
        flags = open_file.call_args.args[1]
        self.assertTrue(flags & os.O_RDWR)
        self.assertTrue(flags & getattr(os, "O_CLOEXEC", 0))
        self.assertTrue(flags & getattr(os, "O_NOFOLLOW", 0))
        close_file.assert_called_once_with(17)

    def test_ion_preflight_rejects_missing_or_wrong_node_before_open(self):
        with patch.object(collector.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=44)), \
                patch.object(collector.os, "lstat", side_effect=FileNotFoundError), \
                patch.object(collector.os, "open") as open_file:
            with self.assertRaisesRegex(ValueError, "/dev/ion is missing"):
                collector.probe_ion_device_access()
            open_file.assert_not_called()

        wrong_nodes = (
            ("not a character device", SimpleNamespace(st_mode=collector.stat.S_IFREG | 0o660,
                                                       st_uid=0, st_gid=44)),
            ("not a character device", SimpleNamespace(st_mode=collector.stat.S_IFLNK | 0o660,
                                                       st_uid=0, st_gid=44)),
            ("root:gpu with mode 0660", SimpleNamespace(st_mode=collector.stat.S_IFCHR | 0o660,
                                                         st_uid=1000, st_gid=44)),
            ("root:gpu with mode 0660", SimpleNamespace(st_mode=collector.stat.S_IFCHR | 0o660,
                                                         st_uid=0, st_gid=1000)),
            ("root:gpu with mode 0660", SimpleNamespace(st_mode=collector.stat.S_IFCHR | 0o600,
                                                         st_uid=0, st_gid=44)),
            ("root:gpu with mode 0660", SimpleNamespace(st_mode=collector.stat.S_IFCHR | 0o666,
                                                         st_uid=0, st_gid=44)),
        )
        for message, node in wrong_nodes:
            with self.subTest(message=message, info=node), \
                    patch.object(collector.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=44)), \
                    patch.object(collector.os, "lstat", return_value=node), \
                    patch.object(collector.os, "open") as open_file:
                with self.assertRaisesRegex(ValueError, message):
                    collector.probe_ion_device_access()
                open_file.assert_not_called()

    def test_ion_preflight_reports_dac_denial_and_detects_replaced_node(self):
        node = SimpleNamespace(st_mode=collector.stat.S_IFCHR | 0o660, st_uid=0,
                               st_gid=44, st_dev=1, st_ino=2, st_rdev=3)
        common = (patch.object(collector.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=44)),
                  patch.object(collector.os, "lstat", return_value=node))
        with common[0], common[1], patch.object(collector.os, "open", side_effect=PermissionError):
            with self.assertRaisesRegex(ValueError, "effective O_RDWR access.*denied"):
                collector.probe_ion_device_access()

        replaced = SimpleNamespace(st_mode=collector.stat.S_IFCHR | 0o660, st_uid=0,
                                   st_gid=44, st_dev=1, st_ino=9, st_rdev=3)
        with common[0], common[1], patch.object(collector.os, "open", return_value=17), \
                patch.object(collector.os, "fstat", return_value=replaced), \
                patch.object(collector.os, "close") as close_file:
            with self.assertRaisesRegex(ValueError, "changed or has unexpected ownership"):
                collector.probe_ion_device_access()
            close_file.assert_called_once_with(17)

    def test_supervised_probe_uses_one_three_frame_session_and_waits_for_idr(self):
        from scripts import stage_webrtc_sender as stager
        from scripts import verify_webrtc_sender_bundle as verifier

        captured = (1_234_567_890_000, 1_234_617_890_000, 1_234_667_890_000)
        epoch = "probe-0123456789abcdef"
        config = b"\x00\x00\x00\x01\x67\x42\xe0\x1f\x01\x00\x00\x00\x01\x68\xce"
        idr = b"\x00\x00\x00\x01\x65\x88\x84"
        pframe = b"\x00\x00\x00\x01\x41\x9a"
        stdout = self._cmro(0, captured=captured[0], epoch=epoch, config=config)
        stdout += self._cmro(1, captured=captured[0], epoch=epoch, sequence=1, payload=idr)
        stdout += self._cmro(2, captured=captured[1], epoch=epoch, sequence=2, payload=pframe)
        stdout += self._cmro(2, captured=captured[2], epoch=epoch, sequence=3, payload=pframe)
        calls = []
        probe_order = []

        def ion_preflight():
            probe_order.append("ion")

        def activation_probes(_report):
            probe_order.append("v4l2-and-other-probes")
            return {"v4l2": {"driver": "msm_vidc_driver", "card": "msm_vidc_venc",
                             "input_format": "NV12", "output_format": "H264"}}

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            data = kwargs["input"]
            headers = []
            offset = 0
            while offset < len(data):
                header = _INPUT_HEADER.unpack(data[offset:offset + _INPUT_HEADER.size])
                headers.append(header)
                record_length = (_INPUT_HEADER.size + header[11] + header[12])
                offset += record_length
            self.assertEqual(offset, len(data))
            self.assertEqual(len(headers), 3)
            self.assertEqual(headers[0][:8], (b"CMRI", 1, 1, 0, 0, 536, 240, 536 * 4))
            self.assertEqual(headers[0][8], 0)
            self.assertEqual([header[9] for header in headers], [1, 2, 3])
            self.assertEqual([header[10] for header in headers], list(captured))
            self.assertEqual(len({header[11] for header in headers}), 1)
            self.assertEqual(command[command.index("--device") + 1], collector.V4L2_DEVICE)
            self.assertEqual(command[command.index("--feed") + 1], "ui")
            self.assertEqual(command[command.index("--profile") + 1], "primary")
            self.assertEqual(command[command.index("--fps") + 1], "20")
            self.assertEqual(command[command.index("--format") + 1], "rgba")
            self.assertEqual(command[command.index("--output-width") + 1], "536")
            self.assertEqual(command[command.index("--output-height") + 1], "240")
            self.assertEqual(kwargs["timeout"], 8)
            self.assertEqual(kwargs["env"], {"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
            self.assertNotIn("--lan-config", command)
            self.assertNotIn("--approval-marker", command)
            return SimpleNamespace(returncode=0, stdout=stdout)

        with patch.object(collector, "collect", return_value=self._target_report()), \
                patch.object(collector, "probe_ion_device_access", side_effect=ion_preflight), \
                patch.object(collector, "_live_activation_probes", side_effect=activation_probes), \
                patch.object(collector.platform, "system", return_value="Linux"), \
                patch.object(collector.platform, "machine", return_value="aarch64"), \
                patch.object(collector.os, "geteuid", return_value=1000), \
                patch.object(collector.os, "getegid", return_value=44), \
                patch.object(collector.time, "monotonic_ns", side_effect=captured), \
                patch.object(collector.uuid, "uuid4", return_value=SimpleNamespace(hex="0123456789abcdef")), \
                patch.object(verifier, "verify", return_value={}), \
                patch.object(stager, "validate_encoder_binary"), \
                patch.object(native_v4l2_backend, "validate_helper_runtime", return_value=Path("/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper")), \
                patch.object(collector, "_sha256_file", return_value="a" * 64), \
                patch.object(collector, "_local_probe_guard", side_effect=lambda _helper: nullcontext()), \
                patch.object(collector.subprocess, "run", side_effect=fake_run):
            observation = collector.run_single_synthetic_encoder_session(
                "b" * 64, reviewed_agnos_release="20.6", confirm_parked=True,
                confirm_no_other_encoder_session=True)

        self.assertEqual(len(calls), 1)
        self.assertEqual(probe_order, ["ion", "v4l2-and-other-probes"])
        self.assertEqual(observation["encoder"]["sps_profile"], "ConstrainedBaseline")
        self.assertEqual(observation["encoder"]["entropy"], "CAVLC")
        self.assertTrue(observation["encoder"]["one_session_output_verified"])
        self.assertFalse(observation["operator_reviewed"])
        with self.assertRaisesRegex(ValueError, "operator-reviewed"):
            collector._validate_encoder_observation(observation, observation["target"])

    def test_supervised_probe_fails_closed_without_consents_busy_or_completed_h264(self):
        from scripts import stage_webrtc_sender as stager
        from scripts import verify_webrtc_sender_bundle as verifier
        common = (patch.object(collector, "collect", return_value=self._target_report()),
                  patch.object(collector, "_live_activation_probes", return_value={
                      "v4l2": {"driver": "msm_vidc_driver", "card": "msm_vidc_venc",
                               "input_format": "NV12", "output_format": "H264"}}),
                  patch.object(collector.platform, "system", return_value="Linux"),
                  patch.object(collector.platform, "machine", return_value="aarch64"),
                  patch.object(collector.os, "geteuid", return_value=1000),
                  patch.object(collector.os, "getegid", return_value=44),
                  patch.object(verifier, "verify", return_value={}),
                  patch.object(stager, "validate_encoder_binary"),
                  patch.object(native_v4l2_backend, "validate_helper_runtime", return_value=Path("/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper")),
                  patch.object(collector, "_sha256_file", return_value="a" * 64),
                  patch.object(collector, "_local_probe_guard", side_effect=lambda _helper: nullcontext()),
                  patch.object(collector, "probe_ion_device_access"))
        with patch.object(collector.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "confirmations"):
                collector.run_single_synthetic_encoder_session(
                    "b" * 64, reviewed_agnos_release="20.6", confirm_parked=True,
                    confirm_no_other_encoder_session=False)
            run.assert_not_called()

        with patch.object(collector, "collect", return_value=self._target_report()), \
                patch.object(collector, "_live_activation_probes", return_value={
                    "v4l2": {"driver": "unexpected-driver", "card": "msm_vidc_venc",
                             "input_format": "NV12", "output_format": "H264"}}), \
                patch.object(collector.platform, "system", return_value="Linux"), \
                patch.object(collector.platform, "machine", return_value="aarch64"), \
                patch.object(collector.os, "geteuid", return_value=1000), \
                patch.object(collector.os, "getegid", return_value=44), \
                patch.object(collector, "probe_ion_device_access"), \
                patch.object(collector.subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "does not match the pinned encoder"):
                collector.run_single_synthetic_encoder_session(
                    "b" * 64, reviewed_agnos_release="20.6", confirm_parked=True,
                    confirm_no_other_encoder_session=True)
            run.assert_not_called()

        with common[0], common[1], common[2], common[3], common[4], common[5], common[6], common[7], common[8], common[9], common[10], common[11], \
                patch.object(collector.subprocess, "run", return_value=SimpleNamespace(returncode=2, stdout=b"")):
            with self.assertRaisesRegex(ValueError, "rejected"):
                collector.run_single_synthetic_encoder_session(
                    "b" * 64, reviewed_agnos_release="20.6", confirm_parked=True,
                    confirm_no_other_encoder_session=True)

        with common[0], common[1], common[2], common[3], common[4], common[5], common[6], common[7], common[8], common[9], common[10], common[11], \
                patch.object(collector.subprocess, "run", side_effect=subprocess.TimeoutExpired("helper", 8)):
            with self.assertRaisesRegex(ValueError, "eight-second deadline"):
                collector.run_single_synthetic_encoder_session(
                    "b" * 64, reviewed_agnos_release="20.6", confirm_parked=True,
                    confirm_no_other_encoder_session=True)

        # A real device may emit a valid config packet before its first IDR.
        # That is an incomplete observation, not successful activation evidence.
        config_only = self._cmro(
            0, captured=1_234_567_890_000,
            epoch="probe-0123456789abcdef",
            config=b"\x00\x00\x00\x01\x67\x42\xe0\x1f\x01\x00\x00\x00\x01\x68\xce")
        captured_values = (1_234_567_890_000, 1_234_617_890_000, 1_234_667_890_000)
        with common[0], common[1], common[2], common[3], common[4], common[5], common[6], common[7], common[8], common[9], common[10], common[11], \
                patch.object(collector.time, "monotonic_ns", side_effect=captured_values), \
                patch.object(collector.time, "sleep"), \
                patch.object(collector.uuid, "uuid4", return_value=SimpleNamespace(hex="0123456789abcdef")), \
                patch.object(collector.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout=config_only)):
            with self.assertRaisesRegex(ValueError, "complete IDR"):
                collector.run_single_synthetic_encoder_session(
                    "b" * 64, reviewed_agnos_release="20.6", confirm_parked=True,
                    confirm_no_other_encoder_session=True)

    def test_supervised_probe_stops_before_v4l2_or_session_when_ion_preflight_fails(self):
        with patch.object(collector, "collect", return_value=self._target_report()), \
                patch.object(collector.platform, "system", return_value="Linux"), \
                patch.object(collector.platform, "machine", return_value="aarch64"), \
                patch.object(collector.os, "geteuid", return_value=1000), \
                patch.object(collector.os, "getegid", return_value=44), \
                patch.object(collector, "probe_ion_device_access",
                             side_effect=ValueError("AGNOS ION preflight: missing")), \
                patch.object(collector, "_live_activation_probes") as later_probes, \
                patch.object(collector.subprocess, "run") as helper_run:
            with self.assertRaisesRegex(ValueError, "AGNOS ION preflight: missing"):
                collector.run_single_synthetic_encoder_session(
                    "b" * 64, reviewed_agnos_release="20.6", confirm_parked=True,
                    confirm_no_other_encoder_session=True)
            later_probes.assert_not_called()
            helper_run.assert_not_called()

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
        payload = json.dumps({
            "version": "3.12.3", "imports": list(collector.REQUIRED_IMPORTS),
            "origins": {name: f"{(collector.SENDER_INSTALL_ROOT if name.startswith('zoompilot.') else collector.OPENPILOT_IMPORT_ROOT)}/{name.replace('.', '/')}.py"
                        for name in collector.REQUIRED_IMPORTS},
        }).encode()
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            os.write(kwargs["pass_fds"][0], payload)
            return SimpleNamespace(returncode=0)

        with patch.object(collector.subprocess, "run", side_effect=fake_run):
            self.assertEqual(collector.probe_service_python(), {
                "version": "3.12.3", "imports": list(collector.REQUIRED_IMPORTS),
                "origins": {name: f"{(collector.SENDER_INSTALL_ROOT if name.startswith('zoompilot.') else collector.OPENPILOT_IMPORT_ROOT)}/{name.replace('.', '/')}.py"
                            for name in collector.REQUIRED_IMPORTS}})
        argv, kwargs = calls[0]
        self.assertEqual(argv[:4], [collector.SERVICE_PYTHON, "-E", "-s", "-B"])
        self.assertEqual(kwargs["cwd"], collector.SENDER_INSTALL_ROOT)
        self.assertEqual(kwargs["timeout"], 15)
        self.assertIn("importlib.import_module", argv[-1])
        self.assertNotIn("selfdrive.ui", argv[-1])
        self.assertIn("sys.path.insert(0,", argv[-1])

    def test_service_python_probe_uses_fixed_checkout_path_with_isolation_and_hostile_shell_env(self):
        with tempfile.TemporaryDirectory(prefix="sender-pythonpath-") as temp:
            checkout = Path(temp) / "checkout"
            hostile = Path(temp) / "hostile"
            checkout.mkdir()
            hostile.mkdir()
            for package, module in (("openpilot", "cereal.messaging"),
                                    ("openpilot", "cereal.visionipc"),
                                    ("msgq", "visionipc")):
                current = checkout / package
                for part in module.split(".")[:-1]:
                    current /= part
                current.mkdir(parents=True, exist_ok=True)
                (current / "__init__.py").touch()
                (current / (module.split(".")[-1] + ".py")).write_text("ORIGIN = 'fixed-checkout'\n")
            stage = Path(temp) / "stage"
            (stage / "zoompilot").mkdir(parents=True)
            (stage / "zoompilot/__init__.py").touch()
            (stage / "zoompilot/feed_dispatcher.py").write_text("ORIGIN = 'staged-sender'\n")
            (checkout / "zoompilot").mkdir()
            (checkout / "zoompilot/__init__.py").touch()
            (checkout / "zoompilot/feed_dispatcher.py").write_text(
                "raise RuntimeError('target checkout shadowed staged sender')\n")
            (hostile / "openpilot").mkdir()
            (hostile / "openpilot/__init__.py").write_text("raise RuntimeError('hostile PYTHONPATH used')\n")
            with patch.object(collector, "OPENPILOT_IMPORT_ROOT", str(checkout)), \
                    patch.object(collector, "SENDER_INSTALL_ROOT", str(stage)), \
                    patch.object(collector, "SERVICE_PYTHON", sys.executable), \
                    patch.dict(os.environ, {"PYTHONPATH": str(hostile)}):
                result = collector.probe_service_python()
            self.assertEqual(result["imports"], list(collector.REQUIRED_IMPORTS))
            self.assertEqual(result["origins"]["zoompilot.feed_dispatcher"],
                             str(stage / "zoompilot/feed_dispatcher.py"))
            for name in ("openpilot.cereal.messaging", "openpilot.cereal.visionipc", "msgq.visionipc"):
                self.assertEqual(result["origins"][name], str(checkout / Path(*name.split(".")).with_suffix(".py")))

        from scripts import stage_webrtc_sender as stager
        self.assertEqual(stager.OPENPILOT_IMPORT_ROOT, collector.OPENPILOT_IMPORT_ROOT)
        self.assertEqual(collector.OPENPILOT_IMPORT_ROOT, collector.PINNED_ZOOMPILOT_ROOT)
        self.assertIn(f"Environment=PYTHONPATH={collector.OPENPILOT_IMPORT_ROOT}", stager.UNIT)
        self.assertIn(f"ExecStart={collector.SERVICE_PYTHON} -s -m zoompilot.feed_dispatcher ", stager.UNIT)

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
