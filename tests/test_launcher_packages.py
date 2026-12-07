import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import zipfile

from launcher.package import (
    AUTHOR_UUID, MOD_DIR, MOD_FILES, PACKAGE_FILES, SDK_MEMBERS, SIGNATURE_FILES, extract_sdk,
    package, signed_entries, validate_mod_manifest, verify_wrappers,
)
from scripts.package import launcher_artifacts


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
    def test_mod_build_rejects_unreviewed_api_firmware_and_component_claims(self):
        base = json.loads((MOD_DIR / "mod.json").read_text(encoding="utf-8"))
        validate_mod_manifest(json.dumps(base).encode())
        invalid = []
        changed = dict(base, hmgapi=">=1.0.2")
        invalid.append(changed)
        changed = dict(base, firmware="NEEV.KOR.260902")
        invalid.append(changed)
        changed = json.loads(json.dumps(base))
        changed.pop("system")
        invalid.append(changed)
        changed = json.loads(json.dumps(base))
        changed["system"]["product"] = ["NEEV."]
        invalid.append(changed)
        changed = json.loads(json.dumps(base))
        changed["system"]["firmware"] = [">=260902"]
        invalid.append(changed)
        changed = json.loads(json.dumps(base))
        changed["provides"]["launcher"][0]["class"] = "com.example.OtherActivity"
        invalid.append(changed)
        changed = json.loads(json.dumps(base))
        changed["provides"]["launcher"][0]["package"] = "io.example.other"
        invalid.append(changed)
        for mod in invalid:
            with self.subTest(mod=mod), self.assertRaises(ValueError):
                validate_mod_manifest(json.dumps(mod).encode())

    def test_product_package_launcher_attachment_inputs_are_all_or_none(self):
        self.assertEqual(launcher_artifacts(None, None, None, None), {})
        for args in ((Path("signed.zip"), None, None, None),
                     (Path("signed.zip"), "a" * 64, None, None),
                     (None, None, Path("sdk.zip"), None),
                     (None, None, None, AUTHOR_UUID)):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "requires signed mod"):
                launcher_artifacts(*args)

    def test_product_package_reuses_verified_signed_launcher_wrapper_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            signed_path, sdk_path = root / "signed.zip", root / "hmgapi-sdk.zip"
            signed_path.write_bytes(synthetic_signed())
            sdk_path.write_bytes(b"fixture-only-sdk-argument")
            expected_signed = signed_path.read_bytes()
            expected_digest = hashlib.sha256(expected_signed).hexdigest()
            expected_manager, expected_usb = wrappers(expected_signed)

            def build_fixture(sdk, source, out, author_uuid, signed_mod_sha256):
                self.assertEqual(sdk, sdk_path)
                self.assertEqual(source, signed_path)
                self.assertEqual(author_uuid, AUTHOR_UUID)
                self.assertEqual(signed_mod_sha256, expected_digest)
                out.mkdir()
                version = json.loads((MOD_DIR / "mod.json").read_text())["version"]
                (out / f"comma-mirror-{version}.zip").write_bytes(expected_signed)
                (out / f"comma-mirror-{version}-nemesis-package.zip").write_bytes(expected_manager)
                (out / f"comma-mirror-{version}-nemesis.zip").write_bytes(expected_usb)

            with patch("scripts.package.build_launcher_package", side_effect=build_fixture):
                result = launcher_artifacts(signed_path, sdk_path,
                                            AUTHOR_UUID,
                                            expected_digest)
            self.assertEqual(set(result), {
                "hmgapi-comma-mirror-0.1.2.zip",
                "hmgapi-comma-mirror-0.1.2-nemesis-package.zip",
                "hmgapi-comma-mirror-0.1.2-nemesis.zip",
            })
            self.assertEqual(result["hmgapi-comma-mirror-0.1.2-nemesis-package.zip"], expected_manager)
            self.assertEqual(result["hmgapi-comma-mirror-0.1.2-nemesis.zip"], expected_usb)

    def test_hmg_attachments_require_explicit_pre_signed_authorized_inputs(self):
        # No synthetic signature is promoted into a real output here. The
        # packager's only supported inclusion path requires all three explicit
        # inputs; the protected candidate workflow currently supplies none.
        self.assertEqual(launcher_artifacts(None, None, None, None), {})
        with self.assertRaisesRegex(ValueError, "requires signed mod"):
            launcher_artifacts(Path("signed-mod.zip"), None, None, None)

    def test_hmg_module_digest_is_checked_before_running_the_sdk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            signed_path = root / "signed.zip"
            signed_path.write_bytes(synthetic_signed())
            digest = hashlib.sha256(signed_path.read_bytes()).hexdigest()
            with patch("launcher.package.subprocess.run") as run:
                with self.assertRaisesRegex(ValueError, "SHA-256 differs"):
                    package(root, signed_path, root / "out",
                            AUTHOR_UUID, "0" * 64)
                run.assert_not_called()
                self.assertFalse((root / "out").exists())
            with self.assertRaisesRegex(ValueError, "lowercase hexadecimal"):
                launcher_artifacts(signed_path, root / "sdk.zip",
                                   AUTHOR_UUID, digest.upper())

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

    def test_pinned_author_uuid_reaches_sdk_verifier(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            source = path / "signed.zip"
            source.write_bytes(synthetic_signed())
            from subprocess import CalledProcessError
            with (patch("launcher.package.extract_sdk"),
                  patch("launcher.package.subprocess.run",
                        side_effect=CalledProcessError(1, "verify")) as run):
                with self.assertRaises(CalledProcessError):
                    package(path, source, path / "out", AUTHOR_UUID,
                            hashlib.sha256(source.read_bytes()).hexdigest())
                self.assertEqual(run.call_count, 1)
                self.assertIn("verify", run.call_args.args[0])
                self.assertEqual(run.call_args.args[0][-1], AUTHOR_UUID)
                self.assertFalse((path / "out").exists())

    def test_build_rejects_another_well_formed_author_uuid_before_sdk(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)
            source = path / "signed.zip"
            source.write_bytes(synthetic_signed())
            with patch("launcher.package.subprocess.run") as run:
                with self.assertRaisesRegex(ValueError, "does not match the pinned public project identity"):
                    package(path, source, path / "out", "11111111-1111-8111-8111-111111111111",
                            hashlib.sha256(source.read_bytes()).hexdigest())
                run.assert_not_called()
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
                    package(sdk, source, path / "out", AUTHOR_UUID,
                            hashlib.sha256(source.read_bytes()).hexdigest())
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
