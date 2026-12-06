import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

from scripts import install_webrtc_sender as install
from scripts import stage_webrtc_sender as stager


def _canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _synthetic_device_registry():
    # Canonical schema accepted by the Go registry; no real viewer credential.
    return (b'{"schema":1,"devices":[{"id":"AAAAAAAAAAAAAAAAAAAAAA",'
            b'"sha256":"' + b"0" * 64 +
            b'","created_at":1,"label":"Test Viewer","scope":"ui"}]}\n')


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _fake_aarch64_elf(payload=b"test-helper"):
    """Minimal test-only ELF header accepted by the offline ABI preflight."""
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    header[7] = 0  # ELFOSABI_NONE; Linux toolchains commonly use SYSV.
    header[16:18] = (3).to_bytes(2, "little")  # ET_DYN
    header[18:20] = (183).to_bytes(2, "little")  # EM_AARCH64
    header[20:24] = (1).to_bytes(4, "little")
    return bytes(header) + payload


def _snapshot_tree(root):
    """Capture names, ownership, mode, symlink target and regular-file bytes."""
    snapshot = {}
    for current, directories, files in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in sorted(directories + files):
            path = current_path / name
            info = path.lstat()
            rel = path.relative_to(root).as_posix()
            if stat.S_ISLNK(info.st_mode):
                payload = ("symlink", os.readlink(path))
            elif stat.S_ISREG(info.st_mode):
                payload = ("file", path.read_bytes())
            elif stat.S_ISDIR(info.st_mode):
                payload = ("directory", None)
            else:
                payload = ("special", None)
            snapshot[rel] = (payload, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)
    return snapshot


def _evidence():
    # Test-only facts. Production CLI rejects synthetic evidence unconditionally.
    return {
        "schema_version": 1, "synthetic": True, "agnos_release": "20.6",
        "architecture": "aarch64", "init_system": "systemd",
        "openpilot_root": "/data/openpilot",
        "zoompilot_commit": "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0",
        "service_account": "comma", "service_uid": os.geteuid(),
        "service_gid": os.getegid(), "primary_group": "comma", "service_groups": ["comma"],
        "python_executable": "/usr/local/venv/bin/python", "python_version": "3.11.8",
        "python_imports": ["openpilot.cereal.messaging", "openpilot.cereal.visionipc", "msgq.visionipc"],
        "data_mount": {"path": "/data", "filesystem": "synthetic-fs",
                       "writable": True, "atomic_rename": True},
        "unit_directory": "/run/systemd/system",
        "systemctl_path": "/usr/bin/systemctl", "systemctl_sha256": "0" * 64,
        "h264_encoder": {
            "name": "msm-v4l2-helper",
            "device_path": "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1",
            "driver": "msm_vidc_driver", "card": "msm_vidc_venc",
            "input_format": "NV12", "output_format": "H264",
            "requested_profile": "ConstrainedBaseline", "requested_entropy": "CAVLC",
            "available": True, "service_access": True, "max_sessions": 1,
        },
    }


class WebRTCSenderInstallTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sender-install-test-")
        self.base = Path(self.temporary.name)
        self.data = self.base / "data"
        self.data.mkdir(mode=0o700)
        self.stage = self.base / "stage"
        self.binary = self.base / "sender-fixture"
        self.encoder_binary = self.base / "encoder-fixture"
        self.binary.write_bytes(b"synthetic sender executable fixture")
        self.encoder_binary.write_bytes(_fake_aarch64_elf())
        with patch.object(stager, "validate_binary", return_value=None):
            stager.stage(self.stage, self.binary, self.encoder_binary)
        self.manifest_sha = stager.status(self.stage)["manifest_sha256"]
        self.evidence = _evidence()
        self.evidence_sha = _sha(_canonical(self.evidence))
        self.boundary = install.FakeServiceBoundary()

    def tearDown(self):
        self.temporary.cleanup()

    def _app(self, *, capture_hook_check=lambda _root: True):
        fs = install.SafeRoot(self.data)
        self.addCleanup(fs.close)
        return install.SenderInstaller(fs, self.boundary, allow_synthetic=True,
                                       capture_hook_check=capture_hook_check)

    def _install(self, app, version):
        plan, approved, _ = app.plan_install(
            self.stage, self.manifest_sha, self.evidence, self.evidence_sha, version)
        self.assertIn(plan["operation"], {"install", "update"})
        return app.apply_install(self.stage, self.manifest_sha, self.evidence,
                                 self.evidence_sha, version, approved)

    def test_inactive_placement_install_can_later_use_full_evidence_without_encoder_claim(self):
        placement = {
            "schema_version": 2, "evidence_scope": "inactive-placement-only", "synthetic": True,
            "agnos_release": "20.6", "agnos_release_source": "operator-reviewed target identification",
            "architecture": "aarch64", "init_system": "systemd", "openpilot_root": "/data/openpilot",
            "zoompilot_commit": "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0",
            "service_account": "comma", "service_uid": self.evidence["service_uid"],
            "service_gid": self.evidence["service_gid"], "primary_group": "comma",
            "unit_directory": "/run/systemd/system", "systemctl_path": "/usr/bin/systemctl",
            "systemctl_sha256": "0" * 64, "video_capability": "unknown",
        }
        placement_sha = _sha(_canonical(placement))
        app = self._app()
        plan, plan_sha, _ = app.plan_install(
            self.stage, self.manifest_sha, placement, placement_sha, 1)
        self.assertEqual(plan["activation"], "inactive")
        self.assertEqual(plan["unit_registration"], "none")
        self.assertEqual(app.apply_install(self.stage, self.manifest_sha, placement,
                                           placement_sha, 1, plan_sha), "installed-inactive")
        state, _ = app._current(self.evidence)
        self.assertEqual(state["status"], "installed")
        self.assertEqual(state["schema"], 2)
        status = app.service_status(placement, placement_sha)
        self.assertTrue(status["installed"])
        self.assertFalse(status["registered"])
        self.assertFalse(status["active"])
        with self.assertRaises(install.InstallError):
            install.validate_target_evidence(placement, allow_synthetic=True)
        # A later full evidence object must match the stable target identity;
        # the strict activation validator still checks its complete encoder data.
        full, full_sha = self.evidence, self.evidence_sha
        install.validate_target_evidence(full, allow_synthetic=True)
        remove_plan, _remove_sha = app.plan_remove(full, full_sha)
        self.assertEqual(remove_plan["operation"], "remove-preserving-private")

    def _installed_with_private_lan(self):
        app = self._app()
        self._install(app, 1)
        private = self.data / stager.NAME / "private"
        (private / "cert.pem").write_bytes(b"synthetic certificate bytes")
        (private / "key.pem").write_bytes(b"synthetic private key bytes")
        (private / "cert.pem").chmod(0o600)
        (private / "key.pem").chmod(0o600)
        config = {
            "bind": "192.168.25.43:8769", "scope": "192.168.25.0/24",
            "interface": "wlan0", "certificate": "private/cert.pem",
            "private_key": "private/key.pem",
        }
        (private / "lan.json").write_bytes(_canonical(config))
        (private / "lan.json").chmod(0o600)
        return app

    def _stage_version(self, name, payload):
        binary = self.base / f"{name}-binary"
        binary.write_bytes(payload)
        encoder_binary = self.base / f"{name}-encoder"
        encoder_binary.write_bytes(_fake_aarch64_elf(payload))
        stage = self.base / name
        with patch.object(stager, "validate_binary", return_value=None):
            stager.stage(stage, binary, encoder_binary)
        return stage, stager.status(stage)["manifest_sha256"]

    def test_pinned_capture_preflight_accepts_exact_reversible_install_and_rejects_edit(self):
        from zoompilot import install_capture
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            renderer = root / install_capture.RENDERER_RELATIVE
            renderer.parent.mkdir(parents=True)
            pristine = ("import raylib_nb as rl\n"
                        "class Gui:\n  def draw(self):\n"
                        "        rl.end_drawing()\n").encode()
            settings = root / install_capture.SETTINGS_RELATIVE
            settings.parent.mkdir(parents=True)
            settings_pristine = ("from openpilot.common.params import Params\n"
                                 "from openpilot.system.ui.lib.application import gui_app, FontWeight\n"
                                 "class SettingsLayout:\n"
                                 "    self._scroller.add_widgets([\n"
                                 "      developer_btn,\n    ])\n").encode()
            with patch.object(install_capture, "UPSTREAM_BLOB", install_capture.blob_sha(pristine)), \
                    patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB",
                                 install_capture.blob_sha(settings_pristine)):
                renderer.write_bytes(pristine)
                settings.write_bytes(settings_pristine)
                self.assertFalse(install._installed_capture_hook_matches(root))
                install_capture.install(root)
                self.assertTrue(install._installed_capture_hook_matches(root))
                helper = root / install_capture.HOOK_RELATIVE
                helper.write_bytes(helper.read_bytes() + b"# changed\n")
                self.assertFalse(install._installed_capture_hook_matches(root))

    def _no_real_service_manager(self):
        return patch.object(install.subprocess, "run",
                            side_effect=AssertionError("test must not call systemctl or a subprocess"))

    def _interrupted_update(self, phase="published"):
        app = self._app()
        self._install(app, 1)
        stage_v2, manifest_v2 = self._stage_version(f"interrupted-{phase}", b"new payload")
        _, approval, _ = app.plan_install(stage_v2, manifest_v2, self.evidence,
                                           self.evidence_sha, 2)

        def crash(observed):
            if observed == phase:
                raise install.SimulatedCrash(observed)

        with self.assertRaises(install.SimulatedCrash):
            app.apply_install(stage_v2, manifest_v2, self.evidence, self.evidence_sha,
                              2, approval, fault_hook=crash)
        return app

    def test_install_update_and_remove_preserve_unowned_data_and_exact_unit(self):
        unowned = self.data / "unowned-existing-state"
        unowned.mkdir()
        (unowned / "sentinel").write_bytes(b"keep unrelated state")
        with self._no_real_service_manager():
            app = self._app()
            self.assertEqual(self._install(app, 1), "installed-inactive")
            destination = self.data / stager.NAME
            self.assertEqual((destination / f"{stager.NAME}.service").read_bytes(), stager.UNIT.encode())
            state = app.status(self.evidence)
            self.assertTrue(state["installed"])
            self.assertEqual(state["activation"], "inactive")
            self.assertFalse((self.data / "etc/systemd/system" / f"{stager.NAME}.service").exists())

            private = destination / "private" / "lan.json"
            private.write_bytes(b"synthetic-private-configuration")
            private.chmod(0o600)
            before = private.stat()
            stage_v2, manifest_v2 = self._stage_version("stage-v2", b"synthetic sender v2")
            plan, approval, _ = app.plan_install(
                stage_v2, manifest_v2, self.evidence, self.evidence_sha, 2)
            self.assertEqual(plan["operation"], "update")
            self.assertEqual(app.apply_install(stage_v2, manifest_v2, self.evidence,
                                               self.evidence_sha, 2, approval), "installed-inactive")
            after = (destination / "private" / "lan.json").stat()
            self.assertEqual((destination / "private" / "lan.json").read_bytes(),
                             b"synthetic-private-configuration")
            self.assertEqual(stat.S_IMODE(after.st_mode), 0o600)
            self.assertEqual((before.st_uid, before.st_gid), (after.st_uid, after.st_gid))
            self.assertEqual(app.status(self.evidence)["version_code"], 2)
            self.assertEqual((destination / "bin/mirror-integration").read_bytes(), b"synthetic sender v2")

            plan, approval = app.plan_remove(self.evidence, self.evidence_sha)
            self.assertEqual(plan["operation"], "remove-preserving-private")
            self.assertEqual(app.apply_remove(self.evidence, self.evidence_sha, approval),
                             "removed-private-retained")
            self.assertEqual((destination / "private" / "lan.json").read_bytes(),
                             b"synthetic-private-configuration")
            self.assertFalse(app.status(self.evidence)["installed"])
            self.assertEqual((unowned / "sentinel").read_bytes(), b"keep unrelated state")
            self.assertEqual(self.boundary.mutations, 0)

    def test_manual_service_activation_status_deactivation_and_recovery(self):
        app = self._installed_with_private_lan()
        plan, digest = app.plan_activate(self.evidence, self.evidence_sha)
        self.assertEqual(plan["operation"], "activate")
        self.assertFalse(plan["boot_enable"])
        self.assertFalse(self.boundary.registered)
        self.assertFalse((self.data / stager.NAME / "private/approved").exists())
        with self.assertRaisesRegex(install.InstallError, "activation plan"):
            app.activate_service(self.evidence, self.evidence_sha, "0" * 64)
        self.assertFalse(self.boundary.registered)
        self.assertEqual(app.activate_service(self.evidence, self.evidence_sha, digest),
                         "active-manual-only")
        self.assertTrue(self.boundary.active)
        self.assertTrue(self.boundary.registered)
        self.assertFalse(self.boundary.boot_enabled)
        self.assertNotIn("enable", self.boundary.events)
        marker = self.data / stager.NAME / "private/approved"
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)
        marker_data = json.loads(marker.read_text())
        self.assertEqual(set(marker_data), {"schema", "product", "activation_plan_sha256",
                                            "target_evidence_sha256", "unit_sha256", "boot_enable"})
        self.assertFalse(marker_data["boot_enable"])
        self.assertEqual(marker.read_bytes(), _canonical(marker_data))
        self.assertEqual((marker.stat().st_uid, marker.stat().st_gid),
                         (self.evidence["service_uid"], self.evidence["service_gid"]))
        self.assertEqual((stat.S_IMODE(marker.parent.stat().st_mode),
                          marker.parent.stat().st_uid, marker.parent.stat().st_gid),
                         (0o700, self.evidence["service_uid"], self.evidence["service_gid"]))
        from zoompilot import lan_supervisor
        with patch.object(lan_supervisor, "APPROVAL_MARKER_PATH", marker):
            self.assertEqual(
                lan_supervisor.validate_approval_marker(
                    marker, expected_uid=self.evidence["service_uid"],
                    expected_gid=self.evidence["service_gid"]),
                hashlib.sha256(marker.read_bytes()).digest(),
            )
        self.assertEqual(app.service_status(self.evidence, self.evidence_sha)["service"], "active")

        deactivate_plan, deactivate_sha = app.plan_deactivate(self.evidence, self.evidence_sha)
        self.assertEqual(deactivate_plan["operation"], "deactivate")
        with self.assertRaisesRegex(install.InstallError, "removal plan"):
            app.deactivate_service(self.evidence, self.evidence_sha, "0" * 64)
        self.assertTrue(self.boundary.active)
        self.assertEqual(app.deactivate_service(self.evidence, self.evidence_sha, deactivate_sha),
                         "service-inactive-unregistered")
        self.assertFalse(self.boundary.registered)
        self.assertFalse(self.boundary.active)
        self.assertFalse(marker.exists())
        status = app.service_status(self.evidence, self.evidence_sha)
        self.assertEqual(status["service"], "inactive")
        self.assertFalse(status["boot_enabled"])

    def test_service_interruption_requires_recover_action_and_recovers_only_owned_unit(self):
        app = self._installed_with_private_lan()
        _, approval = app.plan_activate(self.evidence, self.evidence_sha)
        self.boundary.fail_at = "after-start"
        with self.assertRaises(install.SimulatedServiceCrash):
            app.activate_service(self.evidence, self.evidence_sha, approval)
        self.assertTrue(self.boundary.active)
        self.assertTrue(self.boundary.registered)
        self.assertEqual(app.service_status(self.evidence, self.evidence_sha)["service"], "active")
        plan, recover_sha = app.plan_deactivate(self.evidence, self.evidence_sha, recovery=True)
        self.assertEqual(plan["operation"], "recover")
        self.assertEqual(app.deactivate_service(self.evidence, self.evidence_sha, recover_sha,
                                                recovery=True), "service-inactive-unregistered")
        self.assertFalse(self.boundary.active)
        self.assertFalse(self.boundary.registered)
        self.assertFalse((self.data / stager.NAME / "private/approved").exists())

        # A power loss after stop leaves only this exact unit registered; retry
        # must unregister it without touching files outside this package.
        _, approval = app.plan_activate(self.evidence, self.evidence_sha)
        app.activate_service(self.evidence, self.evidence_sha, approval)
        _, deactivate_sha = app.plan_deactivate(self.evidence, self.evidence_sha)
        self.boundary.fail_at = "after-stop"
        with self.assertRaises(install.SimulatedServiceCrash):
            app.deactivate_service(self.evidence, self.evidence_sha, deactivate_sha)
        self.assertFalse(self.boundary.active)
        self.assertTrue(self.boundary.registered)
        _, recover_sha = app.plan_deactivate(self.evidence, self.evidence_sha, recovery=True)
        app.deactivate_service(self.evidence, self.evidence_sha, recover_sha, recovery=True)
        self.assertFalse(self.boundary.registered)
        self.assertEqual(self.boundary.mutations, 4)

    def test_approved_service_restores_after_reboot_without_replacing_private_state(self):
        app = self._installed_with_private_lan()
        private = self.data / stager.NAME / "private"
        registry = private / "mici.devices"
        registry.write_bytes(_synthetic_device_registry())
        registry.chmod(0o600)
        _, activation_sha = app.plan_activate(self.evidence, self.evidence_sha)
        self.assertEqual(app.activate_service(self.evidence, self.evidence_sha, activation_sha),
                         "active-manual-only")
        root = self.data / stager.NAME
        retained = {name: (private / name).read_bytes() for name in
                    ("approved", "lan.json", "cert.pem", "key.pem", "mici.devices")}
        retained_meta = {name: ((private / name).stat().st_mode & 0o777,
                                (private / name).stat().st_uid,
                                (private / name).stat().st_gid) for name in retained}

        # systemd units are registered in volatile /run; a reboot drops the
        # registration while the approved marker and enrollment under /data
        # remain. Model only that boundary, without invoking a service manager.
        self.boundary.active = False
        self.boundary.registered = False
        self.boundary.unit_bytes = None
        status = app.service_status(self.evidence, self.evidence_sha)
        self.assertEqual(status["service"], "recovery-required")
        self.assertEqual(status["recovery_action"], "plan-restore-service")
        self.assertFalse(status["boot_enabled"])

        plan, restore_sha = app.plan_restore_service(self.evidence, self.evidence_sha)
        self.assertEqual(plan["operation"], "restore")
        self.assertFalse(plan["boot_enable"])
        before_mutations = self.boundary.mutations
        with self.assertRaisesRegex(install.InstallError, "restore plan"):
            app.restore_service(self.evidence, self.evidence_sha, "0" * 64)
        self.assertEqual(self.boundary.mutations, before_mutations)
        self.assertFalse(self.boundary.registered)

        self.assertEqual(app.restore_service(self.evidence, self.evidence_sha, restore_sha),
                         "restored-current-boot-only")
        self.assertTrue(self.boundary.registered)
        self.assertTrue(self.boundary.active)
        self.assertFalse(self.boundary.boot_enabled)
        self.assertEqual(app.service_status(self.evidence, self.evidence_sha)["service"], "active")
        for name, data in retained.items():
            path = private / name
            self.assertEqual(path.read_bytes(), data)
            info = path.stat()
            self.assertEqual((info.st_mode & 0o777, info.st_uid, info.st_gid), retained_meta[name])

    def test_restore_repairs_exact_partial_unit_and_preserves_approval_for_retry(self):
        app = self._installed_with_private_lan()
        _, activation_sha = app.plan_activate(self.evidence, self.evidence_sha)
        app.activate_service(self.evidence, self.evidence_sha, activation_sha)
        root = self.data / stager.NAME
        private = root / "private"
        marker_before = (private / "approved").read_bytes()
        config_before = (private / "lan.json").read_bytes()

        # Simulate power loss after unit registration but before it remains
        # active. Exact bytes are inspected before the recovery removes it.
        self.boundary.active = False
        plan, restore_sha = app.plan_restore_service(self.evidence, self.evidence_sha)
        self.assertEqual(plan["operation"], "restore")
        self.assertEqual(app.service_status(self.evidence, self.evidence_sha)["recovery_action"],
                         "plan-restore-service")
        self.assertEqual(app.restore_service(self.evidence, self.evidence_sha, restore_sha),
                         "restored-current-boot-only")
        self.assertTrue(self.boundary.active)
        self.assertEqual((private / "approved").read_bytes(), marker_before)
        self.assertEqual((private / "lan.json").read_bytes(), config_before)

    def test_restore_readiness_failure_keeps_approval_and_credentials_retryable(self):
        app = self._installed_with_private_lan()
        _, activation_sha = app.plan_activate(self.evidence, self.evidence_sha)
        app.activate_service(self.evidence, self.evidence_sha, activation_sha)
        root = self.data / stager.NAME
        private = root / "private"
        marker_before = (private / "approved").read_bytes()
        registry = private / "mici.devices"
        registry.write_bytes(_synthetic_device_registry())
        registry.chmod(0o600)
        private_before = {name: (private / name).read_bytes() for name in
                          ("lan.json", "cert.pem", "key.pem", "mici.devices")}
        self.boundary.active = False
        self.boundary.registered = False
        self.boundary.unit_bytes = None

        self.boundary.fail_at = "readiness"
        plan, restore_sha = app.plan_restore_service(self.evidence, self.evidence_sha)
        with self.assertRaisesRegex(install.InstallError, "readiness timeout"):
            app.restore_service(self.evidence, self.evidence_sha, restore_sha)
        self.assertFalse(self.boundary.registered)
        self.assertFalse(self.boundary.active)
        self.assertEqual((private / "approved").read_bytes(), marker_before)
        self.assertEqual({name: (private / name).read_bytes() for name in private_before}, private_before)
        self.assertEqual(app.service_status(self.evidence, self.evidence_sha)["service"],
                         "recovery-required")

        self.boundary.fail_at = None
        # A second exact reviewed attempt can use the same enrollment and marker.
        plan, restore_sha = app.plan_restore_service(self.evidence, self.evidence_sha)
        self.assertEqual(app.restore_service(self.evidence, self.evidence_sha, restore_sha),
                         "restored-current-boot-only")
        self.assertTrue(self.boundary.active)
        self.assertEqual((private / "approved").read_bytes(), marker_before)

    def test_restore_fails_closed_on_corrupt_marker_or_foreign_unit(self):
        app = self._installed_with_private_lan()
        _, activation_sha = app.plan_activate(self.evidence, self.evidence_sha)
        app.activate_service(self.evidence, self.evidence_sha, activation_sha)
        private = self.data / stager.NAME / "private"
        marker = private / "approved"
        marker_before = marker.read_bytes()
        marker.write_bytes(marker_before.replace(b'"boot_enable":false', b'"boot_enable":true'))
        self.boundary.active = False
        self.boundary.registered = False
        self.boundary.unit_bytes = None
        with self.assertRaisesRegex(install.InstallError, "does not match"):
            app.plan_restore_service(self.evidence, self.evidence_sha)
        self.assertFalse(self.boundary.registered)

        # Re-establish valid state and prove an unrecognized registered unit
        # cannot be stopped/replaced by the restore operation.
        marker.write_bytes(marker_before)
        self.boundary.active = False
        self.boundary.registered = True
        self.boundary.unit_bytes = b"foreign unit"
        events = list(self.boundary.events)
        with self.assertRaisesRegex(install.InstallError, "differs from the exact"):
            app.plan_restore_service(self.evidence, self.evidence_sha)
        self.assertEqual(self.boundary.events, events)
        self.assertTrue(self.boundary.registered)
        self.assertEqual(self.boundary.unit_bytes, b"foreign unit")

    def test_unit_uses_bounded_runtime_restart_without_boot_enablement(self):
        unit = stager.UNIT
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("RestartSec=3s", unit)
        self.assertIn("StartLimitIntervalSec=300s", unit)
        self.assertIn("StartLimitBurst=5", unit)
        self.assertIn("RequiresMountsFor=/data", unit)
        self.assertNotIn("WantedBy=", unit)
        self.assertNotIn("systemctl enable", unit)

    def test_activation_rejects_missing_config_marker_conflict_and_target_encoder_capacity(self):
        app = self._app()
        self._install(app, 1)
        with self.assertRaisesRegex(install.InstallError, "lan.json"):
            app.plan_activate(self.evidence, self.evidence_sha)
        private = self.data / stager.NAME / "private"
        (private / "lan.json").write_bytes(b"{}")
        (private / "lan.json").chmod(0o600)
        with self.assertRaisesRegex(install.InstallError, "certificate and key"):
            app.plan_activate(self.evidence, self.evidence_sha)

        missing_capacity = dict(self.evidence, h264_encoder={
            key: value for key, value in self.evidence["h264_encoder"].items()
            if key != "max_sessions"})
        with self.assertRaisesRegex(install.InstallError, "schema|MSM VIDC"):
            validate = install.validate_target_evidence
            validate(missing_capacity, allow_synthetic=True)

        bad = dict(self.evidence, h264_encoder={**self.evidence["h264_encoder"], "max_sessions": 0})
        with self.assertRaisesRegex(install.InstallError, "MSM VIDC"):
            install.validate_target_evidence(bad, allow_synthetic=True)

        # A foreign registration is not adopted, stopped, or removed.
        (private / "cert.pem").write_bytes(b"synthetic cert")
        (private / "key.pem").write_bytes(b"synthetic key")
        (private / "cert.pem").chmod(0o600)
        (private / "key.pem").chmod(0o600)
        valid_config = {
            "bind": "192.168.25.43:8769", "scope": "192.168.25.0/24",
            "interface": "wlan0", "certificate": "private/cert.pem",
            "private_key": "private/key.pem",
        }
        (private / "lan.json").write_bytes(_canonical(valid_config))
        (private / "lan.json").chmod(0o600)
        self.boundary.registered = True
        self.boundary.unit_bytes = b"foreign unit"
        with self.assertRaisesRegex(install.InstallError, "differs from the exact"):
            app.plan_activate(self.evidence, self.evidence_sha)
        self.assertEqual(self.boundary.unit_bytes, b"foreign unit")
        self.assertEqual(self.boundary.events, [])

    def test_activation_refuses_when_pinned_capture_hook_is_not_installed(self):
        app = self._app(capture_hook_check=lambda _root: False)
        self._install(app, 1)
        private = self.data / stager.NAME / "private"
        (private / "cert.pem").write_bytes(b"synthetic cert")
        (private / "key.pem").write_bytes(b"synthetic key")
        (private / "cert.pem").chmod(0o600)
        (private / "key.pem").chmod(0o600)
        (private / "lan.json").write_bytes(_canonical({
            "bind": "192.168.25.43:8769", "scope": "192.168.25.0/24",
            "interface": "wlan0", "certificate": "private/cert.pem",
            "private_key": "private/key.pem",
        }))
        (private / "lan.json").chmod(0o600)
        with self.assertRaisesRegex(install.InstallError, "capture hook is missing"):
            app.plan_activate(self.evidence, self.evidence_sha)
        self.assertFalse((private / "approved").exists())
        self.assertFalse(self.boundary.registered)
        self.assertEqual(self.boundary.events, [])

    def test_deactivation_requires_matching_approval_marker_or_explicit_recovery(self):
        from zoompilot import capture_hook
        app = self._installed_with_private_lan()
        unowned = self.data / "unowned-existing-state"
        unowned.mkdir()
        sentinel = unowned / "capture-config"
        sentinel.write_bytes(b"preserve unrelated configuration")
        _, activation_sha = app.plan_activate(self.evidence, self.evidence_sha)
        app.activate_service(self.evidence, self.evidence_sha, activation_sha)
        marker = self.data / stager.NAME / "private/approved"
        self.assertEqual(capture_hook._load_managed_raw_ui_socket(marker),
                         "/data/5w-comma-mirror-webrtc/private/ui.sock")
        marker.unlink()
        before_events = list(self.boundary.events)
        with self.assertRaisesRegex(install.InstallError, "explicit recovery"):
            app.plan_deactivate(self.evidence, self.evidence_sha)
        self.assertEqual(self.boundary.events, before_events)
        recovery_plan, recovery_sha = app.plan_deactivate(
            self.evidence, self.evidence_sha, recovery=True)
        self.assertEqual(recovery_plan["operation"], "recover")
        self.assertEqual(app.deactivate_service(self.evidence, self.evidence_sha,
                                                recovery_sha, recovery=True),
                         "service-inactive-unregistered")
        self.assertFalse(self.boundary.active)
        self.assertFalse(self.boundary.registered)
        self.assertIsNone(capture_hook._load_managed_raw_ui_socket(marker))
        self.assertEqual(sentinel.read_bytes(), b"preserve unrelated configuration")

    def test_tampered_approval_marker_refuses_status_and_deactivation_without_mutation(self):
        app = self._installed_with_private_lan()
        _, activation_sha = app.plan_activate(self.evidence, self.evidence_sha)
        app.activate_service(self.evidence, self.evidence_sha, activation_sha)
        marker = self.data / stager.NAME / "private/approved"
        value = json.loads(marker.read_text())
        value["target_evidence_sha256"] = "f" * 64
        marker.write_bytes(_canonical(value))
        before_events = list(self.boundary.events)
        with self.assertRaisesRegex(install.InstallError, "does not match"):
            app.service_status(self.evidence, self.evidence_sha)
        with self.assertRaisesRegex(install.InstallError, "does not match"):
            app.plan_deactivate(self.evidence, self.evidence_sha, recovery=True)
        self.assertEqual(self.boundary.events, before_events)
        self.assertTrue(self.boundary.active)
        self.assertTrue(self.boundary.registered)

    def test_activation_runtime_failure_rolls_back_only_sender_registration(self):
        app = self._installed_with_private_lan()
        unowned = self.data / "unowned-existing-state"
        unowned.mkdir()
        sentinel = unowned / "sentinel"
        sentinel.write_bytes(b"preserve")
        _, activation_sha = app.plan_activate(self.evidence, self.evidence_sha)
        self.boundary.fail_at = "after-reload"
        with self.assertRaisesRegex(install.InstallError, "rollback completed"):
            app.activate_service(self.evidence, self.evidence_sha, activation_sha)
        self.assertFalse(self.boundary.active)
        self.assertFalse(self.boundary.registered)
        self.assertFalse((self.data / stager.NAME / "private/approved").exists())
        self.assertEqual(sentinel.read_bytes(), b"preserve")

    def test_update_crash_at_each_precommit_checkpoint_recovers_exact_old_tree(self):
        with self._no_real_service_manager():
            app = self._app()
            self._install(app, 1)
            stage_v2, manifest_v2 = self._stage_version("stage-crash-v2", b"different sender payload")
            private = self.data / stager.NAME / "private" / "lan.json"
            private.write_bytes(b"keep across interruption")
            private.chmod(0o600)
            for crash_phase in ("prepared", "backup_moved", "private_moved", "published"):
                with self.subTest(phase=crash_phase):
                    self.assertEqual(app.status(self.evidence)["version_code"], 1)

                    def crash(phase):
                        if phase == crash_phase:
                            raise install.SimulatedCrash(phase)

                    _, approval, _ = app.plan_install(
                        stage_v2, manifest_v2, self.evidence, self.evidence_sha, 2)
                    with self.assertRaises(install.SimulatedCrash):
                        app.apply_install(stage_v2, manifest_v2, self.evidence,
                                          self.evidence_sha, 2, approval, fault_hook=crash)
                    self.assertIsNotNone(app.fs.stat(install.TXN))
                    expected = "discarded-unpublished-update" if crash_phase == "prepared" else "restored-prior-install"
                    self.assertEqual(app.recover(self.evidence), expected)
                    self.assertEqual(app.status(self.evidence)["version_code"], 1)
                    restored = self.data / stager.NAME / "private" / "lan.json"
                    self.assertEqual(restored.read_bytes(), b"keep across interruption")
                    self.assertEqual((self.data / stager.NAME / "bin/mirror-integration").read_bytes(),
                                     b"synthetic sender executable fixture")
                    self.assertFalse(app.fs.stat(install.TXN))
            app.fs.close()

    def test_recovery_refuses_unknown_active_backup_or_candidate_without_mutation(self):
        cases = (
            ("published", f"{stager.NAME}/unowned-active", b"active"),
            ("backup_moved", f"{install.TXN}/backup/unowned-backup", b"backup"),
            ("private_moved", f"{install.TXN}/candidate/unowned-candidate", b"candidate"),
        )
        for phase, relative, payload in cases:
            with self.subTest(path=relative), self._no_real_service_manager():
                app = self._interrupted_update(phase)
                unexpected = self.data / relative
                unexpected.write_bytes(payload)
                before = _snapshot_tree(self.data)
                with self.assertRaises(install.InstallError):
                    app.recover(self.evidence)
                self.assertEqual(_snapshot_tree(self.data), before)
                # Keep each corruption case isolated so the next case starts
                # from a separately valid interrupted transaction.
                unexpected.unlink()
                app.fs.close()
                shutil.rmtree(self.data)
                self.data.mkdir(mode=0o700)

    def test_recovery_refuses_wrong_private_mode_or_owner_without_mutation(self):
        with self._no_real_service_manager():
            app = self._interrupted_update("published")
            private = self.data / stager.NAME / "private"
            private.chmod(0o755)
            before = _snapshot_tree(self.data)
            with self.assertRaises(install.InstallError):
                app.recover(self.evidence)
            self.assertEqual(_snapshot_tree(self.data), before)

            private.chmod(0o700)
            before = _snapshot_tree(self.data)
            real_stat = app.fs.stat

            def wrong_owner(relative):
                info = real_stat(relative)
                if relative == f"{stager.NAME}/private" and info is not None:
                    return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid + 1,
                                           st_gid=info.st_gid)
                return info

            with patch.object(app.fs, "stat", side_effect=wrong_owner):
                with self.assertRaises(install.InstallError):
                    app.recover(self.evidence)
            self.assertEqual(_snapshot_tree(self.data), before)

    def test_recovery_validates_all_journaled_payloads_before_mutating_any_root(self):
        cases = (
            ("published", f"{stager.NAME}/bin/mirror-integration"),
            ("published", f"{install.TXN}/backup/bin/mirror-integration"),
            ("private_moved", f"{install.TXN}/candidate/bin/mirror-integration"),
        )
        for phase, relative in cases:
            with self.subTest(path=relative), self._no_real_service_manager():
                app = self._interrupted_update(phase)
                path = self.data / relative
                path.write_bytes(b"tampered payload")
                before = _snapshot_tree(self.data)
                with self.assertRaises(install.InstallError):
                    app.recover(self.evidence)
                self.assertEqual(_snapshot_tree(self.data), before)
                app.fs.close()
                shutil.rmtree(self.data)
                self.data.mkdir(mode=0o700)

    def test_committed_cleanup_refuses_unknown_backup_or_candidate_without_mutation(self):
        with self._no_real_service_manager():
            app = self._app()
            self._install(app, 1)
            stage_v2, manifest_v2 = self._stage_version("committed-cleanup-v2", b"new v2")
            _, approval, _ = app.plan_install(stage_v2, manifest_v2, self.evidence,
                                               self.evidence_sha, 2)

            def crash_after_commit(phase):
                if phase == "committed":
                    raise install.SimulatedCrash(phase)

            with self.assertRaises(install.SimulatedCrash):
                app.apply_install(stage_v2, manifest_v2, self.evidence, self.evidence_sha,
                                  2, approval, fault_hook=crash_after_commit)
            active_private = self.data / stager.NAME / "private"
            saved_private = self.base / "saved-private-for-test"
            active_private.rename(saved_private)
            before = _snapshot_tree(self.data)
            with self.assertRaisesRegex(install.InstallError, "no verified private directory"):
                app.recover(self.evidence)
            self.assertEqual(_snapshot_tree(self.data), before)
            saved_private.rename(active_private)

            unexpected = self.data / install.TXN / "backup" / "unowned-old-file"
            unexpected.write_bytes(b"do not delete")
            before = _snapshot_tree(self.data)
            with self.assertRaises(install.InstallError):
                app.recover(self.evidence)
            self.assertEqual(_snapshot_tree(self.data), before)

            unexpected.unlink()
            candidate = self.data / install.TXN / "candidate"
            candidate.mkdir(mode=0o755)
            (candidate / "unowned-candidate-file").write_bytes(b"do not delete")
            before = _snapshot_tree(self.data)
            with self.assertRaises(install.InstallError):
                app.recover(self.evidence)
            self.assertEqual(_snapshot_tree(self.data), before)

    def test_unjournaled_partial_candidate_is_refused_unchanged(self):
        app = self._app()
        app.fs.mkdir(install.TXN, 0o700, app.fs.project_uid, app.fs.project_gid)
        app.fs.mkdir(f"{install.TXN}/candidate", 0o755,
                     app.fs.project_uid, app.fs.project_gid)
        app.fs.write_new(f"{install.TXN}/candidate/unrecognized", b"partial", 0o600,
                         app.fs.project_uid, app.fs.project_gid)
        before = _snapshot_tree(self.data)
        with self.assertRaisesRegex(install.InstallError, "trustworthy journal"):
            app.recover(self.evidence)
        self.assertEqual(_snapshot_tree(self.data), before)

    def test_transaction_root_flock_excludes_concurrent_recovery_and_apply(self):
        second_fs = install.SafeRoot(self.data)
        self.addCleanup(second_fs.close)
        attempted = threading.Event()
        result = []
        before = _snapshot_tree(self.data)

        def contender():
            try:
                with second_fs.transaction_lock():
                    result.append("acquired")
            except install.InstallError as exc:
                result.append(str(exc))
            finally:
                attempted.set()

        with self._app().fs.transaction_lock():
            worker = threading.Thread(target=contender)
            worker.start()
            self.assertTrue(attempted.wait(2))
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, ["another sender install or recovery transaction is in progress"])
        self.assertEqual(_snapshot_tree(self.data), before)

    def test_apply_and_recover_entrypoints_fail_fast_while_another_transaction_holds_lock(self):
        app = self._app()
        other_fs = install.SafeRoot(self.data)
        self.addCleanup(other_fs.close)
        other = install.SenderInstaller(other_fs, self.boundary, allow_synthetic=True)
        before = _snapshot_tree(self.data)
        with app.fs.transaction_lock():
            with self.assertRaisesRegex(install.InstallError, "another sender install"):
                self._install(other, 1)
        self.assertEqual(_snapshot_tree(self.data), before)

        app.fs.close()
        interrupted = self._interrupted_update("published")
        recovery_fs = install.SafeRoot(self.data)
        self.addCleanup(recovery_fs.close)
        recovery = install.SenderInstaller(recovery_fs, self.boundary, allow_synthetic=True)
        before = _snapshot_tree(self.data)
        with interrupted.fs.transaction_lock():
            with self.assertRaisesRegex(install.InstallError, "another sender install"):
                recovery.recover(self.evidence)
        self.assertEqual(_snapshot_tree(self.data), before)
        self.assertEqual(interrupted.recover(self.evidence), "restored-prior-install")

    def test_first_install_crash_rolls_back_without_touching_other_files(self):
        app = self._app()
        unrelated = self.data / "unrelated.txt"
        unrelated.write_bytes(b"unowned")

        def crash(phase):
            if phase == "published":
                raise install.SimulatedCrash(phase)

        _, approval, _ = app.plan_install(self.stage, self.manifest_sha,
                                          self.evidence, self.evidence_sha, 1)
        with self.assertRaises(install.SimulatedCrash):
            app.apply_install(self.stage, self.manifest_sha, self.evidence,
                              self.evidence_sha, 1, approval, fault_hook=crash)
        self.assertEqual(app.recover(self.evidence), "rolled-back-first-install")
        self.assertFalse((self.data / stager.NAME).exists())
        self.assertEqual(unrelated.read_bytes(), b"unowned")

    def test_interrupted_removal_restores_owned_payload_and_private_state(self):
        with self._no_real_service_manager():
            app = self._app()
            self._install(app, 1)
            private = self.data / stager.NAME / "private" / "lan.json"
            private.write_bytes(b"private retained")
            private.chmod(0o600)
            _, approval = app.plan_remove(self.evidence, self.evidence_sha)

            def crash(phase):
                if phase == "published":
                    raise install.SimulatedCrash(phase)

            with self.assertRaises(install.SimulatedCrash):
                app.apply_remove(self.evidence, self.evidence_sha, approval, fault_hook=crash)
            self.assertEqual(app.recover(self.evidence), "restored-prior-install")
            self.assertTrue(app.status(self.evidence)["installed"])
            self.assertEqual((self.data / stager.NAME / "private" / "lan.json").read_bytes(),
                             b"private retained")
            self.assertEqual((self.data / stager.NAME / "5w-comma-mirror-webrtc.service").read_bytes(),
                             stager.UNIT.encode())

    def test_ordinary_update_failure_automatically_rolls_back(self):
        with self._no_real_service_manager():
            app = self._app()
            self._install(app, 1)
            stage_v2, manifest_v2 = self._stage_version("stage-auto-rollback", b"payload v2")
            _, approval, _ = app.plan_install(
                stage_v2, manifest_v2, self.evidence, self.evidence_sha, 2)

            def fail(phase):
                if phase == "published":
                    raise RuntimeError("injected verification failure")

            with self.assertRaisesRegex(RuntimeError, "injected verification"):
                app.apply_install(stage_v2, manifest_v2, self.evidence,
                                  self.evidence_sha, 2, approval, fault_hook=fail)
            self.assertEqual(app.status(self.evidence)["version_code"], 1)
            self.assertEqual((self.data / stager.NAME / "bin/mirror-integration").read_bytes(),
                             b"synthetic sender executable fixture")
            self.assertFalse(app.fs.stat(install.TXN))

    def test_unknown_destination_collision_is_refused_without_mutation(self):
        destination = self.data / stager.NAME
        destination.mkdir()
        sentinel = destination / "not-ours"
        sentinel.write_bytes(b"unknown owner")
        app = self._app()
        with self.assertRaises(install.InstallError):
            app.plan_install(self.stage, self.manifest_sha, self.evidence,
                             self.evidence_sha, 1)
        self.assertEqual(sentinel.read_bytes(), b"unknown owner")
        self.assertEqual(self.boundary.mutations, 0)

    def test_update_refuses_unreviewed_change_in_bound_target_evidence(self):
        app = self._app()
        with self._no_real_service_manager():
            self._install(app, 1)
            changed = dict(self.evidence, python_version="3.11.9")
            changed_sha = _sha(_canonical(changed))
            with self.assertRaisesRegex(install.InstallError, "target evidence changed"):
                app.plan_install(self.stage, self.manifest_sha, changed, changed_sha, 2)
            self.assertEqual(app.status(self.evidence)["version_code"], 1)

    def test_native_encoder_target_facts_reject_old_ffmpeg_or_incompatible_v4l2_claims(self):
        app = self._app()
        expected = self.evidence["h264_encoder"]
        bad_cases = (
            {**expected, "name": "h264_v4l2m2m"},
            {**expected, "device_path": "/dev/video33"},
            {**expected, "input_format": "RGBA"},
            {**expected, "output_format": "MJPEG"},
            {**expected, "requested_profile": "High"},
            {**expected, "requested_entropy": "CABAC"},
            {**expected, "service_access": False},
            {key: value for key, value in expected.items() if key != "max_sessions"},
            {**expected, "max_sessions": 0},
        )
        for encoder in bad_cases:
            with self.subTest(encoder=encoder):
                evidence = dict(self.evidence, h264_encoder=encoder)
                with self.assertRaisesRegex(install.InstallError, "MSM VIDC"):
                    install.validate_target_evidence(evidence, allow_synthetic=True)

    def test_tampered_stage_bad_digest_synthetic_release_evidence_and_bad_approval_fail_before_write(self):
        app = self._app()
        self.assertFalse((self.data / stager.NAME).exists())
        original = (self.stage / "bin/mirror-integration").read_bytes()
        (self.stage / "bin/mirror-integration").write_bytes(original + b"tamper")
        with self.assertRaises(install.InstallError):
            app.plan_install(self.stage, self.manifest_sha, self.evidence,
                             self.evidence_sha, 1)
        (self.stage / "bin/mirror-integration").write_bytes(original)
        with self.assertRaises(install.InstallError):
            app.plan_install(self.stage, "0" * 64, self.evidence, self.evidence_sha, 1)
        with self.assertRaises(install.InstallError):
            install.validate_target_evidence(self.evidence, allow_synthetic=False)
        _, approval, _ = app.plan_install(self.stage, self.manifest_sha,
                                          self.evidence, self.evidence_sha, 1)
        with self.assertRaisesRegex(install.InstallError, "approval digest"):
            app.apply_install(self.stage, self.manifest_sha, self.evidence,
                              self.evidence_sha, 1, "0" * 64)
        self.assertNotEqual(approval, "0" * 64)
        self.assertFalse((self.data / stager.NAME).exists())

    def test_native_encoder_is_required_and_target_abi_digest_and_unit_are_bound(self):
        manifest = json.loads((self.stage / stager.MANIFEST).read_text())
        native = self.stage / stager.ENCODER_PATH
        self.assertEqual(manifest["encoder_sha256"], _sha(native.read_bytes()))
        self.assertEqual(stat.S_IMODE(native.stat().st_mode), 0o755)
        self.assertIn("--encoder-backend native-v4l2", stager.UNIT)
        self.assertIn(f"--encoder-binary {stager.DEVICE_PATH}/{stager.ENCODER_PATH}", stager.UNIT)
        self.assertNotIn("[Install]", stager.UNIT)
        self.assertFalse((self.stage / "private" / "approved").exists())

        original = native.read_bytes()
        native.write_bytes(_fake_aarch64_elf(b"tampered"))
        app = self._app()
        with self.assertRaises(install.InstallError):
            app.plan_install(self.stage, self.manifest_sha, self.evidence,
                             self.evidence_sha, 1)
        self.assertFalse((self.data / stager.NAME).exists())
        native.write_bytes(original)

    def test_native_encoder_stage_rejects_wrong_arch_symlink_and_omission(self):
        wrong = bytearray(_fake_aarch64_elf())
        wrong[18:20] = (62).to_bytes(2, "little")  # EM_X86_64
        bad = self.base / "wrong-arch"
        bad.write_bytes(wrong)
        with patch.object(stager, "validate_binary", return_value=None), \
                self.assertRaisesRegex(ValueError, "ELF64/AArch64"):
            stager.stage(self.base / "wrong-stage", self.binary, bad)
        self.assertFalse((self.base / "wrong-stage").exists())

        link = self.base / "encoder-link"
        link.symlink_to(self.encoder_binary)
        with patch.object(stager, "validate_binary", return_value=None), \
                self.assertRaisesRegex(ValueError, "regular native"):
            stager.stage(self.base / "link-stage", self.binary, link)
        self.assertFalse((self.base / "link-stage").exists())

        from contextlib import redirect_stderr
        import io
        err = io.StringIO()
        with patch("sys.argv", ["stage_webrtc_sender.py", "stage", str(self.base / "missing-stage"),
                                 "--binary", str(self.binary)]), redirect_stderr(err), self.assertRaises(SystemExit) as raised:
            stager.main()  # argparse requires --encoder-binary for every stage.
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--binary and --encoder-binary", err.getvalue())
    def test_registered_service_or_destination_symlink_is_refused(self):
        registered = install.SenderInstaller(
            install.SafeRoot(self.data), install.FakeServiceBoundary(registered=True), allow_synthetic=True)
        self.addCleanup(registered.fs.close)
        with self.assertRaisesRegex(install.InstallError, "registered"):
            registered.plan_install(self.stage, self.manifest_sha, self.evidence,
                                    self.evidence_sha, 1)
        target = self.data / stager.NAME
        target.symlink_to(self.base, target_is_directory=True)
        app = self._app()
        with self.assertRaises(install.InstallError):
            app.plan_install(self.stage, self.manifest_sha, self.evidence,
                             self.evidence_sha, 1)
        self.assertEqual(list(self.base.iterdir()).count(target), 0)

    def test_readonly_systemd_guard_checks_state_without_mutating_units(self):
        unit_dir = self.base / "systemd"
        unit_dir.mkdir()
        executable = Path("/usr/bin/systemctl")
        guard = install.SystemdProjectBoundary(
            str(executable), self.evidence["systemctl_sha256"], unit_dir,
            path_verifier=lambda path, digest: executable)
        replies = [SimpleNamespace(returncode=0, stdout="not-found\n"),
                   SimpleNamespace(returncode=0, stdout="inactive\n")]
        with patch.object(install.subprocess, "run", side_effect=replies) as run:
            guard.assert_inactive_and_unregistered()
        self.assertEqual(run.call_args_list, [
            call(["/usr/bin/systemctl", "show", install.UNIT_NAME,
                  "--property=LoadState", "--value"],
                 check=False, capture_output=True, text=True, timeout=3,
                 env={"LANG": "C", "LC_ALL": "C"}, cwd="/", close_fds=True),
            call(["/usr/bin/systemctl", "show", install.UNIT_NAME,
                  "--property=ActiveState", "--value"],
                 check=False, capture_output=True, text=True, timeout=3,
                 env={"LANG": "C", "LC_ALL": "C"}, cwd="/", close_fds=True),
        ])
        for invocation in run.call_args_list:
            self.assertEqual(invocation.args[0][0], "/usr/bin/systemctl")
            self.assertEqual(invocation.kwargs["env"], {"LANG": "C", "LC_ALL": "C"})
            self.assertNotIn("PATH", invocation.kwargs["env"])
            self.assertEqual(invocation.kwargs["cwd"], "/")
        self.assertEqual(list(unit_dir.iterdir()), [])
        with patch.object(install.subprocess, "run",
                          return_value=SimpleNamespace(returncode=0, stdout="loaded\n")):
            with self.assertRaisesRegex(install.InstallError, "registered"):
                guard.assert_inactive_and_unregistered()

    def test_nonvolatile_runtime_path_refuses_before_systemd_inspection(self):
        executable = Path("/usr/bin/systemctl")
        guard = install.SystemdProjectBoundary(
            str(executable), self.evidence["systemctl_sha256"],
            path_verifier=lambda path, digest: executable)
        with patch.object(install, "_verify_runtime_systemd_mount",
                          side_effect=install.InstallError("/run is read-only ext4")), \
                patch.object(install.subprocess, "run") as run:
            with self.assertRaisesRegex(install.InstallError, "read-only ext4"):
                guard.assert_inactive_and_unregistered()
        run.assert_not_called()

    def test_runtime_target_checks_linux_arm64_and_local_account_identity(self):
        account = SimpleNamespace(pw_name="comma", pw_uid=1234, pw_gid=2345)
        groups = {2345: "comma", 3456: "video"}
        evidence = dict(self.evidence, service_uid=1234, service_gid=2345,
                        service_groups=["comma", "video"])
        lookup_user = lambda name: account
        lookup_group = lambda gid: SimpleNamespace(gr_name=groups[gid])
        lookup_group_ids = lambda name, primary_gid: [primary_gid, 3456]
        install.validate_runtime_identity(
            evidence, system="Linux", machine="aarch64", account_lookup=lookup_user,
            group_lookup=lookup_group, group_ids=lookup_group_ids)
        with self.assertRaisesRegex(install.InstallError, "Linux ARM64"):
            install.validate_runtime_identity(evidence, system="Linux", machine="x86_64",
                                              account_lookup=lookup_user, group_lookup=lookup_group,
                                              group_ids=lookup_group_ids)
        with self.assertRaisesRegex(install.InstallError, "UID/GID/groups"):
            wrong = dict(evidence, service_uid=9999)
            install.validate_runtime_identity(
                wrong, system="Linux", machine="aarch64", account_lookup=lookup_user,
                group_lookup=lookup_group, group_ids=lookup_group_ids)
        with self.assertRaisesRegex(install.InstallError, "systemctl path"):
            install._verified_systemctl_path(str(self.base / "systemctl"), "0" * 64)

    def test_external_evidence_requires_matching_safe_file_and_real_not_synthetic(self):
        evidence_path = self.base / "target-evidence.json"
        evidence_path.write_bytes(_canonical(self.evidence))
        evidence_path.chmod(0o600)
        with self.assertRaisesRegex(install.InstallError, "digest mismatch"):
            install._read_evidence_cli(evidence_path, "0" * 64)
        digest = _sha(evidence_path.read_bytes())
        with self.assertRaisesRegex(install.InstallError, "synthetic"):
            install._read_evidence_cli(evidence_path, digest)
        link = self.base / "evidence-link.json"
        link.symlink_to(evidence_path)
        with self.assertRaises(install.InstallError):
            install._read_evidence_cli(link, digest)

    def test_nonempty_private_stage_and_unknown_payload_are_rejected(self):
        app = self._app()
        (self.stage / "private" / "should-not-copy").write_text("synthetic only")
        with self.assertRaisesRegex(install.InstallError, "private configuration"):
            app.plan_install(self.stage, self.manifest_sha, self.evidence,
                             self.evidence_sha, 1)
        (self.stage / "private" / "should-not-copy").unlink()
        (self.stage / "unexpected").write_text("unknown")
        with self.assertRaises(install.InstallError):
            app.plan_install(self.stage, self.manifest_sha, self.evidence,
                             self.evidence_sha, 1)
        self.assertFalse((self.data / stager.NAME).exists())

    def test_symlinked_bundle_payload_is_rejected_before_any_target_write(self):
        payload = self.stage / "comma/media_contract.py"
        payload.unlink()
        payload.symlink_to(self.base / "not-a-secret")
        (self.base / "not-a-secret").write_text("synthetic only")
        app = self._app()
        with self.assertRaises(install.InstallError):
            app.plan_install(self.stage, self.manifest_sha, self.evidence,
                             self.evidence_sha, 1)
        self.assertFalse((self.data / stager.NAME).exists())


