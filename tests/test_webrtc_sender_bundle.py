import contextlib
import hashlib
import importlib.util
import io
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
from scripts import install_webrtc_sender as installer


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
            interactive_help = subprocess.run(
                [str(bundle / "install.sh"), "install-and-start", manifest_sha, "--help"],
                cwd=bundle, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(interactive_help.returncode, 0, interactive_help.stderr)
            self.assertIn("install-and-start", interactive_help.stdout)
            self.assertTrue((bundle / "scripts/collect_webrtc_target_evidence.py").is_file())
            self.assertTrue((bundle / "zoompilot/tls_identity.py").is_file(),
                            "the shipped runtime needs the TLS SAN verifier for DHCP rebinding")
            sender_payload = bundle / "payload" / stager.NAME
            self.assertTrue((sender_payload / "zoompilot/h264_access_unit.py").is_file())
            self.assertFalse((sender_payload / "zoompilot/ffmpeg_backend.py").exists(),
                             "the installable sender must not carry the synthetic FFmpeg backend")
            self.assertIn("zoompilot/tls_identity.py", stager.SOURCES)
            self.assertIn("zoompilot/h264_access_unit.py", stager.SOURCES)
            self.assertNotIn("zoompilot/ffmpeg_backend.py", stager.SOURCES)
            self.assertIn("zoompilot/tls_identity.py", verifier.SUPPORT_FILES)
            self.assertFalse((bundle / "scripts/rehearse_webrtc_sender_bundle.py").exists())
            collected = subprocess.run(
                [str(bundle / "install.sh"), "collect-target", manifest_sha],
                cwd=bundle, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(collected.returncode, 0, collected.stderr)
            self.assertIn('"report_kind": "diagnostic-not-install-evidence"', collected.stdout)
            self.assertIn('"v4l_device_opened_or_streamed": false', collected.stdout)
            prepared = subprocess.run(
                [str(bundle / "install.sh"), "prepare-target-evidence", manifest_sha,
                 "--reviewed-agnos-release", "20.6"],
                cwd=bundle, capture_output=True, text=True, timeout=20,
            )
            self.assertNotEqual(prepared.returncode, 0,
                                "host without target facts must not produce install evidence")
            self.assertNotIn('"evidence_scope": "inactive-placement-only"', prepared.stdout)
            activation = subprocess.run(
                [str(bundle / "install.sh"), "prepare-activation-evidence", manifest_sha,
                 "--reviewed-agnos-release", "20.6"],
                cwd=bundle, capture_output=True, text=True, timeout=20,
            )
            self.assertNotEqual(activation.returncode, 0,
                                "the shipped activation command must require its separate reviewed observation")
            self.assertEqual(activation.stdout, "")
            self.assertIn("reviewed one-session encoder observation is required", activation.stderr)
            probe = subprocess.run(
                [str(bundle / "install.sh"), "probe-encoder-once", manifest_sha,
                 "--reviewed-agnos-release", "20.6"],
                cwd=bundle, capture_output=True, text=True, timeout=20,
            )
            self.assertNotEqual(probe.returncode, 0,
                                "the shipped probe command must refuse without explicit parked/session consent")
            self.assertEqual(probe.stdout, "")
            self.assertIn("explicit parked and single-encoder-session confirmations are required", probe.stderr)
            unsupported_probe = subprocess.run(
                [str(bundle / "install.sh"), "probe-encoder-once", manifest_sha,
                 "--reviewed-agnos-release", "20.6", "--confirm-parked-synthetic-session",
                 "--confirm-no-other-encoder-session"],
                cwd=bundle, capture_output=True, text=True, timeout=20,
            )
            self.assertNotEqual(unsupported_probe.returncode, 0,
                                "the shipped probe command must reject a non-AGNOS host ABI")
            self.assertEqual(unsupported_probe.stdout, "")
            self.assertIn("one-session target probe requires Linux/aarch64", unsupported_probe.stderr)

            # Run the exact collector shipped in the extracted archive through
            # its activation CLI. Local probes and operator observation are
            # mocked as fixture evidence and must remain synthetic/rejected by
            # the production validator.
            collector_path = bundle / "scripts/collect_webrtc_target_evidence.py"
            spec = importlib.util.spec_from_file_location("bundled_target_collector", collector_path)
            bundled_collector = importlib.util.module_from_spec(spec)
            # Import the packaged file without modifying the manifest-verified tree.
            with patch.object(sys, "dont_write_bytecode", True):
                spec.loader.exec_module(bundled_collector)
            self.assertEqual(verifier.verify(bundle, manifest_sha)["source_sha"], source_sha)
            stage_root = bundle / "payload" / stager.NAME
            imports = subprocess.run(
                [sys.executable, "-I", "-B", "-c",
                 "import importlib.util, pathlib, sys; "
                 "spec=importlib.util.spec_from_file_location('target', sys.argv[1]); "
                 "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
                 "root=pathlib.Path(sys.argv[2]); native, _=m._load_native_probe_api(root); "
                 "assert pathlib.Path(native.__file__).resolve().is_relative_to(root.resolve())",
                 str(collector_path), str(stage_root)],
                cwd=bundle, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(imports.returncode, 0, imports.stderr)
            commit = "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0"
            report = {
                "report_kind": "diagnostic-not-install-evidence", "synthetic_root": True,
                "installer_fields": {
                    "architecture": {"status": "measured", "value": "aarch64"},
                    "init_system": {"status": "measured", "value": "systemd"},
                    "openpilot_root": {"status": "measured", "value": "/data/openpilot"},
                    "zoompilot_commit": {"status": "measured", "value": commit},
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
                       "python_imports": list(bundled_collector.REQUIRED_IMPORTS),
                       "data_write_rename": True,
                       "v4l2": {"driver": "msm_vidc_driver", "card": "msm_vidc_venc",
                                "input_format": "NV12", "output_format": "H264",
                                "read_only_query_succeeded": True}}
            observation = {
                "schema": bundled_collector.ENCODER_OBSERVATION_SCHEMA, "operator_reviewed": True,
                "observed_at_utc": "2026-12-06T00:00:00Z",
                "method": "parked-synthetic-frame-one-session",
                "target": {"agnos_release": "20.6", "architecture": "aarch64",
                           "openpilot_root": "/data/openpilot", "zoompilot_commit": commit,
                           "service_uid": 1000, "service_gid": 44},
                "encoder": {"driver": "msm_vidc_driver", "card": "msm_vidc_venc",
                            "input_format": "NV12", "output_format": "H264",
                            "sps_profile": "ConstrainedBaseline", "entropy": "CAVLC",
                            "one_session_output_verified": True},
            }
            evidence_args = ["--prepare-activation-evidence", "--reviewed-agnos-release", "20.6",
                             "--encoder-observation", str(base / "observed.json")]
            output = io.StringIO()
            with patch.object(bundled_collector, "collect", return_value=report), \
                    patch.object(bundled_collector, "_live_activation_probes", return_value=runtime), \
                    patch.object(bundled_collector, "read_encoder_observation", return_value=observation), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(bundled_collector.main(evidence_args), 0)
            generated = json.loads(output.getvalue())
            installer.validate_target_evidence(generated, allow_synthetic=True)
            self.assertTrue(generated["synthetic"])
            with self.assertRaisesRegex(installer.InstallError, "synthetic"):
                installer.validate_target_evidence(generated)

            output = io.StringIO()
            with patch.object(bundled_collector, "collect", return_value=report), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(bundled_collector.main(
                    ["--prepare-activation-evidence", "--reviewed-agnos-release", "20.6"]), 1)
            self.assertEqual(output.getvalue(), "")

            invalid = {**observation, "encoder": {**observation["encoder"],
                                                   "one_session_output_verified": False}}
            output = io.StringIO()
            with patch.object(bundled_collector, "collect", return_value=report), \
                    patch.object(bundled_collector, "_live_activation_probes", return_value=runtime), \
                    patch.object(bundled_collector, "read_encoder_observation", return_value=invalid), \
                    contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(bundled_collector.main(evidence_args), 1)
            self.assertEqual(output.getvalue(), "")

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
            self.assertEqual(report["placement_evidence_to_full_parked_run"], "pass")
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
