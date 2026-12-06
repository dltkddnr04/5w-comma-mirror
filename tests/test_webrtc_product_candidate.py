from pathlib import Path
import tempfile
import unittest
import zipfile

from scripts import stage_webrtc_product_candidate as staging
from scripts import verify_webrtc_product_candidate as product


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "android/webrtc-product/AndroidManifest.xml"


class ProductCandidateTest(unittest.TestCase):
    def test_product_manifest_rejects_diagnostics_and_cleartext(self):
        product.check_manifest(MANIFEST)
        with self.assertRaises(ValueError):
            product.check_manifest(ROOT / "android/receiver-surface/AndroidManifest.xml")
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "AndroidManifest.xml"
            manifest.write_text(MANIFEST.read_text().replace('usesCleartextTraffic="false"', 'usesCleartextTraffic="true"'))
            with self.assertRaisesRegex(ValueError, "cleartext"):
                product.check_manifest(manifest)

    def test_manifest_requires_exported_main_launcher_and_agrees_with_hmg_tile(self):
        launcher = ROOT / "launcher/comma-mirror/mod.json"
        product.check_manifest(MANIFEST)
        product.check_launcher(launcher)
        for original, replacement in (
            ('android:exported="true"', 'android:exported="false"'),
            ('android.intent.action.MAIN', 'android.intent.action.VIEW'),
            ('android.intent.category.LAUNCHER', 'android.intent.category.DEFAULT'),
        ):
            with self.subTest(replacement=replacement), tempfile.TemporaryDirectory() as directory:
                manifest = Path(directory) / MANIFEST.name
                manifest.write_text(MANIFEST.read_text().replace(original, replacement))
                with self.assertRaisesRegex(ValueError, "launcher"):
                    product.check_manifest(manifest)

    def test_product_archive_rejects_fixture_code_wrong_identity_and_library_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            apk = root / "product.apk"
            library = root / "libcomma_receiver.so"
            library.write_bytes(b"fixture-native")
            badging = (
                f"package: name='io.github.dltkddnr04.commamirror' versionCode='{staging.PRODUCT_VERSION_CODE}' "
                f"versionName='{staging.PRODUCT_VERSION}'\n"
                "sdkVersion:'19'\nnative-code: 'x86'\n"
                "launchable-activity: name='com.nemesis.viewer.MainActivity'\n"
                "uses-permission: name='android.permission.INTERNET'\n"
            )
            product_class = b"Lcom/nemesis/viewer/MainActivity;"
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr("classes.dex", product_class)
                archive.writestr("lib/x86/libcomma_receiver.so", library.read_bytes())
            product.check_apk(apk, library, "x86", staging.PRODUCT_VERSION,
                              staging.PRODUCT_VERSION_CODE, badging)
            with self.assertRaisesRegex(ValueError, "app ID"):
                product.check_apk(apk, library, "x86", staging.PRODUCT_VERSION,
                                  staging.PRODUCT_VERSION_CODE,
                                  badging.replace("commamirror'", "commamirror.receiversurfacesmoke'"))
            library.write_bytes(b"wrong-library")
            with self.assertRaisesRegex(ValueError, "differs"):
                product.check_apk(apk, library, "x86", staging.PRODUCT_VERSION,
                                  staging.PRODUCT_VERSION_CODE, badging)
            with zipfile.ZipFile(apk, "w") as archive:
                archive.writestr("classes.dex", product_class + b"LanSurfaceInstrumentation")
                archive.writestr("lib/x86/libcomma_receiver.so", library.read_bytes())
            with self.assertRaisesRegex(ValueError, "diagnostic"):
                product.check_apk(apk, library, "x86", staging.PRODUCT_VERSION,
                                  staging.PRODUCT_VERSION_CODE, badging)
