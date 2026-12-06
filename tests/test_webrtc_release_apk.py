import tempfile
import unittest
import zipfile
from pathlib import Path

from scripts.package import ROOT, versioned_descriptor
from scripts.verify_webrtc_release_apk import ACTIVITY, PACKAGE, assert_badging, assert_payload, assert_signer, release_version
from scripts.stage_webrtc_product_candidate import PRODUCT_VERSION, PRODUCT_VERSION_CODE

from tests.test_android_native import android_elf

CERT = "a" * 64
VERSION = PRODUCT_VERSION


def badging(package=PACKAGE, code=PRODUCT_VERSION_CODE, version=VERSION, abi="armeabi-v7a", sdk=19, activity=ACTIVITY):
    return (f"package: name='{package}' versionCode='{code}' versionName='{version}'\n"
            f"minSdkVersion:'{sdk}'\n"
            f"launchable-activity: name='{activity}' label='' icon=''\n"
            f"native-code: '{abi}'\n")


class WebRtcReleaseTests(unittest.TestCase):
    def test_known_product_identity_version_launcher_sdk_and_abi(self):
        assert_badging(badging(), VERSION, PRODUCT_VERSION_CODE, "armeabi-v7a")
        assert_badging(badging().replace("minSdkVersion", "sdkVersion"), VERSION,
                       PRODUCT_VERSION_CODE, "armeabi-v7a")

    def test_candidate_and_invalid_update_are_rejected(self):
        fixtures = [
            badging(package=PACKAGE + ".webrtccandidate"),
            badging(code=PRODUCT_VERSION_CODE - 1), badging(version="0.2.0-dev"), badging(sdk=21),
            badging(abi="x86"), badging(activity="com.nemesis.webrtc.WebRtcCandidateActivity"),
            badging() + "native-code: 'x86'\n",
        ]
        for fixture in fixtures:
            with self.subTest(fixture=fixture), self.assertRaises(ValueError):
                assert_badging(fixture, VERSION, PRODUCT_VERSION_CODE, "armeabi-v7a")
        with self.assertRaisesRegex(ValueError, "increase"):
            assert_badging(badging(code=5), VERSION, 5, "armeabi-v7a")

    def test_payload_requires_exact_maintained_receiver_and_api(self):
        native = "lib/armeabi-v7a/libcomma_receiver.so"
        retired_sdk = "lib/armeabi-v7a/libjingle_peerconnection_so.so"
        cases = [
            ([(native, android_elf())], True),
            ([(retired_sdk, android_elf())], False),
            ([(native, android_elf()), (retired_sdk, android_elf())], False),
            ([(native, android_elf()), ("lib/x86/libcomma_receiver.so", android_elf(3))], False),
            ([(native, android_elf(3))], False),
            ([(native, android_elf(api=18))], False),
        ]
        for libs, valid in cases:
            with self.subTest(libraries=[name for name, _ in libs], valid=valid):
                with tempfile.TemporaryDirectory() as tmp:
                    apk = Path(tmp) / "test.apk"
                    with zipfile.ZipFile(apk, "w") as archive:
                        archive.writestr("classes.dex", b"dex")
                        archive.writestr("AndroidManifest.xml", b"manifest")
                        for name, data in libs:
                            archive.writestr(name, data)
                    if valid:
                        assert_payload(apk, "armeabi-v7a")
                    else:
                        with self.assertRaises(ValueError):
                            assert_payload(apk, "armeabi-v7a")

    def test_update_requires_single_pinned_signer_and_api19_v1_signature(self):
        valid = f"Verified using v1 scheme (JAR signing): true\nSigner #1 certificate SHA-256 digest: {CERT}\n"
        assert_signer(valid, CERT)
        for signature in (valid.replace(CERT, "b" * 64),
                          valid.replace("true", "false"),
                          valid + f"Signer #2 certificate SHA-256 digest: {CERT}\n"):
            with self.assertRaises(ValueError):
                assert_signer(signature, CERT)

    def test_nemesis_version_only_changes_version_field(self):
        d = (ROOT / "nemesis/NEMESIS.data").read_bytes()
        self.assertEqual(release_version(VERSION), "0.2.0.2")
        self.assertEqual(release_version("0.2.0"), "0.2.0.999")
        changed = versioned_descriptor(d, release_version(VERSION))
        self.assertEqual(changed, d.replace(b"package-version=0.2.0.0", b"package-version=0.2.0.2"))
        self.assertEqual(versioned_descriptor(d, None), d)
        for bad in ("0.2.0-dev", "0.2.0-preview.999"):
            with self.assertRaises(ValueError):
                release_version(bad)
        with self.assertRaises(ValueError):
            versioned_descriptor(d, "0.2-foo")
