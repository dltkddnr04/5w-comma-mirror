import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import zipfile

from launcher.package import (
    MOD_DIR, MOD_FILES, PACKAGE_FILES, SIGNATURE_FILES, package, signed_entries, verify_wrappers,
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
            (path / "VERSION").write_text("1.1.0\n")
            source = path / "signed.zip"
            source.write_bytes(synthetic_signed())
            from subprocess import CalledProcessError
            with patch("launcher.package.subprocess.run", side_effect=CalledProcessError(1, "verify")) as run:
                with self.assertRaises(CalledProcessError):
                    package(path, source, path / "out", "11111111-1111-8111-8111-111111111111")
                self.assertEqual(run.call_count, 1)
                self.assertIn("verify", run.call_args.args[0])
                self.assertFalse((path / "out").exists())

    def test_package_rejects_wrong_sdk_before_work(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            (path / "VERSION").write_text("1.0.2\n")
            with self.assertRaisesRegex(ValueError, "1.1.0"):
                package(path, path / "signed.zip", path / "out", "11111111-1111-8111-8111-111111111111")


if __name__ == "__main__":
    unittest.main()
