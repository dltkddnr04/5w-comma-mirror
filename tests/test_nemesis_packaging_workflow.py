import re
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

    def test_ci_workflows_are_read_only_and_never_sign_or_publish(self):
        transport, jni = (path.read_text(encoding="utf-8") for path in WORKFLOWS)
        for workflow in (transport, jni):
            self.assertRegex(workflow, r"(?m)^permissions:\n  contents: read\s*$")
            self.assertNotRegex(workflow, r"\$\{\{\s*secrets\.")
            self.assertNotRegex(workflow, r"(?im)^\s*(?:gh release|git push|git tag|apksigner sign)\b")
            self.assertNotRegex(workflow, r"(?im)^\s*uses:\s*softprops/action-gh-release")
            self.assertNotIn("pull_request_target:", workflow)

        # Transport checks run read-only. Maintained unsigned candidates are
        # built separately in the JNI workflow; neither path can publish.
        self.assertIn("pull_request:", transport)
        self.assertNotIn("  candidate:", transport)
        self.assertIn("product-candidate:", jni)
        self.assertIn("pull_request:", jni)
        self.assertNotIn("apksigner sign", transport + jni)
        self.assertNotIn("production signer", (transport + jni).lower())
        self.assertNotIn("scripts/sign_webrtc_release.sh", jni)
        self.assertNotIn("scripts/preflight_webrtc_manager_package.py", jni)
        self.assertNotIn("scripts/check_webrtc_release_evidence.py", jni)

    def test_legacy_jpeg_build_and_signing_workflow_is_removed(self):
        self.assertFalse((ROOT / ".github/workflows/build.yml").exists())
        candidate = WORKFLOWS[0].read_text(encoding="utf-8")
        self.assertNotIn("Pillow", candidate)
        self.assertNotIn("build_preview_apk.sh", candidate)
        signed = (ROOT / ".github/workflows/webrtc-signed-candidate.yml").read_text(encoding="utf-8")
        self.assertIn("scripts/sign_webrtc_release.sh", signed)

    def test_protected_candidate_artifact_does_not_claim_an_hmg_launcher_module(self):
        signed = (ROOT / ".github/workflows/webrtc-signed-candidate.yml").read_text(encoding="utf-8")
        dispatch = signed.split("permissions:", 1)[0]
        self.assertIn("source_run_id:", dispatch)
        self.assertIn("abi:", dispatch)
        self.assertRegex(dispatch, r"(?s)include_hmgapi_launcher:.*?default: false.*?type: boolean")
        self.assertNotIn("hmgapi_artifact_id:", dispatch.lower())
        self.assertNotIn("hmgapi_module_sha256:", dispatch.lower())
        self.assertNotIn("hmgapi_url:", dispatch.lower())
        marker = "name: webrtc-signed-parked-test-api19-${{ inputs.abi }}"
        self.assertEqual(signed.count(marker), 1)
        upload_start = signed.index(marker)
        upload_end = signed.index("  launcher_attachments:", upload_start)
        upload = signed[upload_start:upload_end]
        uploaded_paths = re.findall(
            r"comma-signed-parked-test/([A-Za-z0-9._-]+)", upload
        )
        self.assertEqual(set(uploaded_paths), {
            "CommaMirror.apk", "comma.mirror.zip", "comma.mirror-usb.zip", "SHA256SUMS",
        })
        self.assertNotIn("hmgapi-", upload)
        self.assertNotIn("COMMA_MIRROR_SIGNED_HMGAPI_MOD", signed)
        self.assertNotIn("COMMA_MIRROR_HMGAPI_AUTHOR_UUID", signed)
        assembly = (ROOT / "docs/webrtc-prerelease-assembly.md").read_text(encoding="utf-8")
        self.assertIn("hmgapi_launcher.status=not-included", assembly)

    def test_no_launcher_default_has_no_trusted_artifact_intake(self):
        signed = (ROOT / ".github/workflows/webrtc-signed-candidate.yml").read_text(encoding="utf-8")
        self.assertIn("HMGAPI_SIGNED_MOD_ARTIFACT_ID", signed)
        self.assertIn("HMGAPI_SIGNED_MOD_SHA256", signed)
        self.assertIn("inputs.include_hmgapi_launcher == true", signed)
        self.assertIn("needs.sign.result == 'success'", signed)
        self.assertIn("comma-signed-parked-test/CommaMirror.apk", signed)
        self.assertIn("comma-signed-parked-test/comma.mirror.zip", signed)
        readme = (ROOT / "launcher/README.md").read_text(encoding="utf-8")
        self.assertIn("No current repository workflow produces the required HMG 0.1.2 source", readme)
        self.assertIn("cannot accept a module file", readme)
        self.assertIn("workflow-dispatch", readme)


if __name__ == "__main__":
    unittest.main()
