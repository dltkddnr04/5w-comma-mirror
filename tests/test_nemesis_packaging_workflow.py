from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = (
    ROOT / ".github/workflows/webrtc-candidate.yml",
    ROOT / ".github/workflows/webrtc-jni-validation.yml",
)


class NemesisPackagingWorkflowTests(unittest.TestCase):
    def test_host_acceptance_runs_synthetic_packaging_without_release_evidence(self):
        workflow = WORKFLOWS[1].read_text(encoding="utf-8")
        step = "- name: Offline synthetic NEMESIS packaging rehearsal\n        run: python3 -m unittest tests.test_nemesis_packaging_rehearsal -v"
        self.assertEqual(workflow.count(step), 1)
        self.assertIn("host-acceptance:", workflow)
        self.assertLess(workflow.index("host-acceptance:"), workflow.index(step))
        self.assertIn("name: Linux source lifecycle and decoded three-feed fixture", workflow)
        candidate = WORKFLOWS[0].read_text(encoding="utf-8")
        self.assertIn("python3 -m unittest discover -s tests -v", candidate)

    def test_pr_and_manual_candidate_workflows_are_read_only_and_never_sign_or_publish(self):
        candidate, jni = (path.read_text(encoding="utf-8") for path in WORKFLOWS)
        for workflow in (candidate, jni):
            self.assertRegex(workflow, r"(?m)^permissions:\n  contents: read\s*$")
            self.assertNotRegex(workflow, r"\$\{\{\s*secrets\.")
            self.assertNotRegex(workflow, r"(?im)^\s*(?:gh release|git push|git tag|apksigner sign)\b")
            self.assertNotRegex(workflow, r"(?im)^\s*uses:\s*softprops/action-gh-release")
            self.assertNotIn("pull_request_target:", workflow)

        # The candidate build is gated to trusted main pushes or an explicit
        # manual request; PR jobs run only read-only checks and upload no release.
        self.assertIn("if: (github.event_name == 'push' && github.ref == 'refs/heads/main') || (github.event_name == 'workflow_dispatch' && inputs.build_native)", candidate)
        self.assertIn("pull_request:", candidate)
        self.assertNotIn("apksigner sign", candidate)
        self.assertNotIn("production signer", candidate.lower())
        self.assertNotIn("scripts/sign_webrtc_release.sh", jni)
        self.assertNotIn("scripts/preflight_webrtc_manager_package.py", jni)
        self.assertNotIn("scripts/check_webrtc_release_evidence.py", jni)

    def test_signed_legacy_workflow_signing_is_separate_and_branch_guarded(self):
        legacy = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
        self.assertIn("if: github.event_name == 'pull_request'", legacy)
        self.assertIn("if: github.event_name != 'pull_request' && github.ref == 'refs/heads/next-multiview'", legacy)
        self.assertRegex(legacy, r"(?m)^\s+env:\n\s+ANDROID_SIGNING_KEYSTORE_BASE64: \$\{\{ secrets\.ANDROID_SIGNING_KEYSTORE_BASE64 \}\}")
        signing_start = legacy.index("- name: Sign, verify, and package APK")
        signing_job = legacy.rfind("build:", 0, signing_start)
        safe_job = legacy.rfind("safe_checks:", 0, signing_start)
        self.assertGreater(signing_job, safe_job)
        self.assertIn("contents: read", legacy)


if __name__ == "__main__":
    unittest.main()
