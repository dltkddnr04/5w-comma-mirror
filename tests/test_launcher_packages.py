import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import zipfile

from launcher.package import (
    MOD_DIR, MOD_FILES, PACKAGE_FILES, SDK_MEMBERS, SIGNATURE_FILES, extract_sdk,
    package, signed_entries, verify_wrappers,
)


def zipped(files):
    f = io.BytesIO()
    with zipfile.ZipFile(f, "w") as archive:
        for name, blob in files.items():
            archive.writestr(name, blob)
    return f.getvalue()


def synthetic_signed(**changes):
    return zipped({**{name: (MOD_DIR / name).read_bytes() for name in MOD_FILES},
                   **{name: b"not a real signature" for name in SIGNATURE_FILES}, **changes})


def wrappers(signed):
    manager = zipped({**{name: b"upstream fixture" for name in PACKAGE_FILES},
                      "mod/id": b"comma-mirror\n", "mod/package.zip": signed,
                      "NEMESIS.data": (b"[nemesis]\nid=hmgapi.comma-mirror\ntype=application\n"
                                       b"[app.0]\nkind=sh\npath=bin/open.sh\n")})
    usb = zipped({"NEMESIS.data": (b"[nemesis]\ntype=install\n"
                                   b"path=packages/hmgapi.comma-mirror.zip\n"),
                  "README.txt": b"USB fixture", "packages/hmgapi.comma-mirror.zip": manager})
    return manager, usb


class LauncherPackageTest(unittest.TestCase):
    def test_source_comparison_and_no_apk_or_policy_files(self):
        self.assertEqual(set(signed_entries(synthetic_signed())), MOD_FILES | SIGNATURE_FILES)
        with self.assertRaisesRegex(ValueError, "differs"):
            signed_entries(synthetic_signed(**{"mod.json": b"{}"}))
        with self.assertRaisesRegex(ValueError, "unexpected"):
            signed_entries(synthetic_signed(**{"app/CommaMirror.apk": b"apk"}))

    def test_wrappers_bind_exact_tile_and_package(self):
        signed = synthetic_signed()
        manager, usb = wrappers(signed)
        verify_wrappers(signed, manager, usb)
        with self.assertRaisesRegex(ValueError, "exact tile"):
            verify_wrappers(b"changed", manager, usb)
        with self.assertRaisesRegex(ValueError, "exact NEMESIS"):
            verify_wrappers(signed, manager, wrappers(b"changed")[1])

    def test_build_is_blocked_if_sdk_rejects_signer(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            source = path / "signed.zip"
            source.write_bytes(synthetic_signed())
            from subprocess import CalledProcessError
            with (patch("launcher.package.extract_sdk"),
                  patch("launcher.package.subprocess.run",
                        side_effect=CalledProcessError(1, "verify")) as run):
                with self.assertRaises(CalledProcessError):
                    package(path, source, path / "out", "11111111-1111-8111-8111-111111111111")
                self.assertEqual(run.call_count, 1)
                self.assertIn("verify", run.call_args.args[0])
                self.assertFalse((path / "out").exists())

    def test_package_rejects_unverified_archive_before_running_sdk(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            source = path / "signed.zip"
            source.write_bytes(synthetic_signed())
            sdk = path / "wrong-sdk.zip"
            sdk.write_bytes(zipped({"VERSION": b"1.1.0\n", "bin/mknemesismod.sh": b"invalid"}))
            with patch("launcher.package.subprocess.run") as run:
                with self.assertRaisesRegex(ValueError, "SDK archive SHA-256"):
                    package(sdk, source, path / "out", "11111111-1111-8111-8111-111111111111")
                run.assert_not_called()
                self.assertFalse((path / "out").exists())

    def test_sdk_extracts_only_dependencies_after_exact_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            members = {name: b"fixture" for name in SDK_MEMBERS}
            members["VERSION"] = b"1.1.0\n"
            members["bin/other-program"] = b"not required"
            data = zipped(members)
            archive = path / "test-fixture.zip"
            archive.write_bytes(data)
            with patch("launcher.package.SDK_SHA256", hashlib.sha256(data).hexdigest()):
                extract_sdk(archive, path / "sdk")
                self.assertTrue((path / "sdk/bin/nemesis-meta.py").stat().st_mode & 0o100)
                self.assertFalse((path / "sdk/bin/other-program").exists())


if __name__ == "__main__":
    unittest.main()
