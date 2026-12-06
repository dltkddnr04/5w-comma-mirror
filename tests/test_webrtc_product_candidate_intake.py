import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import warnings
import zipfile

from scripts import stage_webrtc_product_candidate as staging


ROOT = Path(__file__).resolve().parents[1]
SOURCE_SHA = "0123456789abcdef0123456789abcdef01234567"
VERSION = staging.PRODUCT_VERSION
VERSION_CODE = staging.PRODUCT_VERSION_CODE
ABI = "x86"
PACKAGE = "io.github.dltkddnr04.commamirror"
APK_NAME = "CommaMirror-product-unsigned.apk"
MANIFEST_XML = '''<manifest xmlns:android="http://schemas.android.com/apk/res/android"
package="io.github.dltkddnr04.commamirror">
<uses-sdk android:minSdkVersion="19" android:targetSdkVersion="28" />
<uses-permission android:name="android.permission.INTERNET" />
<application android:allowBackup="false" android:debuggable="false" android:usesCleartextTraffic="false">
<activity android:name="com.nemesis.viewer.MainActivity" android:exported="true">
<intent-filter><action android:name="android.intent.action.MAIN" />
<category android:name="android.intent.category.LAUNCHER" /></intent-filter>
</activity></application></manifest>'''
BADGING = (f"package: name='{PACKAGE}' versionCode='{VERSION_CODE}' versionName='{VERSION}'\n"
           "sdkVersion:'19'\nnative-code: 'x86'\n"
           "launchable-activity: name='com.nemesis.viewer.MainActivity'\n"
           "uses-permission: name='android.permission.INTERNET'\n")


def fake_api19_elf():
    elf = bytearray(116)
    elf[:7] = b"\x7fELF\x01\x01\x01"
    struct.pack_into("<HH", elf, 16, 3, 3)  # ET_DYN, EM_386
    struct.pack_into("<I", elf, 32, 52)
    struct.pack_into("<HH", elf, 46, 40, 1)
    struct.pack_into("<I", elf, 56, 7)  # SHT_NOTE
    struct.pack_into("<II", elf, 68, 92, 24)
    struct.pack_into("<III", elf, 92, 8, 4, 1)
    elf[104:112] = b"Android\0"
    struct.pack_into("<I", elf, 112, 19)
    return bytes(elf)


