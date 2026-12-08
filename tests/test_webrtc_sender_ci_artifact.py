import hashlib
from pathlib import Path
import re
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import rehearse_webrtc_sender_transaction as rehearsal
from scripts import stage_webrtc_sender as stager


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/webrtc-jni-validation.yml"
ARTIFACT_NAME = "webrtc-sender-stage-unsigned"


def _job(text, job_name):
    match = re.search(
        rf"(?ms)^  {re.escape(job_name)}:\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)", text)
    if not match:
        raise AssertionError(f"workflow has no {job_name!r} job")
    return match.group(1)


def _sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fake_aarch64_elf(payload=b"test-helper"):
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    header[16:18] = (3).to_bytes(2, "little")
    header[18:20] = (183).to_bytes(2, "little")
    header[20:24] = (1).to_bytes(4, "little")
    return bytes(header) + payload


class WebRTCSenderCIArtifactTests(unittest.TestCase):
    def test_sender_stage_job_is_trusted_main_read_only_unsigned_and_provenanced(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        job = _job(workflow, "sender-stage")

        self.assertRegex(workflow, r"(?m)^permissions:\n  contents: read\s*$")
        self.assertIn("if: github.repository == 'narupilot/mirror' && github.repository_id == '1480218178' && github.event_name == 'push' && github.ref == 'refs/heads/main'", job)
        self.assertIn("persist-credentials: false", job)
        self.assertRegex(job, r"(?s)GOOS=linux\s+GOARCH=arm64\s+CGO_ENABLED=0\s+go build")
        self.assertIn("./cmd/mirror-integration", job)
        self.assertIn("vcs.revision", job)
        self.assertIn("$GITHUB_SHA", job)
        self.assertIn("vcs.modified=false", job)
        self.assertIn("readelf -h", job)
        self.assertRegex(job, r"(?i)AArch64")
        self.assertIn("scripts/stage_webrtc_sender.py", job)
        self.assertIn("g++-aarch64-linux-gnu", job)
        self.assertIn("aarch64-linux-gnu-g++", job)
        self.assertIn("native/build_v4l2_encoder.sh --target-only", job)
        self.assertIn("--encoder-binary \"$encoder_binary\"", job)
        self.assertIn("ENCODER-BUILD-INFO.txt", job)
        self.assertIn("ENCODER-ELF-HEADER.txt", job)
        self.assertIn("ENCODER-ELF-NEEDED.txt", job)
        self.assertIn("stage", job)
        self.assertIn("status", job)
        self.assertIn("tar", job)
        self.assertIn("sha256sum", job)
        self.assertIn("sha256sum --strict -c", job)
        self.assertNotIn("scripts/rehearse_webrtc_sender_transaction.py", job)
        self.assertNotIn("SENDER_STAGE_FAKE_ROOT_REHEARSAL_PASS", job)
        self.assertIn("scripts/package_webrtc_sender_bundle.py", job)
        self.assertIn("-m scripts.verify_webrtc_sender_bundle", job)
        self.assertIn("SENDER_BUNDLE_FAKE_ROOT_LIFECYCLE_PASS", job)
        self.assertIn("comma-mirror-webrtc-sender-installer-unsigned.tar.gz", job)
        self.assertIn("SENDER-BUNDLE-MANIFEST-SHA256", job)
        self.assertIn("install.sh", job)
        self.assertIn("scripts/capture_hook_transaction.py",
                      (ROOT / "scripts/verify_webrtc_sender_bundle.py").read_text(encoding="utf-8"))
        verifier = (ROOT / "scripts/verify_webrtc_sender_bundle.py").read_text(encoding="utf-8")
        self.assertIn("scripts/collect_webrtc_target_evidence.py", verifier)
        self.assertNotIn("scripts/rehearse_webrtc_sender_bundle.py", verifier)
        self.assertIn("python3 scripts/rehearse_webrtc_sender_bundle.py", job)
        self.assertIn("scripts/parked_sender_flow.py", verifier)
        install_entrypoint = (ROOT / "scripts/webrtc_sender_install.sh").read_text(encoding="utf-8")
        self.assertIn("prepare-target-evidence", install_entrypoint)
        self.assertIn("prepare-activation-evidence", install_entrypoint)
        self.assertIn("probe-encoder-once", install_entrypoint)
        self.assertIn("collect-target", install_entrypoint)
        self.assertIn("plan-parked-run", install_entrypoint)
        self.assertIn("parked-run", install_entrypoint)
        self.assertIn("activation_default", job)
        self.assertIn("release_eligible", job)
        self.assertIn("actions/upload-artifact", job)
        self.assertIn(f"name: {ARTIFACT_NAME}", job)
        self.assertIn("retention-days:", job)

        lower = job.lower()
        for forbidden in ("${{ secrets.", "sign_webrtc_release.sh", "apksigner sign",
                          "gh release", "git push", "git tag", "systemctl start",
                          "systemctl enable"):
            self.assertNotIn(forbidden, lower)
        self.assertNotRegex(workflow, r"(?m)^\s*pull_request_target:")

    def test_staged_archive_round_trips_through_real_stager_and_fake_transaction(self):
        with tempfile.TemporaryDirectory(prefix="sender-ci-archive-test-") as temp:
            root = Path(temp)
            binary = root / "mirror-integration"
            encoder_binary = root / "msm-v4l2-encoder-helper"
            binary.write_bytes(b"synthetic ARM64 sender fixture; build validation is patched")
            encoder_binary.write_bytes(_fake_aarch64_elf())
            stage = root / stager.NAME
            archive = root / "comma-mirror-webrtc-sender.tar.gz"
            sums = root / "SHA256SUMS"

            with patch.object(stager, "validate_binary", return_value=None):
                stager.stage(stage, binary, encoder_binary)
                staged = stager.status(stage)
                with tarfile.open(archive, "w:gz") as output:
                    output.add(stage, arcname=stager.NAME, recursive=True)

            sums.write_text(f"{_sha256(archive)}  {archive.name}\n", encoding="ascii")
            recorded_digest, recorded_name = sums.read_text(encoding="ascii").split()
            self.assertEqual(recorded_name, archive.name)
            self.assertEqual(recorded_digest, _sha256(archive))

            with tarfile.open(archive, "r:gz") as packaged:
                members = packaged.getmembers()
                self.assertTrue(members)
                self.assertEqual({Path(member.name).parts[0] for member in members}, {stager.NAME})
                self.assertTrue(all(member.isfile() or member.isdir() for member in members))
                self.assertFalse(any("lan.json" in member.name or "approved" in member.name
                                     for member in members))
                unpacked = root / "unpacked"
                unpacked.mkdir()
                for member in members:
                    parts = Path(member.name).parts
                    self.assertTrue(parts and not Path(member.name).is_absolute())
                    self.assertNotIn("..", parts)
                    destination = unpacked.joinpath(*parts)
                    if member.isdir():
                        destination.mkdir(parents=True, exist_ok=True)
                        destination.chmod(member.mode & 0o777)
                    else:
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        source = packaged.extractfile(member)
                        self.assertIsNotNone(source)
                        destination.write_bytes(source.read())
                        destination.chmod(member.mode & 0o777)

            extracted = root / "unpacked" / stager.NAME
            with patch.object(stager, "validate_binary", return_value=None):
                observed = stager.status(extracted)
                self.assertEqual(observed, staged)
                self.assertEqual(observed["activation_default"], False)
                self.assertTrue(observed["private_directory_empty"])

                result = rehearsal.rehearse(
                    candidate_stage=extracted,
                    expected_stage_manifest=observed["manifest_sha256"],
                    version=17,
                )
            self.assertEqual(result["mode"], "offline-fake-root-only")
            self.assertEqual(result["candidate"], "reviewed-staged-tree")
            self.assertEqual(result["candidate_stage_manifest_sha256"], observed["manifest_sha256"])
            self.assertEqual(result["initial_install"], "pass")
            self.assertEqual(result["interrupted_update_recovery"], "pass")
            self.assertEqual(result["explicit_rollback"], "pass")
            self.assertEqual(result["system_manager_invocations"], 0)
            self.assertFalse(result["release_eligible"])
            self.assertEqual(result["hardware_acceptance"], "not-run")

    def test_tampered_extracted_stage_fails_before_fake_rehearsal_mutation(self):
        with tempfile.TemporaryDirectory(prefix="sender-ci-tamper-test-") as temp:
            root = Path(temp)
            binary = root / "mirror-integration"
            encoder_binary = root / "msm-v4l2-encoder-helper"
            binary.write_bytes(b"synthetic sender")
            encoder_binary.write_bytes(_fake_aarch64_elf())
            stage = root / stager.NAME
            with patch.object(stager, "validate_binary", return_value=None):
                stager.stage(stage, binary, encoder_binary)
                manifest_sha = stager.status(stage)["manifest_sha256"]
                target = stage / "bin/mirror-integration"
                target.write_bytes(target.read_bytes() + b"tamper")
                with self.assertRaisesRegex(ValueError, "ownership manifest|manifest"):
                    rehearsal.rehearse(
                        candidate_stage=stage,
                        expected_stage_manifest=manifest_sha,
                        version=18,
                    )


if __name__ == "__main__":
    unittest.main()
