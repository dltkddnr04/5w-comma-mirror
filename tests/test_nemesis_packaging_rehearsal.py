"""Offline packaging rehearsal; all APKs and certificates are disposable fixtures."""

import hashlib
import io
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import package as packager
from scripts import preflight_webrtc_manager_package as release_gate
from scripts import stage_webrtc_product_candidate as product_candidate


ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ID = "io.github.dltkddnr04.commamirror"
ACTIVITY = "com.nemesis.viewer.MainActivity"
MANIFEST = f'''<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="{PACKAGE_ID}">
<uses-sdk android:minSdkVersion="19" android:targetSdkVersion="28" />
<uses-permission android:name="android.permission.INTERNET" />
<application android:allowBackup="false" android:debuggable="false" android:usesCleartextTraffic="false">
<activity android:name="{ACTIVITY}" android:exported="true"><intent-filter>
<action android:name="android.intent.action.MAIN" /><category android:name="android.intent.category.LAUNCHER" />
</intent-filter></activity></application></manifest>'''


def apk_fixture():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("AndroidManifest.xml", b"synthetic compiled binary manifest")
        archive.writestr("classes.dex", b"Lcom/nemesis/viewer/MainActivity; synthetic test dex")
    return output.getvalue()


def fingerprint(cert):
    result = subprocess.run(
        ["openssl", "x509", "-in", str(cert), "-noout", "-fingerprint", "-sha256"],
        check=True, capture_output=True, text=True,
    )
    raw = result.stdout.strip().split("=", 1)[1].replace(":", "").lower()
    if not re.fullmatch(r"[0-9a-f]{64}", raw):
        raise AssertionError("OpenSSL returned an invalid temporary certificate fingerprint")
    return raw


def make_test_certificate(root, name):
    key, cert = root / f"{name}.key", root / f"{name}.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
         "-out", str(cert), "-subj", f"/CN={name}.invalid", "-days", "1"],
        check=True, capture_output=True, text=True,
    )
    return cert


class NemesisPackagingRehearsalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.tools = self.root / "tools"
        self.tools.mkdir()
        self.launcher = self.root / "launcher"
        self.launcher.mkdir()
        (self.launcher / "mod.json").write_bytes((ROOT / "launcher/comma-mirror/mod.json").read_bytes())
        for asset in ("icon.png", "icon_night.png"):
            (self.launcher / asset).write_bytes((ROOT / "launcher/comma-mirror" / asset).read_bytes())
        self.trusted_test_cert = make_test_certificate(self.root, "temporary-test-signer")
        self.other_test_cert = make_test_certificate(self.root, "temporary-wrong-signer")
        self.test_pin = fingerprint(self.trusted_test_cert)
        self.candidate_pin = fingerprint(self.other_test_cert)
        self.certificate_file = self.root / "temporary-test-pin.txt"
        self.certificate_file.write_text(self.test_pin + "\n", encoding="ascii")
        self.previous = self.root / "previous-test.apk"
        self.previous.write_bytes(apk_fixture())

    def tearDown(self):
        self.temp.cleanup()

    def _package(self, version="0.2.0.2", apk=None):
        source_apk = self.root / "synthetic-candidate.apk"
        source_apk.write_bytes(apk if apk is not None else apk_fixture())
        out = self.root / "artifacts"
        subprocess.run(
            ["python3", str(ROOT / "scripts/package.py"), str(source_apk), "--out", str(out),
             "--package-version", version],
            cwd=ROOT, check=True, capture_output=True, text=True,
        )
        return out

    def _args(self, out, abi="x86", previous_version=(0, 2, 0, 1)):
        return release_gate.argparse.Namespace(
            apk=out / "CommaMirror.apk", previous_apk=self.previous,
            manager=out / "comma.mirror.zip", usb=out / "comma.mirror-usb.zip",
            previous_manager_version=previous_version, launcher=self.launcher,
            certificate=self.certificate_file, tools=self.tools,
            apkanalyzer=self.tools / "apkanalyzer", abi=abi,
        )

    def _tool_output(self, candidate_signer=None, candidate_abi="x86",
                     candidate_code=str(product_candidate.PRODUCT_VERSION_CODE)):
        def invoke(command, text, timeout):
            if command[1] == "verify":
                signer = self.test_pin if command[-1] == str(self.previous) else (candidate_signer or self.test_pin)
                return (f"Signer #1 certificate SHA-256 digest: {signer}\n"
                        "Verified using v1 scheme (JAR signing): true\n")
            if command[1:3] == ["dump", "badging"]:
                candidate = command[-1] != str(self.previous)
                code = candidate_code if candidate else str(product_candidate.PRODUCT_VERSION_CODE - 1)
                abi = candidate_abi if candidate else "x86"
                version_name = product_candidate.PRODUCT_VERSION if candidate else "0.2.0-preview.1"
                return (f"package: name='{PACKAGE_ID}' versionCode='{code}' versionName='{version_name}'\n"
                        f"sdkVersion:'19'\nnative-code: '{abi}'\nlaunchable-activity: name='{ACTIVITY}'\n")
            if command[1:3] == ["manifest", "print"]:
                return MANIFEST
            raise AssertionError(f"unexpected Android tool invocation: {command}")
        return invoke

    def _check(self, out, tool_output):
        with patch.object(release_gate.subprocess, "check_output", side_effect=tool_output), \
                patch.object(release_gate, "native_api", return_value=19):
            release_gate.check(self._args(out))

    def test_packager_emits_exact_manager_usb_layout_and_checksums(self):
        out = self._package()
        self.assertEqual(sorted(path.name for path in out.iterdir()), sorted([
            "CommaMirror.apk", "comma.mirror.zip", "comma.mirror-usb.zip", "SHA256SUMS",
        ]))
        apk = (out / "CommaMirror.apk").read_bytes()
        manager = (out / "comma.mirror.zip").read_bytes()
        usb = (out / "comma.mirror-usb.zip").read_bytes()
        packager.verify(apk, manager, usb)
        with zipfile.ZipFile(out / "comma.mirror.zip") as archive:
            self.assertEqual(archive.namelist(), ["NEMESIS.data", packager.APK_PATH])
            self.assertEqual(archive.read(packager.APK_PATH), apk)
        with zipfile.ZipFile(out / "comma.mirror-usb.zip") as archive:
            self.assertEqual(archive.namelist(), ["NEMESIS.data", packager.PACKAGE_PATH])
            with zipfile.ZipFile(io.BytesIO(archive.read(packager.PACKAGE_PATH))) as nested:
                self.assertEqual(nested.namelist(), ["NEMESIS.data", packager.APK_PATH])
                self.assertEqual(nested.read(packager.APK_PATH), apk)
        sums = (out / "SHA256SUMS").read_text(encoding="ascii")
        for name in ("CommaMirror.apk", "comma.mirror.zip", "comma.mirror-usb.zip"):
            self.assertIn(f"{hashlib.sha256((out / name).read_bytes()).hexdigest()}  {name}\n", sums)
        self.assertFalse(any(path.suffix in {".key", ".pem"} for path in out.iterdir()))

    def test_synthetic_test_certificate_is_rejected_by_real_release_gate(self):
        out = self._package()
        with self.assertRaisesRegex(ValueError, "expected single release certificate"):
            self._check(out, self._tool_output(candidate_signer=self.candidate_pin))

    def test_release_gate_rejects_wrong_abi_before_payload_inspection(self):
        out = self._package()
        with self.assertRaisesRegex(ValueError, "does not match the selected maintained receiver"):
            self._check(out, self._tool_output(candidate_abi="armeabi-v7a"))

    def test_release_gate_rejects_downgrade_and_tampered_usb_archive(self):
        out = self._package(version="0.2.0.1")
        with self.assertRaisesRegex(ValueError, "NEMESIS package version must increase"):
            self._check(out, self._tool_output())
        out = self._package()
        with zipfile.ZipFile(out / "comma.mirror-usb.zip") as original:
            usb_descriptor = original.read("NEMESIS.data")
            nested_bytes = original.read(packager.PACKAGE_PATH)
        with zipfile.ZipFile(io.BytesIO(nested_bytes)) as original_manager:
            manager_descriptor = original_manager.read("NEMESIS.data").replace(b"type=application", b"type=corrupt___")
            manager_apk = original_manager.read(packager.APK_PATH)
        corrupt_manager = io.BytesIO()
        with zipfile.ZipFile(corrupt_manager, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("NEMESIS.data", manager_descriptor)
            archive.writestr(packager.APK_PATH, manager_apk)
        damaged_usb = io.BytesIO()
        with zipfile.ZipFile(damaged_usb, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("NEMESIS.data", usb_descriptor)
            archive.writestr(packager.PACKAGE_PATH, corrupt_manager.getvalue())
        tampered_path = self.root / "tampered-usb.zip"
        tampered_path.write_bytes(damaged_usb.getvalue())
        with self.assertRaises((ValueError, zipfile.BadZipFile)):
            release_gate._archive_payload(tampered_path, "install")


if __name__ == "__main__":
    unittest.main()
