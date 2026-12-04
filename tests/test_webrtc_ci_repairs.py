from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
JNI_WORKFLOW = ROOT / ".github/workflows/webrtc-jni-validation.yml"
RELEASE_WORKFLOW = ROOT / ".github/workflows/webrtc-candidate.yml"


class WebRtcCiRepairTests(unittest.TestCase):
    def test_android_sdk_setup_precedes_all_sdk_consumers_and_is_pinned(self):
        workflow = JNI_WORKFLOW.read_text(encoding="utf-8")
        setup = "android-actions/setup-android@be39fa834029ff78f1a44aa3bb0819b8fc2bd8fd"
        self.assertEqual(workflow.count(setup), 3)
        self.assertEqual(workflow.count("          packages: 'platforms;android-35 build-tools;35.0.0"), 3)
        self.assertIn("build-tools;35.0.0 ndk;25.2.9519653'", workflow)
        for job_name in ("diagnostic", "host-acceptance", "product-candidate"):
            start = workflow.index(f"  {job_name}:")
            end_match = re.search(r"(?m)^  [a-z][a-z-]+:", workflow[start + 1:])
            end = start + 1 + end_match.start() if end_match else len(workflow)
            block = workflow[start:end]
            if "sdkmanager" in block or "apkanalyzer" in block:
                self.assertIn(setup, block)
                self.assertIn("packages:", block)
        self.assertIn("ndk;25.2.9519653", workflow)
        self.assertIn('--apkanalyzer "$(command -v apkanalyzer)"', workflow)

    def test_api19_compile_jar_is_from_versioned_aosp_and_sha256_pinned(self):
        workflow = JNI_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("platform/prebuilts/sdk/+/refs/tags/android-14.0.0_r1/19/public/android.jar?format=TEXT", workflow)
        self.assertIn("4032a201eeb1d0430c7d9f1075151dd280427de5ca9e36f734f464ab605cb690", workflow)
        self.assertIn("base64 --decode", workflow)
        self.assertNotIn("platform-19_r04.zip", workflow)

    def test_lan_smoke_uses_only_root_owned_network_namespace(self):
        smoke = (ROOT / "webrtc/lan-smoke.sh").read_text(encoding="utf-8")
        self.assertIn("unshare --net", smoke)
        self.assertIn("sudo --preserve-env=COMMA_LAN_SMOKE_DIR -n unshare --net", smoke)
        self.assertNotIn("--user", smoke)
        self.assertIn('setpriv --reuid="$1" --regid="$2" --clear-groups --no-new-privs', smoke)
        release = RELEASE_WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("run: bash lan-smoke.sh", release)
        self.assertNotIn("continue-on-error: true", release)

    def test_legacy_jpeg_and_secure_product_discovery_have_separate_contracts(self):
        discovery = (ROOT / "android/app/src/main/java/com/nemesis/viewer/Discovery.java").read_text(encoding="utf-8")
        legacy_app = (ROOT / "android/app/src/main/java/com/nemesis/viewer/MainActivity.java").read_text(encoding="utf-8")
        product = (ROOT / "android/webrtc-product/java/com/nemesis/viewer/diagnostic/ProductViewerActivity.java").read_text(encoding="utf-8")
        self.assertIn("LEGACY_HTTP_PORT = 8765", discovery)
        self.assertIn("discoverLegacy()", discovery)
        self.assertEqual(legacy_app.count("Discovery.discoverLegacy()"), 2)
        self.assertNotIn("Discovery.discover()", legacy_app)
        self.assertIn("Discovery.discover()", product)


if __name__ == "__main__":
    unittest.main()
