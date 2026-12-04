import hashlib
from pathlib import Path
import tempfile
import unittest
from copy import deepcopy
import zipfile

from scripts import webrtc_signed_ci as signed

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
RUN_ID = 44
REPO_ID = 77


class SignedWorkflowTests(unittest.TestCase):
    def setUp(self):
        repo = {"id": REPO_ID, "full_name": signed.REPOSITORY}
        self.run = {"id": RUN_ID, "workflow_id": signed.WORKFLOW_ID, "path": signed.WORKFLOW_PATH,
                    "event": "push", "head_branch": "main", "head_sha": SHA,
                    "status": "completed", "conclusion": "success", "repository": deepcopy(repo),
                    "head_repository": deepcopy(repo)}
        self.artifact = {"id": 22, "size_in_bytes": 42, "digest": f"sha256:{SHA}{'b' * 24}",
                         "name": "webrtc-product-unsigned-api19-x86", "expired": False,
                         "workflow_run": {"id": RUN_ID, "head_sha": SHA, "head_branch": "main",
                                          "repository_id": REPO_ID, "head_repository_id": REPO_ID}}

    def gate(self, run=None, items=None, total=1):
        return signed.provenance(run or self.run, {"total_count": total, "artifacts": items or [self.artifact]},
                                 run_id=RUN_ID, repo_id=REPO_ID, sha=SHA, abi="x86")

    def test_exact_run_and_artifact_only(self):
        self.assertEqual(self.gate(), (22, SHA + "b" * 24))
        for key, value in (("id", 0), ("workflow_id", 1), ("path", "another.yml"),
                           ("event", "pull_request"), ("event", "workflow_dispatch"),
                           ("head_branch", "development"), ("head_sha", "b" * 40),
                           ("status", "in_progress"), ("conclusion", "failure"),
                           ("head_repository", {"id": 77, "full_name": "fork/mirror"}),
                           ("repository", {"id": 999, "full_name": signed.REPOSITORY})):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.gate(run={**self.run, key: value})
        for key, value in (("expired", True), ("workflow_run", {"id": 23}), ("digest", None),
                           ("name", "webrtc-product-unsigned-api19-armeabi-v7a"), ("size_in_bytes", 2**29)):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.gate(items=[{**self.artifact, key: value}])
        with self.assertRaises(ValueError):
            self.gate(items=[self.artifact, self.artifact], total=2)

    def test_environment_must_have_reviewers(self):
        with self.assertRaises(ValueError):
            signed.environment_policy({"name": "android-release", "protection_rules": []})
        with self.assertRaises(ValueError):
            signed.environment_policy({"name": "android-release", "protection_rules": [
                {"type": "required_reviewers", "reviewers": []},
            ]})
        signed.environment_policy({"name": "android-release", "protection_rules": [
            {"type": "required_reviewers", "reviewers": [{"type": "User"}]},
        ]})

    def test_archive_integrity_dedup_and_zip_safety(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "test.zip"
            files = {name: b"fixture\n" for name in [
                "CommaMirror-product-unsigned.apk", "release-status.json", "android-elf.json",
                "sbom.spdx.json", "apk-badging.txt", "lib/x86/libcomma_receiver.so", "licenses/test.txt",
            ]}
            sums = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in files.items())
            for i, altered in enumerate([None, "../outside", "/outside", "lib/x86/../outside",
                                          "lib/x86/extra", "file-symlink", "."]):
                with self.subTest(altered=altered):
                    with zipfile.ZipFile(archive, "w") as z:
                        for name, data in files.items():
                            z.writestr(name, data)
                        z.writestr("SHA256SUMS", sums)
                        if altered:
                            info = zipfile.ZipInfo(altered)
                            if altered == "file-symlink":
                                info.create_system = 3
                                info.external_attr = 0o120777 << 16
                            z.writestr(info, b"no")
                    dest = root / f"out{i}"
                    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
                    with self.assertRaisesRegex(ValueError, "archive SHA"):
                        signed.extract(archive, dest, "0" * 64, "x86")
                    if altered:
                        with self.assertRaises(ValueError):
                            signed.extract(archive, dest, digest, "x86")
                    else:
                        signed.extract(archive, dest, digest, "x86")
                        self.assertEqual((dest / "lib/x86/libcomma_receiver.so").read_bytes(), b"fixture\n")
            self.assertFalse((root / "outside").exists())

    def test_workflow_no_secrets_before_review_and_verify(self):
        text = (ROOT / ".github/workflows/webrtc-signed-candidate.yml").read_text()
        self.assertIn("on:\n  workflow_dispatch:", text)
        self.assertNotIn("pull_request", text)
        self.assertNotIn("contents: write", text)
        self.assertIn("needs: provenance\n    environment: android-release", text)
        before, secret_stage = text.split("- name: Sign parked-test APK and verify signer", 1)
        self.assertNotIn("secrets.", before)
        self.assertEqual(before.count("python3 -m scripts.webrtc_signed_ci environment"), 2)
        self.assertIn("python3 -m scripts.intake_webrtc_product_candidate", before)
        for suffix in ("KEYSTORE_BASE64", "STORE_PASSWORD", "KEY_ALIAS", "KEY_PASSWORD"):
            self.assertEqual(secret_stage.count("secrets.ANDROID_SIGNING_" + suffix), 1)
        self.assertNotIn("gh release", text)
        self.assertNotIn("git push", text)
        self.assertNotIn("secrets.", text.split("actions/upload-artifact@", 1)[1])


if __name__ == "__main__":
    unittest.main()