def hash_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ProductCandidateIntakeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bundle = self.root / "candidate-bundle"
        (self.bundle / f"lib/{ABI}").mkdir(parents=True)
        (self.bundle / "licenses").mkdir()
        self.apk = self.bundle / APK_NAME
        native = fake_api19_elf()
        with zipfile.ZipFile(self.apk, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("AndroidManifest.xml", b"synthetic compiled binary manifest")
            archive.writestr("classes.dex", b"Lcom/nemesis/viewer/MainActivity;")
            archive.writestr(f"lib/{ABI}/libcomma_receiver.so", native)
        self.original_apk = self.apk.read_bytes()
        self.native = self.bundle / f"lib/{ABI}/libcomma_receiver.so"
        self.native.write_bytes(native)
        (self.bundle / "android-elf.json").write_text(json.dumps({
            "abi": ABI, "native_api": 19, "sha256": hash_file(self.native),
            "needed": ["libc.so", "libdl.so", "libm.so", "liblog.so"],
            "optional_weak_imports": [],
            "jni_exports": sorted(f"Java_com_nemesis_viewer_diagnostic_NativeReceiver_{name}"
                                  for name in ("open", "offer", "answer", "poll", "destroy")),
        }), encoding="utf-8")
        (self.bundle / "apk-badging.txt").write_text(BADGING, encoding="utf-8")
        (self.bundle / "sbom.spdx.json").write_text(json.dumps({
            "spdxVersion": "SPDX-2.3",
            "name": f"comma-mirror-{ABI}-unsigned-product-candidate",
            "packages": [{
                "SPDXID": "SPDXRef-ProductCandidate", "versionInfo": SOURCE_SHA,
                "checksums": [{"algorithm": "SHA256", "checksumValue": hash_file(self.apk)}],
            }],
        }), encoding="utf-8")
        (self.bundle / "licenses/NOTICE.txt").write_text("synthetic test notice\n", encoding="utf-8")
        (self.bundle / "release-status.json").write_text(json.dumps({
            "schema": 1, "classification": "unsigned-product-candidate",
            "source_commit": SOURCE_SHA, "package": PACKAGE, "version": VERSION,
            "version_code": VERSION_CODE, "abi": ABI, "apk_sha256": hash_file(self.apk),
            "release_eligible": False,
            "production_preflight": "blocked-unsigned-no-release-certificate",
            "required_product_evidence": list(staging.RELEASE_EVIDENCE),
        }), encoding="utf-8")
        self._write_checksums()

        self.aapt2 = self.root / "aapt2-fixture"
        self.apkanalyzer = self.root / "apkanalyzer-fixture"
        self._tool(self.aapt2, f"print({BADGING!r})")
        self._tool(self.apkanalyzer, f"print({MANIFEST_XML!r})")

    def tearDown(self):
        self.temp.cleanup()

    @staticmethod
    def _tool(path, body):
        path.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
        path.chmod(0o755)

    def _write_checksums(self):
        entries = []
        for path in sorted(item for item in self.bundle.rglob("*") if item.is_file()
                           and item.name != "SHA256SUMS"):
            entries.append(f"{hash_file(path)}  {path.relative_to(self.bundle).as_posix()}\n")
        (self.bundle / "SHA256SUMS").write_text("".join(entries), encoding="ascii")

    def _refresh_apk_bindings(self):
        status_path = self.bundle / "release-status.json"
        status = json.loads(status_path.read_text())
        status["apk_sha256"] = hash_file(self.apk)
        status_path.write_text(json.dumps(status), encoding="utf-8")
        sbom_path = self.bundle / "sbom.spdx.json"
        sbom = json.loads(sbom_path.read_text())
        sbom["packages"][0]["checksums"] = [{"algorithm": "SHA256", "checksumValue": hash_file(self.apk)}]
        sbom_path.write_text(json.dumps(sbom), encoding="utf-8")
        self._write_checksums()

    def _args(self, *extra):
        return [sys.executable, str(ROOT / "scripts/intake_webrtc_product_candidate.py"),
                "--bundle", str(self.bundle), "--source-sha", SOURCE_SHA,
                "--version", VERSION, "--version-code", str(VERSION_CODE), "--abi", ABI,
                "--aapt2", str(self.aapt2), "--apkanalyzer", str(self.apkanalyzer), *extra]

    def _run(self, *extra):
        return subprocess.run(self._args(*extra), cwd=ROOT, capture_output=True, text=True, check=False)

    def test_real_cli_accepts_consistent_unsigned_bundle_without_writing(self):
        before = {path.relative_to(self.bundle): hash_file(path)
                  for path in self.bundle.rglob("*") if path.is_file()}
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["result"], "unsigned-candidate-structure-pass")
        self.assertFalse(report["release_eligible"])
        self.assertIn("not authenticity", report["note"])
        after = {path.relative_to(self.bundle): hash_file(path)
                 for path in self.bundle.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_external_sha_version_code_and_abi_are_required_and_exact(self):
        result = self._run("--source-sha", "f" * 40)
        self.assertEqual(result.returncode, 2)
        self.assertIn("externally supplied source SHA", result.stderr)
        result = self._run("--version", "0.2.0-preview.1")
        self.assertEqual(result.returncode, 2)
        self.assertIn("version or ABI", result.stderr)
        result = self._run("--version-code", "6")
        self.assertEqual(result.returncode, 2)
        self.assertIn("version or ABI", result.stderr)
        result = self._run("--abi", "armeabi-v7a")
        self.assertEqual(result.returncode, 2)

    def test_missing_extra_duplicate_checksum_and_tampered_files_fail_closed(self):
        (self.bundle / "unexpected.txt").write_text("extra", encoding="utf-8")
        self.assertEqual(self._run().returncode, 2)
        (self.bundle / "unexpected.txt").unlink()

        (self.bundle / "licenses/NOTICE.txt").unlink()
        self.assertEqual(self._run().returncode, 2)
        (self.bundle / "licenses/NOTICE.txt").write_text("synthetic test notice\n", encoding="utf-8")
        self._write_checksums()

        self.apk.write_bytes(self.original_apk + b"tampered")
        result = self._run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("checksum mismatch", result.stderr)
        self.apk.write_bytes(self.original_apk)
        self._write_checksums()

        sums = self.bundle / "SHA256SUMS"
        original_sums = sums.read_text()
        sums.write_text(original_sums + original_sums.splitlines()[0] + "\n", encoding="ascii")
        self.assertEqual(self._run().returncode, 2)
        self._write_checksums()

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            with zipfile.ZipFile(self.apk, "a") as archive:
                archive.writestr("classes.dex", b"SurfaceInstrumentation")
        # The fabricated status and checksum claims are also recomputed, so the
        # APK's duplicate member must be rejected by the APK structure check.
        self._refresh_apk_bindings()
        result = self._run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("duplicate", result.stderr.lower())

    def test_release_eligible_claim_and_inconsistent_source_binding_are_rejected(self):
        status_path = self.bundle / "release-status.json"
        status = json.loads(status_path.read_text())
        status["release_eligible"] = True
        status_path.write_text(json.dumps(status), encoding="utf-8")
        self._write_checksums()
        result = self._run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("unsigned candidate", result.stderr)

        status["release_eligible"] = False
        status["source_commit"] = "f" * 40
        status_path.write_text(json.dumps(status), encoding="utf-8")
        self._write_checksums()
        result = self._run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("source commit differs", result.stderr)

        status["source_commit"] = SOURCE_SHA
        status_path.write_text(json.dumps(status), encoding="utf-8")
        sbom_path = self.bundle / "sbom.spdx.json"
        sbom = json.loads(sbom_path.read_text())
        sbom["release_eligible"] = True
        sbom_path.write_text(json.dumps(sbom), encoding="utf-8")
        self._write_checksums()
        result = self._run()
        self.assertEqual(result.returncode, 2)
        self.assertIn("release-eligible claim", result.stderr)

    def test_candidate_ci_supplies_identity_externally_before_upload(self):
        workflow = (ROOT / ".github/workflows/webrtc-jni-validation.yml").read_text(encoding="utf-8")
        step = workflow.index("name: Intake unsigned bundle against external build identity")
        upload = workflow.index("name: webrtc-product-unsigned-api19-${{ matrix.abi }}")
        self.assertLess(step, upload)
        section = workflow[step:upload]
        for argument in ("scripts.intake_webrtc_product_candidate", "--source-sha \"$GITHUB_SHA\"",
                         "--version \"$PRODUCT_VERSION\"", "--version-code \"$PRODUCT_VERSION_CODE\"",
                         "--abi \"$ABI\"", "--aapt2", "--apkanalyzer",
                         "python3 -m unittest tests.test_webrtc_product_candidate_intake -v"):
            self.assertIn(argument, section)
        self.assertNotIn("${{ secrets.", workflow)


if __name__ == "__main__":
    unittest.main()
