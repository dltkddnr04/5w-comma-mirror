import struct
import hashlib
import io
from pathlib import Path
import tempfile
import unittest
import zipfile

from scripts.check_webrtc_aar import check, native_api


def android_elf(machine=40, api=19):
    elf = bytearray(112)
    elf[:7] = b"\x7fELF\x01\x01\x01"
    struct.pack_into("<HH", elf, 16, 3, machine)
    struct.pack_into("<I", elf, 32, 52)
    struct.pack_into("<HH", elf, 46, 40, 1)
    struct.pack_into("<I", elf, 56, 7)
    elf.extend(bytes(4))
    struct.pack_into("<II", elf, 68, 92, 24)
    struct.pack_into("<III", elf, 92, 8, 4, 1)
    elf[104:112] = b"Android\0"
    struct.pack_into("<I", elf, 112, api)
    return bytes(elf)


class NativeCandidateTests(unittest.TestCase):
    def test_native_note_matches_abi_and_api(self):
        self.assertEqual(native_api(android_elf(), "armeabi-v7a"), 19)
        self.assertEqual(native_api(android_elf(3, 16), "x86"), 16)

    def test_wrong_arch_api_and_truncation_are_rejected(self):
        for image, abi in ((android_elf(), "x86"),
                           (android_elf(api=21), "armeabi-v7a"),
                           (android_elf()[:-1], "armeabi-v7a")):
            with self.subTest(abi=abi), self.assertRaises(ValueError):
                native_api(image, abi)

    def test_full_aar_manifest_and_digest_gate(self):
        jar = io.BytesIO()
        with zipfile.ZipFile(jar, "w") as archive:
            for name in ("PeerConnection", "PeerConnectionFactory", "HardwareVideoDecoderFactory",
                         "SurfaceViewRenderer"):
                archive.writestr(f"org/webrtc/{name}.class", b"fixture")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            aar = root / "lib.aar"
            for sdk in (16, 21):
                with zipfile.ZipFile(aar, "w") as archive:
                    archive.writestr("AndroidManifest.xml",
                                     '<manifest xmlns:android="http://schemas.android.com/apk/res/android">'
                                     f'<uses-sdk android:minSdkVersion="{sdk}" /></manifest>')
                    archive.writestr("classes.jar", jar.getvalue())
                    archive.writestr("jni/armeabi-v7a/libjingle_peerconnection_so.so", android_elf())
                digest = hashlib.sha256(aar.read_bytes()).hexdigest()
                with self.assertRaisesRegex(ValueError, "SHA-256 differs"):
                    check(aar, "0" * 64, "armeabi-v7a", root)
                if sdk == 16:
                    check(aar, digest, "armeabi-v7a", root)
                    self.assertTrue((root / "lib/armeabi-v7a/libjingle_peerconnection_so.so").is_file())
                else:
                    with self.assertRaisesRegex(ValueError, "minSdk"):
                        check(aar, digest, "armeabi-v7a", root)
