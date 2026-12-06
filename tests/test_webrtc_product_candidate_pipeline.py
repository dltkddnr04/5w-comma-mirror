import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import intake_webrtc_product_candidate as intake
from scripts import preflight_webrtc_manager_package as preflight
from scripts import stage_webrtc_product_candidate as staging


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/webrtc-jni-validation.yml"
COMMIT = "1" * 40


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_zip(path, signed=False):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("AndroidManifest.xml", b"compiled manifest")
        archive.writestr("classes.dex", b"Lcom/nemesis/viewer/MainActivity;")
        if signed:
            archive.writestr("META-INF/MANIFEST.MF", b"manifest")
            archive.writestr("META-INF/CANDIDATE.SF", b"signature")


class ProductCandidatePipelineTests(unittest.TestCase):
    def test_workflow_is_separate_read_only_unsigned_artifact_path(self):
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", text)
        self.assertIn("product-candidate:", text)
        self.assertIn("needs: [diagnostic, host-acceptance]", text)
        self.assertIn("actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093", text)
        self.assertIn("actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02", text)
        self.assertIn("webrtc-product-unsigned-api19-${{ matrix.abi }}", text)
        self.assertIn("scripts/build_webrtc_product_candidate.sh", text)
        self.assertIn("scripts.stage_webrtc_product_candidate", text)
        self.assertIn("from scripts.stage_webrtc_product_candidate import PRODUCT_VERSION, PRODUCT_VERSION_CODE", text)
        self.assertNotRegex(text, r"PRODUCT_VERSION:\s*['\"]0\.2\.0-preview\.\d+['\"]")
        self.assertNotRegex(text, r"PRODUCT_VERSION_CODE:\s*['\"]\d+['\"]")
        self.assertEqual((staging.PRODUCT_VERSION, staging.PRODUCT_VERSION_CODE),
                         ("0.2.0-preview.2", 7))
        self.assertNotRegex(text, r"\$\{\{\s*secrets\.")
        self.assertNotRegex(text, r"(?im)^\s*(?:gh release|git push|git tag|apksigner sign)\b")
        self.assertIn("retention-days: 7", text)

    def _source_artifact(self, root):
        source = root / "jni"
        (source / "licenses").mkdir(parents=True)
        files = {
            "libcomma_receiver.so": b"audited fake library for staging unit test",
            "android-elf.json": json.dumps({"abi": "x86", "native_api": 19}).encode(),
            "release-status.json": json.dumps({
                "classification": "unsigned-diagnostic", "release_eligible": False,
                "source_commit": COMMIT,
            }).encode(),
            "sbom.spdx.json": json.dumps({
                "spdxVersion": "SPDX-2.3", "packages": [{
                    "name": "Diagnostic", "SPDXID": "SPDXRef-Diagnostic",
                }], "relationships": [
                    {"spdxElementId": "SPDXRef-DOCUMENT", "relatedSpdxElement": "SPDXRef-Diagnostic"},
                    {"spdxElementId": "SPDXRef-Diagnostic", "relatedSpdxElement": "SPDXRef-NDK"},
                ],
            }).encode(),
            "licenses/NOTICE.txt": b"test-only notice",
        }
        for relative, data in files.items():
            path = source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        (source / "SHA256SUMS").write_text("".join(
            f"{digest(source / relative)}  {relative}\n" for relative in sorted(files)
        ), encoding="ascii")
        return source

    def test_stage_product_candidate_is_unsigned_audited_and_preflight_rejects_it(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = self._source_artifact(root)
            apk = root / "candidate.apk"
            make_zip(apk)
            manifest = root / "AndroidManifest.xml"
            manifest.write_bytes(b"manifest fixture")
            tools = root / "tools"
            tools.mkdir()
            output = root / "staged"
            args = staging.argparse.Namespace(
                apk=apk, manifest=manifest, jni_artifact=source, android_tools=tools,
                output=output, abi="x86", commit=COMMIT,
                version=staging.PRODUCT_VERSION, version_code=staging.PRODUCT_VERSION_CODE,
            )
            with patch.object(staging, "check_manifest"), patch.object(staging, "check_native"), \
                    patch.object(staging, "check_apk"), patch.object(
                        staging.subprocess, "check_output", return_value="package: audited\n"):
                staging.stage(args)

            status = json.loads((output / "release-status.json").read_text())
            self.assertEqual(status["classification"], "unsigned-product-candidate")
            self.assertFalse(status["release_eligible"])
            self.assertEqual(status["production_preflight"], "blocked-unsigned-no-release-certificate")
            self.assertEqual(status["required_product_evidence"], list(staging.RELEASE_EVIDENCE))
            sbom = json.loads((output / "sbom.spdx.json").read_text())
            self.assertEqual(sbom["packages"][0]["SPDXID"], "SPDXRef-ProductCandidate")
            self.assertEqual(sbom["relationships"][0]["relatedSpdxElement"], "SPDXRef-ProductCandidate")
            self.assertEqual(sbom["relationships"][1]["spdxElementId"], "SPDXRef-ProductCandidate")
            self.assertTrue((output / "licenses/NOTICE.txt").is_file())
            self.assertIn("CommaMirror-product-unsigned.apk", (output / "SHA256SUMS").read_text())
            # Use the real staging output as the intake fixture so the ABI layout,
            # checksum and matching metadata cannot silently drift apart.
            found = intake.inventory(output, args.abi)
            self.assertIn("lib/x86/libcomma_receiver.so", found)
            self.assertNotIn("libcomma_receiver.so", found)
            intake.verify_checksums(output, found)
            apk_hash = intake.digest(output / intake.APK_NAME)
            intake_args = staging.argparse.Namespace(
                source_sha=COMMIT, abi=args.abi, version=args.version,
                version_code=args.version_code,
            )
            intake.verify_status(output, intake_args, apk_hash)
            intake.verify_sbom(output, COMMIT, apk_hash, args.abi)
            with patch.object(preflight.subprocess, "check_output",
                              side_effect=preflight.subprocess.CalledProcessError(1, ["apksigner"])):
                with self.assertRaises(preflight.subprocess.CalledProcessError):
                    preflight._check_signature(output / "CommaMirror-product-unsigned.apk",
                                               tools, "a" * 64)

    def test_stager_refuses_signed_and_tampered_native_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            signed = root / "signed.apk"
            make_zip(signed, signed=True)
            with self.assertRaisesRegex(ValueError, "signing metadata"):
                staging.verify_unsigned(signed)

            source = self._source_artifact(root)
            (source / "libcomma_receiver.so").write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                staging.verify_checksums(source)


if __name__ == "__main__":
    unittest.main()
