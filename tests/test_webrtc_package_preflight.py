import io
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import preflight_webrtc_manager_package as preflight
from scripts import stage_webrtc_sender as sender
from scripts import stage_webrtc_product_candidate as product_candidate


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "io.github.dltkddnr04.commamirror"
ACTIVITY = "com.nemesis.viewer.MainActivity"
FINGERPRINT = (ROOT / "android/release-cert-sha256.txt").read_text().strip()
MANIFEST = '''<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="io.github.dltkddnr04.commamirror">
<uses-sdk android:minSdkVersion="19" android:targetSdkVersion="28" />
<uses-permission android:name="android.permission.INTERNET" />
<application android:allowBackup="false" android:debuggable="false" android:usesCleartextTraffic="false">
<activity android:name="com.nemesis.viewer.MainActivity" android:exported="true"><intent-filter>
<action android:name="android.intent.action.MAIN" /><category android:name="android.intent.category.LAUNCHER" />
</intent-filter></activity></application></manifest>'''


def manager_descriptor(version="0.2.0.2"):
    return ("[nemesis]\nversion=1.1\nid=comma.mirror\ntype=application\npackage-version=" + version +
            "\n[app.0]\nkind=apk\npath=app/CommaMirror.apk\npackage=" + PACKAGE + "\n").encode()


def apk_bytes(dex):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("AndroidManifest.xml", b"synthetic compiled manifest")
        archive.writestr("classes.dex", dex)
        archive.writestr("lib/x86/libcomma_receiver.so", b"synthetic native payload")
        archive.writestr("META-INF/MANIFEST.MF", b"synthetic v1 manifest")
        archive.writestr("META-INF/COMMA.SF", b"synthetic v1 signature file")
        archive.writestr("META-INF/COMMA.RSA", b"synthetic v1 signer block")
    return output.getvalue()


def fake_arm64_elf():
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    header[16:18] = (3).to_bytes(2, "little")
    header[18:20] = (183).to_bytes(2, "little")
    header[20:24] = (1).to_bytes(4, "little")
    return bytes(header) + b"synthetic native helper"


def package_bytes(apk, version="0.2.0.2"):
    manager = io.BytesIO()
    with zipfile.ZipFile(manager, "w") as archive:
        archive.writestr("NEMESIS.data", manager_descriptor(version))
        archive.writestr(preflight.MANAGER_APK, apk)
    usb_data = b"[nemesis]\nversion=1.0\ntype=install\npath=packages/comma.mirror.zip\n"
    usb = io.BytesIO()
    with zipfile.ZipFile(usb, "w") as archive:
        archive.writestr("NEMESIS.data", usb_data)
        archive.writestr(preflight.USB_PACKAGE, manager.getvalue())
    return manager.getvalue(), usb.getvalue()


