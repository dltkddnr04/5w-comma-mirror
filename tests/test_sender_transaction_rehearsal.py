import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


from scripts import rehearse_webrtc_sender_transaction as transaction


ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "scripts/rehearse_webrtc_sender_transaction.py"


class SenderTransactionRehearsalTest(unittest.TestCase):
    def test_real_entry_point_runs_fake_root_transaction(self):
        result = subprocess.run(
            [sys.executable, str(ENTRY)], cwd=ROOT, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "offline-fake-root-only")
        self.assertEqual(report["static_compatibility"], "synthetic-only")
        for key in ("initial_install", "update", "interrupted_update_recovery", "explicit_rollback",
                    "readiness_failure_recovery", "idempotent_replay", "removal"):
            self.assertEqual(report[key], "pass")
        self.assertTrue(report["private_placeholder_preserved"])
        self.assertTrue(report["unrelated_files_preserved"])
        self.assertEqual(report["system_manager_invocations"], 0)
        self.assertFalse(report["release_eligible"])
        self.assertEqual(report["hardware_acceptance"], "not-run")

    def test_entry_point_refuses_target_arguments(self):
        result = subprocess.run(
            [sys.executable, str(ENTRY), "--target", "/"], cwd=ROOT, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("unrecognized arguments", result.stderr)


    def test_cli_rejects_unreviewed_artifact_before_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / "artifact"
            encoder = Path(directory) / "encoder"
            binary.write_bytes(b"fixture")
            header = bytearray(64)
            header[:7] = b"\x7fELF\x02\x01\x01"
            header[16:18] = (3).to_bytes(2, "little")
            header[18:20] = (183).to_bytes(2, "little")
            header[20:24] = (1).to_bytes(4, "little")
            encoder.write_bytes(bytes(header) + b"synthetic")
            wrong_digest = hashlib.sha256(b"different").hexdigest()
            encoder_digest = hashlib.sha256(encoder.read_bytes()).hexdigest()
            result = subprocess.run(
                [sys.executable, str(ENTRY), "--candidate-binary", str(binary),
                 "--expected-candidate-sha256", wrong_digest,
                 "--candidate-encoder-binary", str(encoder),
                 "--expected-encoder-sha256", encoder_digest],
                capture_output=True, text=True, check=False, timeout=10,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("candidate binary digest mismatch", result.stderr)
            self.assertEqual(binary.read_bytes(), b"fixture")


class FakeRootTransactions(unittest.TestCase):
    def setUp(self):
        self.fake = transaction.FakeRoot()
        self.addCleanup(self.fake.temporary.cleanup)
        self.environment = transaction.synthetic_environment()
        self.first = transaction._stage_fixture(self.fake, 12)
        self.next = transaction._stage_fixture(self.fake, 13)
        self.active, self.unit, self.state = transaction._paths(self.fake)

    def proposed(self, operation="install", **fields):
        return transaction.prepare(self.fake, operation, self.environment, **fields)[1]

    def apply(self, operation="install", *, approval=None, interrupt_at=None, **fields):
        approval = approval or self.proposed(operation, **fields)
        return transaction.apply(self.fake, operation, self.environment, approval=approval,
                                 interrupt_at=interrupt_at, **fields)

    def snapshot(self):
        return {str(path.relative_to(self.fake.target)): (path.stat().st_mode, path.read_bytes())
                for path in self.fake.target.rglob("*") if path.is_file()}

    def test_approval_rechecks_current_bytes_candidate_modes_and_environment(self):
        self.apply(**self.first)
        approval = self.proposed(**self.next)
        baseline = self.snapshot()
        for field in ("encoder_available", "encoder_max_sessions", "service_account"):
            with self.subTest(field=field):
                changed = copy.deepcopy(self.environment)
                changed["observed"]["comma4"].pop(field)
                with self.assertRaisesRegex(ValueError, "platform prerequisites"):
                    transaction.apply(self.fake, "install", changed, approval=approval, **self.next)
        with self.assertRaisesRegex(ValueError, "approval"):
            self.apply(approval="0" * 64, **self.next)
        self.assertEqual(self.snapshot(), baseline)
        self.assertFalse(self.fake.transactions.exists())
        self.state.write_bytes(self.state.read_bytes() + b" ")
        with self.assertRaisesRegex(ValueError, "approval"):
            self.apply(approval=approval, **self.next)
        candidate = self.next["candidate"] / "bin/mirror-integration"
        candidate.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "file permissions"):
            self.apply(approval=approval, **self.next)
        candidate.chmod(0o755)
        candidate.write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "binary digest"):
            self.apply(approval=approval, **self.next)

    def test_reviewed_staged_bundle_digest_is_external_and_binds_full_fake_install(self):
        candidate = self.next["candidate"]
        stage_manifest_digest = transaction.sender.status(candidate)["manifest_sha256"]
        before = transaction._managed_files(candidate, empty_private=True)
        with mock.patch.object(transaction.sender, "validate_binary", return_value=None):
            report = transaction.rehearse(
                candidate_stage=candidate,
                expected_stage_manifest=stage_manifest_digest,
                version=14,
            )
        self.assertEqual(report["mode"], "offline-fake-root-only")
        self.assertEqual(report["candidate"], "reviewed-staged-tree")
        self.assertEqual(report["candidate_stage_manifest_sha256"], stage_manifest_digest)
        self.assertEqual(report["candidate_version_code"], 14)
        self.assertEqual(report["initial_install"], "pass")
        self.assertEqual(report["explicit_rollback"], "pass")
        self.assertEqual(report["system_manager_invocations"], 0)
        self.assertFalse(report["release_eligible"])
        self.assertEqual(transaction._managed_files(candidate, empty_private=True), before)

    def test_native_helper_is_part_of_fake_root_inventory_and_cannot_be_tampered(self):
        candidate = self.next["candidate"]
        helper = candidate / transaction.sender.ENCODER_PATH
        self.assertTrue(helper.is_file())
        self.assertEqual(helper.stat().st_mode & 0o777, 0o755)
        manifest_sha = transaction.sender.status(candidate)["manifest_sha256"]
        original = helper.read_bytes()
        helper.write_bytes(original + b"tamper")
        with self.assertRaisesRegex(ValueError, "manifest|staged"):
            transaction.rehearse(candidate_stage=candidate,
                                 expected_stage_manifest=manifest_sha, version=14)
        helper.write_bytes(original)

    def test_reviewed_staged_bundle_rejects_bad_external_digest_and_private_activation(self):
        candidate = self.next["candidate"]
        good_digest = transaction.sender.status(candidate)["manifest_sha256"]
        with self.assertRaisesRegex(ValueError, "manifest digest mismatch"):
            transaction.rehearse(candidate_stage=candidate, expected_stage_manifest="0" * 64, version=14)
        self.assertTrue(candidate.is_dir())
        self.assertTrue(transaction.sender.status(candidate)["private_directory_empty"])

        private = candidate / "private/lan.json"
        private.write_text('{"synthetic":"private test config"}', encoding="utf-8")
        # Private operator configuration is intentionally omitted from the
        # package inventory, but it prevents a candidate from rehearsal.
        self.assertEqual(transaction.sender.status(candidate)["manifest_sha256"], good_digest)
        with self.assertRaisesRegex(ValueError, "inactive and contain no operator configuration"):
            transaction.rehearse(candidate_stage=candidate, expected_stage_manifest=good_digest, version=14)
        private.unlink()

    def test_reviewed_staged_bundle_rejects_manifest_tamper_and_version_errors(self):
        candidate = self.next["candidate"]
        manifest_path = candidate / transaction.sender.MANIFEST
        original = manifest_path.read_bytes()
        manifest = json.loads(original)
        manifest["activation_default"] = True
        manifest_path.write_text(json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n",
                                 encoding="utf-8")
        altered_digest = transaction._hash(manifest_path)
        with self.assertRaisesRegex(ValueError, "ownership manifest"):
            transaction.rehearse(candidate_stage=candidate, expected_stage_manifest=altered_digest, version=14)
        manifest_path.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "version"):
            transaction.rehearse(candidate_stage=candidate,
                                 expected_stage_manifest=transaction.sender.status(candidate)["manifest_sha256"],
                                 version=0)

    def test_first_install_refuses_existing_unowned_unit_or_state(self):
        approval = self.proposed(**self.first)
        for path in (self.unit, self.state):
            with self.subTest(path=path.name):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"unrelated")
                before = self.snapshot()
                with self.assertRaisesRegex(ValueError, "unowned or incomplete"):
                    self.apply(approval=approval, **self.first)
                self.assertEqual(self.snapshot(), before)
                self.assertFalse(self.active.exists())
                path.unlink()

    def test_interrupt_every_precommit_boundary_restores_bytes_and_retries(self):
        self.apply(**self.first)
        private = self.active / "private/operator-placeholder.txt"
        private.write_text("synthetic", encoding="utf-8")
        baseline = self.snapshot()
        for point in ("after_prepare", "after_old_move", "after_payload_swap",
                      "after_unit_swap", "after_manifest"):
            with self.subTest(point=point):
                approved = self.proposed(**self.next)
                with self.assertRaises(transaction.SimulatedPowerLoss):
                    self.apply(approval=approved, interrupt_at=point, **self.next)
                with self.assertRaisesRegex(ValueError, "recover pending"):
                    self.proposed(**self.next)
                self.assertEqual(transaction.recover(self.fake), "restored-prior-managed-state")
                self.assertEqual(self.snapshot(), baseline)
                self.assertEqual(self.fake.manager.state, "ready")
        self.assertEqual(self.apply(**self.next), "committed")
        self.assertEqual(self.apply(**self.next), "no-op")

    def test_first_start_failure_removes_own_partial_files(self):
        self.fake.manager.fail_at = "start"
        with self.assertRaisesRegex(ValueError, "simulated manager start"):
            self.apply(**self.first)
        self.assertFalse(any(path.exists() for path in (self.active, self.unit, self.state)))
        self.assertEqual(self.fake.manager.state, "absent")

    def test_committed_update_and_removal_can_finish_after_interruption(self):
        self.apply(**self.first)
        with self.assertRaises(transaction.SimulatedPowerLoss):
            self.apply(interrupt_at="after_commit", **self.next)
        self.assertEqual(transaction.recover(self.fake), "finalized-committed-state")
        self.assertEqual(transaction._active_state(self.fake)["version_code"], 13)
        (self.active / "private/note").write_bytes(b"keep me")
        with self.assertRaises(transaction.SimulatedPowerLoss):
            self.apply("remove", interrupt_at="after_commit")
        self.assertEqual(transaction.recover(self.fake), "finalized-committed-state")
        self.assertEqual((self.fake.retained_private / "note").read_bytes(), b"keep me")
        self.assertFalse(any(path.exists() for path in (self.active, self.unit, self.state)))
        self.assertEqual(self.apply("remove"), "no-op")

    def test_interrupted_removal_restores_prior_and_unknown_changes_block_recovery(self):
        self.apply(**self.first)
        initial = self.snapshot()
        with self.assertRaises(transaction.SimulatedPowerLoss):
            self.apply("remove", interrupt_at="after_removal")
        self.assertEqual(transaction.recover(self.fake), "restored-prior-managed-state")
        self.assertEqual(self.snapshot(), initial)
        with self.assertRaises(transaction.SimulatedPowerLoss):
            self.apply(interrupt_at="after_payload_swap", **self.next)
        note = self.active / "private/late-user-note"
        note.write_bytes(b"external to the transaction")
        with self.assertRaisesRegex(ValueError, "private changes"):
            transaction.recover(self.fake)
        self.assertTrue((self.fake.transactions / "journal.json").is_file())
        self.assertEqual(note.read_bytes(), b"external to the transaction")

    def test_rollback_refuses_altered_snapshot_and_unowned_active_file(self):
        self.apply(**self.first)
        self.apply(**self.next)
        snapshot = self.fake.previous / "payload"
        previous = (snapshot / transaction.sender.SOURCES[0])
        previous.write_bytes(b"altered previous")
        baseline = self.snapshot()
        with self.assertRaisesRegex(ValueError, "ownership manifest"):
            self.apply("rollback", candidate=snapshot, version=12, binary_sha256=self.first["binary_sha256"])
        self.assertEqual(self.snapshot(), baseline)
        (self.active / "unowned.txt").write_bytes(b"user-owned")
        with self.assertRaisesRegex(ValueError, "inventory"):
            self.apply("remove")
        self.assertEqual((self.active / "unowned.txt").read_bytes(), b"user-owned")

    def test_symlinked_ancestor_is_rejected_without_writing_outside_fake_root(self):
        outside = self.fake.home / "outside-fixture"
        outside.mkdir()
        (self.fake.target / "etc").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.apply(**self.first)
        self.assertEqual(list(outside.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
