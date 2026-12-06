import unittest
from pathlib import Path
import tempfile
from unittest.mock import patch
import sys

from scripts.package import APK_PATH, PACKAGE_PATH, ROOT, build_zip, verify
from launcher.package import MOD_DIR, MOD_FILES, PACKAGE_FILES, SIGNATURE_FILES, verify_wrappers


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

    def test_hmgapi_artifacts_are_included_only_after_mod_wrapper_validation(self):
        signed = build_zip({**{name: (MOD_DIR / name).read_bytes() for name in MOD_FILES},
                            **{name: b"synthetic signature fixture" for name in SIGNATURE_FILES}})
        manager = build_zip({**{name: b"fixture" for name in PACKAGE_FILES},
                             "mod/id": b"comma-mirror\n", "mod/package.zip": signed,
                             "NEMESIS.data": (b"[nemesis]\nid=hmgapi.comma-mirror\ntype=application\n"
                                              b"[app.0]\nkind=sh\npath=bin/open.sh\n")})
        usb = build_zip({"NEMESIS.data": b"[nemesis]\ntype=install\npath=packages/hmgapi.comma-mirror.zip\n",
                         "README.txt": b"fixture", "packages/hmgapi.comma-mirror.zip": manager})

        def fake_builder(sdk_archive, signed_mod, out, author_uuid):
            out.mkdir()
            (out / "comma-mirror-0.1.1.zip").write_bytes(signed)
            (out / "comma-mirror-0.1.1-nemesis-package.zip").write_bytes(manager)
            (out / "comma-mirror-0.1.1-nemesis.zip").write_bytes(usb)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            apk = root / "candidate.apk"
            apk.write_bytes(self.apk)
            out = root / "out"
            arguments = ["scripts/package.py", str(apk), "--out", str(out),
                         "--signed-launcher-mod", "signed.zip",
                         "--hmgapi-sdk-archive", "hmgapi-sdk.zip",
                         "--hmgapi-author-uuid", "11111111-1111-8111-8111-111111111111"]
            with patch("scripts.package.build_launcher_package", side_effect=fake_builder), \
                    patch.object(sys, "argv", arguments):
                from scripts.package import main
                main()
            files = {path.name: path.read_bytes() for path in out.iterdir() if path.is_file()}
        self.assertEqual(set(files), {
            "CommaMirror.apk", "comma.mirror.zip", "comma.mirror-usb.zip", "SHA256SUMS",
            "hmgapi-comma-mirror-0.1.1.zip",
            "hmgapi-comma-mirror-0.1.1-nemesis-package.zip",
            "hmgapi-comma-mirror-0.1.1-nemesis.zip",
        })
        verify_wrappers(signed, manager, usb)
        sums = files["SHA256SUMS"].decode("ascii").splitlines()
        self.assertEqual({line.split("  ", 1)[1] for line in sums}, set(files) - {"SHA256SUMS"})

    def test_launcher_signature_failure_leaves_no_partial_apk_bundle(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            apk = root / "candidate.apk"
            apk.write_bytes(self.apk)
            out = root / "out"
            arguments = ["scripts/package.py", str(apk), "--out", str(out),
                         "--signed-launcher-mod", "signed.zip",
                         "--hmgapi-sdk-archive", "hmgapi-sdk.zip",
                         "--hmgapi-author-uuid", "11111111-1111-8111-8111-111111111111"]
            from subprocess import CalledProcessError
            with patch("scripts.package.build_launcher_package",
                       side_effect=CalledProcessError(1, "Signing.verify")), \
                    patch.object(sys, "argv", arguments):
                from scripts.package import main
                with self.assertRaises(CalledProcessError):
                    main()
            self.assertFalse(out.exists())
