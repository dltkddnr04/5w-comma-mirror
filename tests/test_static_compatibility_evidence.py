import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts import static_compatibility_evidence as evidence


def synthetic_manifest():
    comma = {
        "agnos_release": "20.6", "architecture": "aarch64", "init_system": "systemd",
        "service_account": "comma", "openpilot_root": "/data/openpilot",
        "python_executable": "/usr/local/venv/bin/python", "encoder_backend": "msm-v4l2-helper",
        "encoder_device_path": "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1",
        "encoder_driver": "msm_vidc_driver", "encoder_card": "msm_vidc_venc",
        "encoder_input_format": "NV12", "encoder_output_format": "H264",
        "encoder_requested_profile": "ConstrainedBaseline", "encoder_requested_entropy": "CAVLC",
        "encoder_available": True, "encoder_service_access": True, "encoder_max_sessions": 1,
    }
    return {
        "schema_version": 1,
        "synthetic": True,
        "expected": {
            "gen5w": {"android_api_min": 19, "abi_candidates": ["armeabi-v7a", "x86"]},
            "comma4": dict(comma),
        },
        "observed": {
            "gen5w": {"android_api": 19, "abi": "armeabi-v7a"},
            "comma4": dict(comma),
        },
    }


class StaticCompatibilityEvidenceTests(unittest.TestCase):
    def test_complete_matching_synthetic_sample_is_never_release_grade(self):
        report = evidence.evaluate(synthetic_manifest())
        self.assertEqual(report["result"], "synthetic-only")
        self.assertFalse(report["release_grade"])
        self.assertTrue(all(row["status"] == "match" for row in report["checks"]))

    def test_missing_metadata_is_reported_as_incomplete(self):
        manifest = synthetic_manifest()
        del manifest["observed"]["comma4"]["python_executable"]
        report = evidence.evaluate(manifest)
        self.assertEqual(report["result"], "incomplete")
        row = next(row for row in report["checks"] if row["item"] == "comma4 python_executable")
        self.assertEqual(row["status"], "missing")

    def test_conflicting_metadata_is_incompatible(self):
        manifest = synthetic_manifest()
        manifest["observed"]["comma4"]["init_system"] = "upstart"
        report = evidence.evaluate(manifest)
        self.assertEqual(report["result"], "incompatible")
        row = next(row for row in report["checks"] if row["item"] == "comma4 init_system")
        self.assertEqual(row["status"], "incompatible")

    def test_old_ffmpeg_or_wrong_device_format_profile_is_rejected(self):
        for field, value in (
            ("encoder_backend", "h264_v4l2m2m"),
            ("encoder_device_path", "/dev/video33"),
            ("encoder_input_format", "RGBA"),
            ("encoder_output_format", "MJPEG"),
            ("encoder_requested_profile", "High"),
            ("encoder_requested_entropy", "CABAC"),
        ):
            with self.subTest(field=field):
                manifest = synthetic_manifest()
                manifest["observed"]["comma4"][field] = value
                with self.assertRaisesRegex(ValueError, "incompatible|reviewed MSM VIDC"):
                    evidence.evaluate(manifest)

    def test_rejects_unknown_or_sensitive_fields_and_malformed_types(self):
        manifest = synthetic_manifest()
        manifest["observed"]["comma4"]["viewer_token"] = "not-printed"
        with self.assertRaisesRegex(ValueError, "unsupported fields"):
            evidence.evaluate(manifest)
        manifest = synthetic_manifest()
        manifest["observed"]["gen5w"]["android_api"] = "19"
        with self.assertRaisesRegex(ValueError, "positive integer"):
            evidence.evaluate(manifest)

    def test_matching_non_synthetic_export_still_does_not_claim_compatibility(self):
        manifest = synthetic_manifest()
        manifest["synthetic"] = False
        report = evidence.evaluate(manifest)
        self.assertEqual(report["result"], "matches-input; hardware compatibility unverified")
        self.assertFalse(report["release_grade"])

    def test_cli_reads_existing_file_and_rejects_malformed_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "export.json"
            path.write_text(json.dumps(synthetic_manifest()), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "scripts/static_compatibility_evidence.py", str(path)],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('"result": "synthetic-only"', result.stdout)
            self.assertNotIn("/data/openpilot", result.stdout)
            path.write_text("{bad json", encoding="utf-8")
            result = subprocess.run(
                [sys.executable, "scripts/static_compatibility_evidence.py", str(path)],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=False,
            )
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("/data/openpilot", result.stderr)


if __name__ == "__main__":
    unittest.main()
