import hashlib
import io
from pathlib import Path
import re
import tempfile
import unittest
from copy import deepcopy
import zipfile

from scripts import webrtc_signed_ci as signed

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
RUN_ID = 44
REPO_ID = signed.REPOSITORY_ID
HMG_ARTIFACT_ID = 92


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

    def hmg_source(self, *, module=b"synthetic-envelope-only", extra=None):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(signed.HMG_MODULE_MEMBER, module)
            for name, payload in (extra or {}).items():
                archive.writestr(name, payload)
        data = buffer.getvalue()
        artifact = {
            "id": HMG_ARTIFACT_ID, "name": signed.HMG_ARTIFACT_NAME,
            "size_in_bytes": len(data), "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
            "expired": False,
            "workflow_run": {
                "id": RUN_ID, "repository_id": REPO_ID, "head_repository_id": REPO_ID,
                "head_branch": "main", "head_sha": SHA,
            },
        }
        run = {
            "id": RUN_ID, "event": "push", "head_branch": "main", "head_sha": SHA,
            "status": "completed", "conclusion": "success",
            "repository": {"id": REPO_ID, "full_name": signed.REPOSITORY},
            "head_repository": {"id": REPO_ID, "full_name": signed.REPOSITORY},
        }
        return artifact, run, data, module

    def test_exact_run_and_artifact_only(self):
        self.assertEqual(self.gate(), (22, SHA + "b" * 24))
        for key, value in (("id", 0), ("workflow_id", 1), ("path", "another.yml"),
                           ("event", "pull_request"), ("event", "workflow_dispatch"),
                           ("head_branch", "development"), ("head_sha", "b" * 40),
                           ("status", "in_progress"), ("conclusion", "failure"),
                           ("head_repository", {"id": REPO_ID, "full_name": "fork/mirror"}),
                           ("repository", {"id": REPO_ID, "full_name": "dltkddnr04/5w-comma-mirror"}),
                           ("head_repository", {"id": REPO_ID, "full_name": "dltkddnr04/5w-comma-mirror"}),
                           ("repository", {"id": 999, "full_name": signed.REPOSITORY})):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.gate(run={**self.run, key: value})
        for key, value in (("expired", True), ("workflow_run", {"id": 23}), ("digest", None),
                           ("name", "webrtc-product-unsigned-api19-armeabi-v7a"), ("size_in_bytes", 2**29)):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.gate(items=[{**self.artifact, key: value}])
        with self.assertRaises(ValueError):
            self.gate(items=[self.artifact, self.artifact], total=2)
        for untrusted_id in (77, REPO_ID + 1):
            with self.subTest(repo_id=untrusted_id), self.assertRaisesRegex(ValueError, "provenance inputs"):
                signed.provenance(self.run, {"total_count": 1, "artifacts": [self.artifact]},
                                  run_id=RUN_ID, repo_id=untrusted_id, sha=SHA, abi="x86")

    def test_workflow_jobs_are_bound_to_transferred_canonical_repository(self):
        signed_workflow = (ROOT / ".github/workflows/webrtc-signed-candidate.yml").read_text()
        sender_workflow = (ROOT / ".github/workflows/webrtc-jni-validation.yml").read_text()
        self.assertEqual((signed.REPOSITORY, signed.REPOSITORY_ID, signed.WORKFLOW_ID),
                         ("narupilot/mirror", 1480218178, 440267118))
        for name in ("provenance", "sign", "launcher_attachments"):
            job = re.search(rf"(?ms)^  {name}:\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
                            signed_workflow).group(1)
            self.assertIn("github.repository == 'narupilot/mirror'", job)
            self.assertIn("github.repository_id == '1480218178'", job)
            self.assertIn("github.event_name == 'workflow_dispatch'", job)
            self.assertIn("github.ref == 'refs/heads/main'", job)
            guard = re.search(r"(?m)^\s+if: (.*)$", job).group(1)
            self.assertNotIn("dltkddnr04/5w-comma-mirror", guard)
        sender_job = re.search(
            r"(?ms)^  sender-stage:\n(.*?)(?=^  [A-Za-z0-9_-]+:\n|\Z)",
            sender_workflow).group(1)
        self.assertIn("github.repository == 'narupilot/mirror'", sender_job)
        self.assertIn("github.repository_id == '1480218178'", sender_job)
        self.assertIn("github.event_name == 'push'", sender_job)
        self.assertIn("github.ref == 'refs/heads/main'", sender_job)
        sender_guard = re.search(r"(?m)^\s+if: (.*)$", sender_job).group(1)
        self.assertNotIn("dltkddnr04/5w-comma-mirror", sender_guard)
        self.assertIn("github.com/dltkddnr04/5w-comma-mirror/webrtc/cmd/mirror-integration", sender_job)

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

    def test_hmg_source_artifact_requires_same_repo_successful_main_run(self):
        artifact, run, _, _ = self.hmg_source()
        self.assertEqual(signed.hmg_artifact_run_id(artifact, artifact_id=HMG_ARTIFACT_ID,
                                                    repo_id=REPO_ID), RUN_ID)
        for artifact_id, repo_id in ((0, REPO_ID), (HMG_ARTIFACT_ID, 0),
                                     (HMG_ARTIFACT_ID, 77), (HMG_ARTIFACT_ID, REPO_ID + 1)):
            with self.subTest(artifact_id=artifact_id, repo_id=repo_id), self.assertRaises(ValueError):
                signed.hmg_artifact_run_id(artifact, artifact_id=artifact_id, repo_id=repo_id)
        bad_artifacts = (
            {**artifact, "id": HMG_ARTIFACT_ID + 1},
            {**artifact, "name": "other-artifact"},
            {**artifact, "expired": True},
            {**artifact, "digest": "sha256:not-a-digest"},
            {**artifact, "workflow_run": {**artifact["workflow_run"], "repository_id": REPO_ID + 1}},
            {**artifact, "workflow_run": {**artifact["workflow_run"], "head_repository_id": REPO_ID + 1}},
            {**artifact, "workflow_run": {**artifact["workflow_run"], "head_branch": "feature"}},
        )
        for bad in bad_artifacts:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                signed.hmg_artifact_run_id(bad, artifact_id=HMG_ARTIFACT_ID, repo_id=REPO_ID)
        bad_runs = (
            {**run, "status": "in_progress"},
            {**run, "conclusion": "failure"},
            {**run, "event": "pull_request"},
            {**run, "head_branch": "feature"},
            {**run, "head_sha": "b" * 40},
            {**run, "repository": {"id": REPO_ID + 1, "full_name": signed.REPOSITORY}},
            {**run, "head_repository": {"id": REPO_ID + 1, "full_name": "fork/mirror"}},
            {**run, "repository": {"id": REPO_ID, "full_name": "dltkddnr04/5w-comma-mirror"}},
            {**run, "head_repository": {"id": REPO_ID, "full_name": "dltkddnr04/5w-comma-mirror"}},
        )
        for bad in bad_runs:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                signed.extract_hmg_module(
                    artifact, bad, Path("unused"), artifact_id=HMG_ARTIFACT_ID, repo_id=REPO_ID,
                    expected_module_sha256="a" * 64, destination=Path("unused-out"),
                )

    def test_hmg_exact_member_outer_and_inner_hashes(self):
        artifact, run, outer, module = self.hmg_source()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "source.zip"
            archive.write_bytes(outer)
            output = root / "module"
            self.assertEqual(signed.extract_hmg_module(
                artifact, run, archive, artifact_id=HMG_ARTIFACT_ID, repo_id=REPO_ID,
                expected_module_sha256=hashlib.sha256(module).hexdigest(), destination=output,
            ), signed.HMG_MODULE_MEMBER)
            self.assertEqual((output / signed.HMG_MODULE_MEMBER).read_bytes(), module)
            self.assertEqual(output.stat().st_mode & 0o777, 0o700)
            self.assertEqual((output / signed.HMG_MODULE_MEMBER).stat().st_mode & 0o777, 0o600)

            wrong_outer = root / "wrong-outer.zip"
            wrong_outer.write_bytes(outer + b"x")
            with self.assertRaisesRegex(ValueError, "outer artifact SHA-256"):
                signed.extract_hmg_module(
                    artifact, run, wrong_outer, artifact_id=HMG_ARTIFACT_ID, repo_id=REPO_ID,
                    expected_module_sha256=hashlib.sha256(module).hexdigest(), destination=root / "bad-outer",
                )
            with self.assertRaisesRegex(ValueError, "maintainer-pinned digest"):
                signed.extract_hmg_module(
                    artifact, run, archive, artifact_id=HMG_ARTIFACT_ID, repo_id=REPO_ID,
                    expected_module_sha256="0" * 64, destination=root / "bad-inner",
                )
            with self.assertRaisesRegex(ValueError, "maintainer-pinned HMG module SHA-256"):
                signed.extract_hmg_module(
                    artifact, run, archive, artifact_id=HMG_ARTIFACT_ID, repo_id=REPO_ID,
                    expected_module_sha256="", destination=root / "missing-digest",
                )
            self.assertFalse((root / "missing-digest").exists())

    def test_hmg_zip_rejects_extra_duplicate_unsafe_and_oversized_entries(self):
        module = b"fixture"
        cases = (
            self.hmg_source(extra={"extra.txt": b"x"}),
            self.hmg_source(extra={"../escape": b"x"}),
            self.hmg_source(module=b"x" * (signed.HMG_MODULE_LIMIT + 1)),
        )
        for index, (_, run, outer, payload) in enumerate(cases):
            artifact, _, _, _ = cases[index]
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                archive = root / "source.zip"
                archive.write_bytes(outer)
                with self.subTest(index=index), self.assertRaises(ValueError):
                    signed.extract_hmg_module(
                        artifact, run, archive, artifact_id=HMG_ARTIFACT_ID, repo_id=REPO_ID,
                        expected_module_sha256=hashlib.sha256(payload).hexdigest(),
                        destination=root / "output",
                    )
                self.assertFalse((root / "output").exists())

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "duplicate.zip"
            with zipfile.ZipFile(archive, "w") as output:
                output.writestr(signed.HMG_MODULE_MEMBER, b"first")
                output.writestr(signed.HMG_MODULE_MEMBER, b"second")
            artifact, run, _, _ = self.hmg_source()
            artifact = {**artifact, "digest": "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest()}
            with self.assertRaisesRegex(ValueError, "exactly the named module ZIP"):
                signed.extract_hmg_module(
                    artifact, run, archive, artifact_id=HMG_ARTIFACT_ID, repo_id=REPO_ID,
                    expected_module_sha256=hashlib.sha256(b"first").hexdigest(),
                    destination=root / "output",
                )
            self.assertFalse((root / "output").exists())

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

    def test_optional_hmg_job_is_explicit_default_off_and_after_protected_sign(self):
        text = (ROOT / ".github/workflows/webrtc-signed-candidate.yml").read_text()
        self.assertIn("include_hmgapi_launcher:", text)
        self.assertRegex(text, r"(?s)include_hmgapi_launcher:.*?default: false.*?type: boolean")
        self.assertNotRegex(text, r"(?m)^\s+(?:hmgapi_artifact_id|hmgapi_module_sha256|hmgapi_url):")
        self.assertEqual(signed.HMG_ARTIFACT_NAME, "hmgapi-signed-mod-0.1.2")
        self.assertEqual(signed.HMG_MODULE_MEMBER, "comma-mirror-0.1.2.zip")
        attachments = text[text.index("  launcher_attachments:"):]
        self.assertIn("needs: sign", attachments)
        self.assertIn("inputs.include_hmgapi_launcher == true", attachments)
        self.assertIn("needs.sign.result == 'success'", attachments)
        self.assertIn("vars.HMGAPI_SIGNED_MOD_ARTIFACT_ID", attachments)
        self.assertIn("vars.HMGAPI_SIGNED_MOD_SHA256", attachments)
        self.assertIn("independently reviewed module SHA-256 repository variables", attachments)
        self.assertIn('[[ "$ABI" == \'armeabi-v7a\' ]] ', attachments)
        self.assertIn("scripts.webrtc_signed_ci hmg-extract", attachments)
        self.assertIn("launcher/package.py", attachments)
        self.assertNotIn("secrets.", attachments)
        self.assertNotIn("gh release", attachments)


if __name__ == "__main__":
    unittest.main()
