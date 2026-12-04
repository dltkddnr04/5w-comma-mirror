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


def _sha(data):
    return hashlib.sha256(data).hexdigest()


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
        "unit_directory": "/etc/systemd/system",
        "systemctl_path": "/usr/bin/systemctl", "systemctl_sha256": "0" * 64,
        "h264_encoder": {"name": "h264_v4l2m2m", "format": "h264",
                          "available": True, "service_access": True},
    }


class WebRTCSenderInstallTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="sender-install-test-")
        self.base = Path(self.temporary.name)
        self.data = self.base / "data"
        self.data.mkdir(mode=0o700)
        self.stage = self.base / "stage"
        self.binary = self.base / "sender-fixture"
        self.binary.write_bytes(b"synthetic sender executable fixture")
        with patch.object(stager, "validate_binary", return_value=None):
            stager.stage(self.stage, self.binary)
        self.manifest_sha = stager.status(self.stage)["manifest_sha256"]
        self.evidence = _evidence()
        self.evidence_sha = _sha(_canonical(self.evidence))
        self.boundary = install.FakeServiceBoundary()

    def tearDown(self):
        self.temporary.cleanup()

    def _app(self):
        fs = install.SafeRoot(self.data)
        self.addCleanup(fs.close)
        return install.SenderInstaller(fs, self.boundary, allow_synthetic=True)

    def _install(self, app, version):
        plan, approved, _ = app.plan_install(
            self.stage, self.manifest_sha, self.evidence, self.evidence_sha, version)
        self.assertIn(plan["operation"], {"install", "update"})
        return app.apply_install(self.stage, self.manifest_sha, self.evidence,
                                 self.evidence_sha, version, approved)

    def _stage_version(self, name, payload):
        binary = self.base / f"{name}-binary"
        binary.write_bytes(payload)
        stage = self.base / name
        with patch.object(stager, "validate_binary", return_value=None):
            stager.stage(stage, binary)
        return stage, stager.status(stage)["manifest_sha256"]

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

    def test_install_update_and_remove_preserve_private_jpeg_and_exact_unit(self):
        legacy = self.data / "5w-comma-mirror"
        legacy.mkdir()
        (legacy / "legacy-service-sentinel").write_bytes(b"keep legacy preview")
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
            self.assertEqual((legacy / "legacy-service-sentinel").read_bytes(), b"keep legacy preview")
            self.assertEqual(self.boundary.mutations, 0)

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

    def test_unknown_destination_legacy_collision_is_refused_without_mutation(self):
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
        guard = install.SystemdReadOnlyBoundary(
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


if __name__ == "__main__":
    unittest.main()
