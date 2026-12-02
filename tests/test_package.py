import unittest

from scripts.package import APK_PATH, PACKAGE_PATH, ROOT, build_zip, verify


class PackageTest(unittest.TestCase):
    def setUp(self):
        self.apk = build_zip({"AndroidManifest.xml": b"fixture", "classes.dex": b"fixture"})
        self.descriptor = (ROOT / "nemesis/NEMESIS.data").read_bytes()
        self.usb_descriptor = (ROOT / "nemesis/USB.data").read_bytes()

    def package(self, apk):
        return build_zip({"NEMESIS.data": self.descriptor, APK_PATH: apk})

    def usb(self, package):
        return build_zip({"NEMESIS.data": self.usb_descriptor, PACKAGE_PATH: package})

    def test_archive_round_trip(self):
        package = self.package(self.apk)
        verify(self.apk, package, self.usb(package))

    def test_different_apk_is_rejected(self):
        package = self.package(b"wrong")
        with self.assertRaisesRegex(ValueError, "APK differs"):
            verify(self.apk, package, self.usb(package))

    def test_different_nested_package_is_rejected(self):
        package = self.package(self.apk)
        with self.assertRaisesRegex(ValueError, "USB package differs"):
            verify(self.apk, package, self.usb(b"wrong"))