class ProductPackagePreflightTests(unittest.TestCase):
    def _fixture(self, root, candidate=None, version="0.2.0.2"):
        old = apk_bytes(b"Lcom/nemesis/viewer/MainActivity;")
        current = candidate or apk_bytes(b"Lcom/nemesis/viewer/MainActivity;")
        previous = root / "previous.apk"
        apk = root / "candidate.apk"
        previous.write_bytes(old)
        apk.write_bytes(current)
        manager_bytes, usb_bytes = package_bytes(current, version)
        manager = root / "comma.mirror.zip"
        usb = root / "comma.mirror-usb.zip"
        manager.write_bytes(manager_bytes)
        usb.write_bytes(usb_bytes)
        tools = root / "tools"
        tools.mkdir(exist_ok=True)
        launcher = root / "launcher"
        launcher.mkdir(exist_ok=True)
        (launcher / "mod.json").write_bytes((ROOT / "launcher/comma-mirror/mod.json").read_bytes())
        for icon in ("icon.png", "icon_night.png"):
            (launcher / icon).write_bytes((ROOT / "launcher/comma-mirror" / icon).read_bytes())
        return apk, previous, manager, usb, tools, launcher

    @staticmethod
    def _tool_output(command, text, timeout):
        if command[1:3] == ["dump", "badging"]:
            candidate = not command[-1].endswith("previous.apk")
            version_code = str(product_candidate.PRODUCT_VERSION_CODE if candidate
                               else product_candidate.PRODUCT_VERSION_CODE - 1)
            version_name = product_candidate.PRODUCT_VERSION if candidate else "0.2.0-preview.1"
            return (f"package: name='{PACKAGE}' versionCode='{version_code}' "
                    f"versionName='{version_name}'\nsdkVersion:'19'\nnative-code: 'x86'\n"
                    f"launchable-activity: name='{ACTIVITY}'\n")
        if command[1:3] == ["manifest", "print"]:
            return MANIFEST
        if command[1] == "verify":
            return (f"Signer #1 certificate SHA-256 digest: {FINGERPRINT}\n"
                    "Verified using v1 scheme (JAR signing): true\n")
        raise AssertionError(command)

    def _run(self, root, args, output=None):
        with patch.object(preflight.subprocess, "check_output", side_effect=output or self._tool_output), \
                patch.object(preflight, "native_api", return_value=19):
            preflight.check(args)

    def _args(self, values):
        apk, previous, manager, usb, tools, launcher = values
        return preflight.argparse.Namespace(
            apk=apk, previous_apk=previous, manager=manager, usb=usb,
            previous_manager_version=(0, 2, 0, 1), launcher=launcher,
            certificate=ROOT / "android/release-cert-sha256.txt", tools=tools,
            apkanalyzer=tools / "apkanalyzer", abi="x86")

    def test_signed_identity_and_nemesis_upgrade_metadata_pass_synthetic_probe(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            values = self._fixture(root)
            self._run(root, self._args(values))

    def test_launcher_preflight_rejects_unscoped_or_other_firmware_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            launcher = root / "mod.json"
            original = (ROOT / "launcher/comma-mirror/mod.json").read_bytes()
            launcher.write_bytes(original)
            for icon in ("icon.png", "icon_night.png"):
                shutil.copyfile(ROOT / "launcher/comma-mirror" / icon, root / icon)
            preflight.check_launcher(launcher)
            launcher.write_bytes(original.replace(b'"NEEV.KOR."', b'"NEEV."'))
            with self.assertRaisesRegex(ValueError, "target must be exactly"):
                preflight.check_launcher(launcher)
            launcher.write_bytes(original.replace(b'"260902"', b'">=260902"'))
            with self.assertRaisesRegex(ValueError, "target must be exactly"):
                preflight.check_launcher(launcher)
            launcher.write_bytes(original)
            preflight.check_launcher(launcher)

    def test_rejects_diagnostic_unsigned_wrong_signer_and_non_upgrade(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            diagnostic = apk_bytes(b"Lcom/nemesis/viewer/MainActivity;SurfaceInstrumentation")
            values = self._fixture(root, diagnostic)
            with self.assertRaisesRegex(ValueError, "Diagnostic APK"):
                self._run(root, self._args(values))

            values = self._fixture(root)
            def unsigned(command, text, timeout):
                if command[1] == "verify":
                    raise preflight.subprocess.CalledProcessError(1, command, "unsigned")
                return self._tool_output(command, text, timeout)
            with self.assertRaises(preflight.subprocess.CalledProcessError):
                self._run(root, self._args(values), unsigned)

            values = self._fixture(root)
            def wrong_signer(command, text, timeout):
                if command[1] == "verify" and command[-1].endswith("candidate.apk"):
                    return "Signer #1 certificate SHA-256 digest: " + "0" * 64 + "\nVerified using v1 scheme (JAR signing): true\n"
                return self._tool_output(command, text, timeout)
            with self.assertRaisesRegex(ValueError, "expected single release certificate"):
                self._run(root, self._args(values), wrong_signer)

            values = self._fixture(root)
            def lower_apk_version(command, text, timeout):
                result = self._tool_output(command, text, timeout)
                if command[1:3] == ["dump", "badging"] and command[-1].endswith("candidate.apk"):
                    return result.replace(f"versionCode='{product_candidate.PRODUCT_VERSION_CODE}'",
                                          "versionCode='5'")
                return result
            with self.assertRaisesRegex(ValueError, "version code must increase"):
                self._run(root, self._args(values), lower_apk_version)

            values = self._fixture(root, version="0.2.0.0")
            with self.assertRaisesRegex(ValueError, "package version must increase"):
                self._run(root, self._args(values))

    def test_rejects_unsafe_manifest_and_wrong_hmg_tile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            values = self._fixture(root)
            unsafe = MANIFEST.replace('android:usesCleartextTraffic="false"',
                                      'android:usesCleartextTraffic="true"')
            with self.assertRaisesRegex(ValueError, "disable backup, debugging and cleartext"):
                self._run(root, self._args(values), lambda command, text, timeout:
                          unsafe if command[1:3] == ["manifest", "print"] else self._tool_output(command, text, timeout))

            values = self._fixture(root)
            mod = values[-1] / "mod.json"
            mod.write_text(mod.read_text().replace(ACTIVITY, "com.other.MainActivity"))
            with self.assertRaisesRegex(ValueError, "launcher package/class"):
                self._run(root, self._args(values))

    def test_staged_sender_tree_is_not_an_installed_or_enabled_service(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "sender"
            binary = Path(directory) / "sender-bin"
            encoder_binary = Path(directory) / "encoder-bin"
            binary.write_bytes(b"test placeholder")
            encoder_binary.write_bytes(fake_arm64_elf())
            with patch.object(sender, "validate_binary", return_value=None):
                sender.stage(root, binary, encoder_binary)
            state = sender.status(root)
            unit = (root / f"{sender.NAME}.service").read_text()
            self.assertTrue(state["staged"])
            self.assertTrue(state["private_directory_empty"])
            self.assertNotIn("[Install]", unit)
            self.assertIn("ConditionPathExists=/data/5w-comma-mirror-webrtc/private/approved", unit)
            self.assertIn("ConditionPathExists=/data/5w-comma-mirror-webrtc/private/lan.json", unit)
            self.assertFalse((root / "etc/systemd/system").exists())
            sender.remove(root)
            self.assertFalse(root.exists())


if __name__ == "__main__":
    unittest.main()