class SenderReadinessBoundaryTests(unittest.TestCase):
    @staticmethod
    def _response(*, ready=True, connected=True, address="127.0.0.1:8767",
                  publisher="127.0.0.1:8768", body=None):
        class Response:
            status = 200

            def read(self, limit=-1):
                return body if body is not None else _canonical({
                    "ready": ready, "publisher_connected": connected,
                    "http_address": address, "publisher_address": publisher,
                })
        return Response()

    def test_bounded_readiness_uses_only_fixed_loopback_and_connected_publisher(self):
        connections = []

        class Connection:
            def __init__(self, host, port, timeout):
                connections.append((host, port, timeout))
            def request(self, method, path, headers):
                self.requested = (method, path, headers)
            def getresponse(self):
                return SenderReadinessBoundaryTests._response()
            def close(self):
                pass

        boundary = install.SystemdProjectBoundary("/usr/bin/systemctl", "0" * 64,
                                                  path_verifier=lambda *_: Path("/usr/bin/systemctl"))
        with patch.object(install.http.client, "HTTPConnection", Connection), \
             patch.object(install.time, "monotonic", side_effect=[0.0, 0.0]):
            result = boundary.wait_ready(install.SENDER_READY_TIMEOUT_SECONDS)
        self.assertEqual(result["scope"], "loopback-process-and-CMIP-only")
        self.assertEqual(connections, [("127.0.0.1", 8767, 1.0)])

    def test_readiness_timeout_rejects_disconnected_or_non_loopback_server(self):
        class Connection:
            def __init__(self, *_args, **_kwargs):
                pass
            def request(self, *_args, **_kwargs):
                pass
            def getresponse(self):
                return SenderReadinessBoundaryTests._response(
                    connected=False, address="192.168.25.43:8767")
            def close(self):
                pass

        boundary = install.SystemdProjectBoundary("/usr/bin/systemctl", "0" * 64,
                                                  path_verifier=lambda *_: Path("/usr/bin/systemctl"))
        with patch.object(install.http.client, "HTTPConnection", Connection), \
             patch.object(install.time, "monotonic", side_effect=[0.0, 0.0, 31.0]), \
             patch.object(install.time, "sleep") as sleep:
            with self.assertRaisesRegex(install.InstallError, "timed out after 30 seconds"):
                boundary.wait_ready(install.SENDER_READY_TIMEOUT_SECONDS)
        sleep.assert_called_once_with(install.SENDER_READY_POLL_SECONDS)

    def test_recovery_reloads_only_stale_cache_for_exact_removed_runtime_unit(self):
        boundary = install.SystemdProjectBoundary(
            "/usr/bin/systemctl", "0" * 64,
            path_verifier=lambda *_: Path("/usr/bin/systemctl"))

        class EmptyUnitDirectory:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            @staticmethod
            def stat(_name):
                return None

        boundary._unit_fs = lambda: EmptyUnitDirectory()
        calls = []
        answers = {
            "LoadState": ["loaded", "not-found"],
            "ActiveState": ["inactive", "inactive"],
            "FragmentPath": [f"{install.SYSTEMD_UNIT_DIRECTORY}/{install.UNIT_NAME}"],
        }

        def systemctl(argv, **_kwargs):
            args = argv[1:]
            calls.append(args)
            if args[0] == "show":
                prop = next(part.split("=", 1)[1] for part in args if part.startswith("--property="))
                return SimpleNamespace(returncode=0, stdout=answers[prop].pop(0) + "\n")
            self.assertEqual(args, ["daemon-reload"])
            return SimpleNamespace(returncode=0, stdout="")

        with patch.object(install.subprocess, "run", side_effect=systemctl):
            result = boundary.recover(stager.UNIT.encode("utf-8"))

        self.assertEqual(result["state"], "absent")
        self.assertFalse(result["registered"])
        self.assertEqual(sum(args == ["daemon-reload"] for args in calls), 1)

    def test_recovery_does_not_reload_a_foreign_cached_unit(self):
        boundary = install.SystemdProjectBoundary(
            "/usr/bin/systemctl", "0" * 64,
            path_verifier=lambda *_: Path("/usr/bin/systemctl"))

        class EmptyUnitDirectory:
            def __enter__(self):
                return self
            def __exit__(self, *_args):
                return False
            @staticmethod
            def stat(_name):
                return None

        boundary._unit_fs = lambda: EmptyUnitDirectory()
        calls = []
        properties = {"LoadState": "loaded", "ActiveState": "inactive",
                      "FragmentPath": f"/usr/lib/systemd/system/{install.UNIT_NAME}"}

        def systemctl(argv, **_kwargs):
            args = argv[1:]
            calls.append(args)
            prop = next(part.split("=", 1)[1] for part in args if part.startswith("--property="))
            return SimpleNamespace(returncode=0, stdout=properties[prop] + "\n")

        with patch.object(install.subprocess, "run", side_effect=systemctl):
            with self.assertRaisesRegex(install.InstallError, "without its owned unit file"):
                boundary.recover(stager.UNIT.encode("utf-8"))

        self.assertFalse(any(args == ["daemon-reload"] for args in calls))

    def test_runtime_unit_path_is_volatile_and_does_not_target_etc(self):
        self.assertEqual(install.SYSTEMD_UNIT_DIRECTORY, "/run/systemd/system")
        evidence = _evidence()
        self.assertEqual(evidence["unit_directory"], "/run/systemd/system")
        evidence["unit_directory"] = "/etc/systemd/system"
        with self.assertRaisesRegex(install.InstallError, "runtime unit path"):
            install.validate_target_evidence(evidence, allow_synthetic=True)

    def test_runtime_unit_registration_requires_tmpfs_run_and_same_filesystem(self):
        mountinfo = """35 25 8:1 / / rw,relatime - ext4 /dev/root rw
36 35 0:32 / /run rw,nosuid,nodev - tmpfs tmpfs rw
37 36 0:32 / /run/systemd/system rw,nosuid,nodev - tmpfs tmpfs rw
"""
        install.validate_volatile_systemd_path(mountinfo, 32, 32)
        with self.assertRaisesRegex(install.InstallError, "single verified tmpfs"):
            install.validate_volatile_systemd_path(mountinfo.replace("/run rw,nosuid,nodev - tmpfs", "/run rw,relatime - ext4"), 32, 32)
        with self.assertRaisesRegex(install.InstallError, "read-only"):
            install.validate_volatile_systemd_path(mountinfo.replace("/run rw,nosuid,nodev", "/run ro,nosuid,nodev"), 32, 32)
        with self.assertRaisesRegex(install.InstallError, "unit directory is read-only"):
            install.validate_volatile_systemd_path(mountinfo.replace("/run/systemd/system rw,nosuid,nodev", "/run/systemd/system ro,nosuid,nodev"), 32, 32)
        with self.assertRaisesRegex(install.InstallError, "single verified tmpfs"):
            install.validate_volatile_systemd_path(mountinfo + "38 36 0:44 / /run rw - tmpfs tmpfs rw\n", 32, 32)
        with self.assertRaisesRegex(install.InstallError, "not on volatile /run"):
            install.validate_volatile_systemd_path(mountinfo, 32, 44)


if __name__ == "__main__":
    unittest.main()
