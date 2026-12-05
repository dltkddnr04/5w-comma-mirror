import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import package_webrtc_sender_bundle as packager
from scripts import stage_webrtc_sender as stager
from scripts import verify_webrtc_sender_bundle as verifier


def _fake_aarch64_elf(payload=b"bundle-test"):
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    header[16:18] = (3).to_bytes(2, "little")
    header[18:20] = (183).to_bytes(2, "little")
    header[20:24] = (1).to_bytes(4, "little")
    return bytes(header) + payload


class WebRTCSenderBundleTests(unittest.TestCase):
    def test_one_download_verifies_then_fake_installs_activates_and_rolls_back(self):
        with tempfile.TemporaryDirectory(prefix="sender-bundle-test-") as temporary:
            base = Path(temporary)
            binary = base / "mirror-integration"
            encoder = base / "encoder"
            binary.write_bytes(b"synthetic sender fixture")
            encoder.write_bytes(_fake_aarch64_elf())
            stage = base / stager.NAME
            with patch.object(stager, "validate_binary", return_value=None):
                stager.stage(stage, binary, encoder)
                staged = stager.status(stage)
            bundle = base / "bundle"
            source_sha = "a" * 40
            manifest_sha = packager.build(stage, source_sha, bundle)
            self.assertEqual(verifier.verify(bundle, manifest_sha)["source_sha"], source_sha)

            # Exercise the actual single-file delivery boundary: inspect every
            # archive member before manually extracting it into a clean root.
            archive = base / "comma-mirror-webrtc-sender-installer-unsigned.tar.gz"
            unpacked = base / "downloaded"
            unpacked.mkdir()
            with tarfile.open(archive, "w:gz") as output:
                output.add(bundle, arcname="comma-mirror-webrtc-sender")
            with tarfile.open(archive, "r:gz") as packaged:
                members = packaged.getmembers()
                expected = {"comma-mirror-webrtc-sender"} | {
                    "comma-mirror-webrtc-sender/" + path.relative_to(bundle).as_posix()
                    for path in bundle.rglob("*")
                }
                names = {member.name.rstrip("/") for member in members}
                self.assertEqual(names, expected)
                for member in members:
                    path = Path(member.name)
                    self.assertFalse(path.is_absolute())
                    self.assertNotIn("..", path.parts)
                    self.assertTrue(member.isdir() or member.isfile())
                for member in members:
                    relative = Path(member.name.rstrip("/"))
                    destination = unpacked / relative
                    if member.isdir():
                        destination.mkdir(parents=True, exist_ok=True)
                        destination.chmod(member.mode & 0o777)
                    else:
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        source = packaged.extractfile(member)
                        self.assertIsNotNone(source)
                        destination.write_bytes(source.read())
                        destination.chmod(member.mode & 0o777)
            bundle = unpacked / "comma-mirror-webrtc-sender"
            self.assertEqual(verifier.verify(bundle, manifest_sha)["source_sha"], source_sha)
            self.assertEqual((bundle / "install.sh").stat().st_mode & 0o777, 0o755)

            verified = subprocess.run(
                [str(bundle / "install.sh"), "verify", manifest_sha],
                cwd=bundle, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(verified.returncode, 0, verified.stderr)
            self.assertIn("SENDER_BUNDLE_INTEGRITY_PASS", verified.stdout)
            parked_help = subprocess.run(
                [str(bundle / "install.sh"), "plan-parked-run", manifest_sha, "--help"],
                cwd=bundle, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(parked_help.returncode, 0, parked_help.stderr)
            self.assertIn("--interface", parked_help.stdout)
            self.assertIn("--bind", parked_help.stdout)
            self.assertIn("--scope", parked_help.stdout)
            self.assertFalse((bundle / "scripts/collect_webrtc_target_evidence.py").exists())
            self.assertFalse((bundle / "scripts/rehearse_webrtc_sender_bundle.py").exists())

            rehearsal = subprocess.run(
                [sys.executable, str(Path(__file__).resolve().parents[1] /
                                     "scripts/rehearse_webrtc_sender_bundle.py"),
                 "--bundle-root", str(bundle),
                 "--expected-bundle-manifest-sha256", manifest_sha,
                 "--version-code", "19"],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(rehearsal.returncode, 0, rehearsal.stderr + rehearsal.stdout)
            report = json.loads(rehearsal.stdout)
            self.assertEqual(report["mode"], "offline-fake-root-only")
            self.assertEqual(report["inactive_install"], "pass")
            self.assertEqual(report["explicit_activation"], "pass")
            self.assertEqual(report["start_failure_rollback"], "pass")
            self.assertEqual(report["pinned_hook_plan_install_idempotence_rollback"], "pass")
            self.assertEqual(report["parked_install_run"], "pass")
            self.assertEqual(report["parked_repeat_noop"], "pass")
            self.assertEqual(report["parked_start_failure_rollback"], "pass")
            self.assertEqual(report["unowned_state_preserved"], "pass")
            self.assertEqual(report["system_manager_invocations"], 0)
            self.assertFalse(report["release_eligible"])
            self.assertEqual(stager.status(stage), staged)

            tampered = bundle / "scripts/install_webrtc_sender.py"
            original = tampered.read_bytes()
            tampered.write_bytes(original + b"# altered\n")
            with self.assertRaisesRegex(verifier.BundleError, "inventory|checksum|manifest"):
                verifier.verify(bundle, manifest_sha)
            tampered.write_bytes(original)

            extra = bundle / "unexpected.txt"
            extra.write_text("extra", encoding="ascii")
            with self.assertRaisesRegex(verifier.BundleError, "inventory"):
                verifier.verify(bundle, manifest_sha)

    def test_bundle_digest_is_required_and_wrong_digest_fails_before_mutation(self):
        with tempfile.TemporaryDirectory(prefix="sender-bundle-digest-test-") as temporary:
            base = Path(temporary)
            binary = base / "mirror-integration"
            encoder = base / "encoder"
            binary.write_bytes(b"synthetic sender fixture")
            encoder.write_bytes(_fake_aarch64_elf())
            stage = base / stager.NAME
            with patch.object(stager, "validate_binary", return_value=None):
                stager.stage(stage, binary, encoder)
            bundle = base / "bundle"
            manifest_sha = packager.build(stage, "b" * 40, bundle)
            with self.assertRaisesRegex(verifier.BundleError, "digest mismatch"):
                verifier.verify(bundle, "0" * 64)
            self.assertEqual(verifier.verify(bundle, manifest_sha)["activation_default"], False)

    def test_manifest_cannot_authorize_non_executable_entrypoint(self):
        with tempfile.TemporaryDirectory(prefix="sender-bundle-mode-test-") as temporary:
            base = Path(temporary)
            binary = base / "mirror-integration"
            encoder = base / "encoder"
            binary.write_bytes(b"synthetic sender fixture")
            encoder.write_bytes(_fake_aarch64_elf())
            stage = base / stager.NAME
            with patch.object(stager, "validate_binary", return_value=None):
                stager.stage(stage, binary, encoder)
            bundle = base / "bundle"
            packager.build(stage, "c" * 40, bundle)

            entrypoint = bundle / "install.sh"
            entrypoint.chmod(0o644)
            manifest_path = bundle / "bundle-manifest.json"
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            manifest["files"]["install.sh"]["mode"] = 0o644
            manifest_bytes = (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()
            manifest_path.write_bytes(manifest_bytes)
            manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
            (bundle / "BUNDLE-MANIFEST-SHA256").write_text(manifest_sha + "\n", encoding="ascii")
            checksummed = [name for name in manifest["files"]]
            checksummed += ["bundle-manifest.json", "BUNDLE-MANIFEST-SHA256"]
            (bundle / "SHA256SUMS").write_text(
                "".join(f"{hashlib.sha256((bundle / name).read_bytes()).hexdigest()}  {name}\n"
                        for name in sorted(checksummed)), encoding="ascii")
            with self.assertRaisesRegex(verifier.BundleError, "permissions differ"):
                verifier.verify(bundle, manifest_sha)


if __name__ == "__main__":
    unittest.main()
