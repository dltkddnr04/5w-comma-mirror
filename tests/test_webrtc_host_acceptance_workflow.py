"""CI gate contract for host lifecycle and real synthetic H.264 pixel acceptance."""

import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import webrtc_host_acceptance as acceptance


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/webrtc-jni-validation.yml"
HARNESS = ROOT / "scripts/webrtc_host_acceptance.py"


def job_block(text, name):
    start = re.search(rf"(?m)^  {re.escape(name)}:\s*$", text)
    if start is None:
        raise AssertionError(f"workflow job {name!r} is missing")
    next_job = re.search(r"(?m)^  [A-Za-z0-9_-]+:\s*$", text[start.end():])
    end = start.end() + next_job.start() if next_job else len(text)
    return text[start.start():end]


class HostAcceptanceWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.workflow = WORKFLOW.read_text(encoding="utf-8")
        cls.host_job = job_block(cls.workflow, "host-acceptance")
        cls.product_ui = job_block(cls.workflow, "product-ui-smoke")
        cls.candidate = job_block(cls.workflow, "product-candidate")

    def test_host_gate_runs_linux_lifecycle_and_six_profile_pixel_fixture(self):
        self.assertIn("runs-on: ubuntu-24.04", self.host_job)
        self.assertIn("scripts/webrtc_host_acceptance.py run", self.host_job)
        self.assertIn("android-19/android.jar", self.host_job)
        self.assertIn("libx264", self.host_job)
        self.assertIn("HOST_ACCEPTANCE_EVIDENCE_PASS", self.host_job)
        harness = HARNESS.read_text(encoding="utf-8")
        self.assertIn("android/webrtc-product/run-host.sh", harness)
        self.assertIn("ProductPaneGeometryTest: PASS", harness)
        self.assertIn("android.product-ui-smoke.test_simultaneous_fixture", harness)
        self.assertIn("libx264", harness)
        self.assertIn("skip", harness.lower())
        self.assertIn("THREE_FEED_H264_PIXELS_PASS", harness)
        self.assertIn("HOST_LIFECYCLE_PASS", harness)

    def test_missing_or_skipped_checks_cannot_create_acceptance_evidence(self):
        harness = HARNESS.read_text(encoding="utf-8")
        self.assertRegex(harness, r"(?i)libx264.{0,160}(?:required|missing|available|found)")
        self.assertIn('"skipped=" in output', harness)
        self.assertIn("require_marker=True", harness)
        with patch.object(acceptance.shutil, "which", return_value=None):
            with self.assertRaisesRegex(ValueError, "ffmpeg is required"):
                acceptance.check_ffmpeg()
        with self.assertRaisesRegex(ValueError, "without skips"):
            acceptance.require_tests_ran("Ran 1 test in 0.01s\nOK (skipped=1)\n")
        with self.assertRaisesRegex(ValueError, "success marker is missing"):
            acceptance.require_tests_ran("Ran 1 test in 0.01s\nOK\n", require_marker=True)

    def test_candidate_waits_for_downloaded_verified_host_evidence_before_build(self):
        self.assertRegex(self.candidate,
                         r"(?s)needs:\s*\[\s*diagnostic\s*,\s*host-acceptance\s*\]")
        self.assertIn("actions/download-artifact@", self.candidate)
        self.assertIn("comma-host-acceptance-evidence", self.candidate)
        verify = self.candidate.index("scripts/webrtc_host_acceptance.py verify")
        build = self.candidate.index("scripts/build_webrtc_product_candidate.sh")
        self.assertLess(verify, build)
        self.assertIn("host-acceptance.json", self.candidate)

    def test_product_ui_smoke_is_manual_and_does_not_gate_candidate(self):
        self.assertIn("group: webrtc-jni-validation-${{ github.event_name }}-${{ github.ref }}",
                      self.workflow)
        self.assertIn("run_api19_product_ui_smoke", self.workflow)
        self.assertRegex(self.workflow,
                         r"(?s)run_api19_product_ui_smoke:.*?default:\s*false.*?type:\s*boolean")
        self.assertIn("if: github.event_name == 'workflow_dispatch' && inputs.run_api19_product_ui_smoke == true",
                      self.product_ui)
        self.assertIn("needs: [diagnostic]", self.product_ui)
        self.assertIn("system-images;android-19;default;x86", self.product_ui)
        self.assertIn("android/product-ui-smoke/build-android.sh", self.product_ui)
        lifecycle = self.product_ui.split("- name: Run product UI smoke in one disposable API 19 emulator lifecycle", 1)[1]
        lifecycle = lifecycle.split("\n      - ", 1)[0]
        self.assertEqual(lifecycle.count("android/product-ui-smoke/run-android.py"), 2)
        self.assertIn("--simultaneous-thumbnails", lifecycle)
        self.assertIn("emulator -accel-check", lifecycle)
        self.assertIn("-accel on", lifecycle)
        self.assertIn("/dev/kvm", lifecycle)
        self.assertIn("if [[ ! -c /dev/kvm ]]", lifecycle)
        self.assertIn("API19_X86_SMOKE_BLOCKED: /dev/kvm device is absent", lifecycle)
        self.assertLess(lifecycle.index("if [[ ! -c /dev/kvm ]]"), lifecycle.index("sudo usermod"))
        self.assertIn('GROUP="kvm", MODE="0660"', lifecycle)
        self.assertNotIn('OPTIONS+="static_node', lifecycle)
        self.assertIn("emulator/emulator platform-tools/adb cmdline-tools/22.0/bin/avdmanager", lifecycle)
        self.assertIn('COMMA_API19_WORKFLOW_PATH="$ANDROID_SDK_ROOT/emulator:', lifecycle)
        self.assertIn('PATH="${COMMA_API19_WORKFLOW_PATH:?}" exec /usr/bin/bash -s', lifecycle)
        self.assertIn("runner still lacks read/write access after kvm-group setup", lifecycle)
        self.assertNotIn("-accel off", lifecycle)
        self.assertIn("API19_X86_SMOKE_BLOCKED: android-19;default;x86 system image is not installed", lifecycle)
        self.assertIn("trap cleanup EXIT", lifecycle)
        runner = (ROOT / "android/product-ui-smoke/run-android.py").read_text(encoding="utf-8")
        instrumentation = (ROOT / "android/product-ui-smoke/ProductUiInstrumentation.java").read_text(
            encoding="utf-8")
        guest_fixture = (ROOT / "android/receiver-surface/lan_guest_fixture.py").read_text(
            encoding="utf-8")
        self.assertIn('markers = {"INSTRUMENTATION_CODE: -1"}', guest_fixture)
        self.assertIn('markers.add("ANDROID_PRODUCT_UI_THREE_FEEDS_PASS")', guest_fixture)
        self.assertIn('markers.add("ANDROID_PRODUCT_UI_SIMULTANEOUS_THREE_SURFACES_PASS")', guest_fixture)
        self.assertIn("run(args, stage, product_ui=True, three_feeds=True", runner)
        self.assertIn("authenticated recovery", instrumentation)
        self.assertIn("focus change to Wide feed", instrumentation)
        self.assertIn("focus change to Narrow feed", instrumentation)
        self.assertNotIn("product-ui-smoke", self.candidate.split("needs:", 1)[1].splitlines()[0])
        self.assertNotIn("continue-on-error: true", self.product_ui)

    def test_untrusted_workflow_remains_read_only_and_has_no_publish_or_signing(self):
        self.assertIn("permissions:\n  contents: read", self.workflow)
        self.assertNotRegex(self.workflow, r"\$\{\{\s*secrets\.")
        self.assertNotRegex(self.workflow, r"(?im)^\s*(?:gh release|git push|git tag|apksigner sign)\b")
        self.assertNotIn("continue-on-error: true", self.host_job)
        self.assertNotIn("|| true", self.host_job)
        self.assertIn("if-no-files-found: error", self.host_job)

    def test_evidence_verifier_rejects_missing_markers(self):
        with tempfile.TemporaryDirectory(prefix="comma-host-evidence-test-") as directory:
            evidence = Path(directory) / "host-acceptance.json"
            evidence.write_text(json.dumps({}), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(HARNESS), "verify", "--evidence", str(evidence)],
                capture_output=True, text=True, timeout=10,
            )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
