"""Offline fail-closed tests for the proposed-preview assembler.

These fixtures are explicitly test-only. They exercise rejection and hashing
helpers only; no fixture can create a production proposal manifest.
"""

import hashlib
import io
import json
from pathlib import Path
import struct
import tarfile
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from scripts import check_webrtc_release_evidence as evidence_gate
from scripts import propose_webrtc_prerelease as proposal
from scripts import stage_webrtc_product_candidate as product_candidate
from scripts import webrtc_signed_ci as signed_ci


SOURCE_SHA = "0123456789abcdef0123456789abcdef01234567"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def build_sender_fixture(root, *, marker=False):
    contents = {name: (b"test-only fixture " + name.encode("ascii"))
                for name in proposal.SENDER_ASSETS if name != "SHA256SUMS"}
    contents["SOURCE-SHA"] = (SOURCE_SHA + "\n").encode("ascii")
    if marker:
        contents["README.txt"] += b"\nCOMMA_TEST_FIXTURE\n"
    contents["SHA256SUMS"] = "".join(
        f"{sha(value)}  {name}\n" for name, value in sorted(contents.items())
    ).encode("ascii")
    artifact = root / "synthetic-sender-artifact.zip"
    with zipfile.ZipFile(artifact, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in contents.items():
            archive.writestr(name, content)
    digest = sha(artifact.read_bytes())
    return artifact, digest


class PreviewProposalTests(unittest.TestCase):
    def test_launcher_release_disposition_is_explicit_and_target_scoped(self):
        declaration = proposal.hmgapi_launcher_disposition()
        self.assertEqual(declaration["status"], "not-included")
        self.assertEqual(declaration["target"], {
            "product": ["NEEV.KOR."], "firmware": ["260902"],
        })
        self.assertEqual(declaration["vehicle_map_status"], "mapped_not_vehicle_verified")

    def test_hmg_preview_request_requires_every_explicit_input(self):
        args = SimpleNamespace(include_hmgapi_launcher=False)
        self.assertEqual(proposal.assemble_hmgapi_launcher(args), {})
        args = SimpleNamespace(include_hmgapi_launcher=True)
        with self.assertRaisesRegex(ValueError, "requires signed module, external SHA-256"):
            proposal.assemble_hmgapi_launcher(args)
        args = SimpleNamespace(include_hmgapi_launcher=False, hmgapi_signed_mod=Path("signed.zip"))
        with self.assertRaisesRegex(ValueError, "require --include-hmgapi-launcher"):
            proposal.assemble_hmgapi_launcher(args)

    def test_explicit_hmg_preview_uses_existing_verified_package_path(self):
        args = SimpleNamespace(
            include_hmgapi_launcher=True,
            hmgapi_signed_mod=Path("immutable-signed-mod.zip"),
            hmgapi_signed_mod_sha256="a" * 64,
            hmgapi_sdk_archive=Path("hmgapi-sdk-1.1.0.zip"),
            hmgapi_author_uuid="11111111-1111-8111-8111-111111111111",
        )
        expected = {"hmgapi-comma-mirror-0.1.2.zip": b"synthetic test archive"}
        with patch.object(proposal, "launcher_artifacts", return_value=expected) as builder:
            result = proposal.assemble_hmgapi_launcher(args)
        self.assertEqual(result, expected)
        builder.assert_called_once_with(
            args.hmgapi_signed_mod, args.hmgapi_sdk_archive,
            args.hmgapi_author_uuid, args.hmgapi_signed_mod_sha256,
        )
        disposition = proposal.hmgapi_launcher_disposition(
            included=True, source_sha256=args.hmgapi_signed_mod_sha256,
            asset_names=list(expected),
        )
        self.assertEqual(disposition["status"], "included-and-verified")
        self.assertEqual(disposition["assets"], list(expected))

    def test_proposal_inventory_includes_hmg_module_and_wrappers_only_when_verified(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-hmg-assets-") as temporary:
            root = Path(temporary)
            package_dir = root / "viewer"
            package_dir.mkdir()
            viewer = {}
            for name in proposal.VIEWER_ASSETS:
                path = package_dir / name
                path.write_bytes(("test-only " + name).encode("ascii"))
                viewer[name] = path
            previous_apk = root / "previous.apk"
            previous_apk.write_bytes(b"test-only previous APK")
            launcher = root / "mod.json"
            launcher.write_bytes(b"test-only launcher metadata")
            evidence = root / "evidence"
            evidence.mkdir()
            sender_artifact = root / "sender.zip"
            sender_run = root / "run.json"
            sender_artifacts = root / "artifacts.json"
            for path in (sender_artifact, sender_run, sender_artifacts):
                path.write_bytes(b"test-only input")
            hmg = {
                "hmgapi-comma-mirror-0.1.2.zip": b"test-only signed module fixture",
                "hmgapi-comma-mirror-0.1.2-nemesis-package.zip": b"test-only Manager wrapper",
                "hmgapi-comma-mirror-0.1.2-nemesis.zip": b"test-only USB wrapper",
            }
            args = SimpleNamespace(
                version=product_candidate.PRODUCT_VERSION,
                tag="v" + product_candidate.PRODUCT_VERSION, source_sha=SOURCE_SHA,
                sender_run_id="47200000000", previous_manager_version="0.2.0.1",
                output=root / "proposal.json", package_dir=package_dir,
                previous_apk=previous_apk, launcher=launcher, tools=root / "tools",
                apkanalyzer=root / "apkanalyzer", evidence=evidence, abi="x86",
                version_code=product_candidate.PRODUCT_VERSION_CODE, sender_artifact=sender_artifact,
                sender_artifact_digest="sha256:" + "1" * 64,
                sender_run=sender_run, sender_artifacts=sender_artifacts,
                include_hmgapi_launcher=True,
                hmgapi_signed_mod=root / "signed-mod.zip",
                hmgapi_signed_mod_sha256="2" * 64,
                hmgapi_sdk_archive=root / "hmgapi-sdk.zip",
                hmgapi_author_uuid="11111111-1111-8111-8111-111111111111",
            )
            sender = {"asset_data": {"sender-installer.tar.gz": b"test-only sender"},
                      "status": "synthetic-test-only"}
            with patch.object(proposal, "_repo_state", return_value={"source_sha": SOURCE_SHA}), \
                    patch.object(proposal, "validate_output_location"), \
                    patch.object(proposal, "validate_sender_run_provenance", return_value={"synthetic": True}), \
                    patch.object(proposal, "validate_viewer_asset_directory", return_value=viewer), \
                    patch.object(proposal, "validate_sender_artifact", return_value=sender), \
                    patch.object(proposal, "_run_existing_gates", return_value={"synthetic": "test-only"}), \
                    patch.object(proposal, "_receipt_inventory", return_value={"synthetic": "test-only"}), \
                    patch.object(proposal, "assemble_hmgapi_launcher", return_value=hmg), \
                    patch.object(proposal, "hmgapi_signature_evidence", return_value={"synthetic": True}):
                manifest = proposal.propose(args)
            names = {asset["name"] for asset in manifest["assets"]}
            self.assertTrue(set(hmg) <= names)
            by_name = {asset["name"]: asset for asset in manifest["assets"]}
            for name, data in hmg.items():
                self.assertEqual(by_name[name]["sha256"], sha(data))
            self.assertTrue(all(name in manifest["proposed_sha256sums"]["content"] for name in hmg))
            self.assertEqual(manifest["product_completeness"], "hmgapi_launcher_attached")
            self.assertEqual(manifest["hmgapi_launcher"]["status"], "included-and-verified")
            self.assertFalse(manifest["release_eligible"])

            args.include_hmgapi_launcher = False
            args.hmgapi_signed_mod = None
            args.hmgapi_signed_mod_sha256 = None
            args.hmgapi_sdk_archive = None
            args.hmgapi_author_uuid = None
            with patch.object(proposal, "_repo_state", return_value={"source_sha": SOURCE_SHA}), \
                    patch.object(proposal, "validate_output_location"), \
                    patch.object(proposal, "validate_sender_run_provenance", return_value={"synthetic": True}), \
                    patch.object(proposal, "validate_viewer_asset_directory", return_value=viewer), \
                    patch.object(proposal, "validate_sender_artifact", return_value=sender), \
                    patch.object(proposal, "_run_existing_gates", return_value={"synthetic": "test-only"}), \
                    patch.object(proposal, "_receipt_inventory", return_value={"synthetic": "test-only"}), \
                    patch.object(proposal, "assemble_hmgapi_launcher", return_value={}), \
                    patch.object(proposal, "hmgapi_signature_evidence", return_value=None):
                incomplete = proposal.propose(args)
            self.assertEqual(incomplete["product_completeness"], "incomplete_hmgapi_launcher_omitted")
            self.assertEqual(incomplete["hmgapi_launcher"]["status"], "not-included")

    def test_viewer_checksums_require_exact_inventory_and_match_bytes(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-viewer-") as temp:
            root = Path(temp)
            data = {name: ("test-only " + name).encode() for name in proposal.VIEWER_ASSETS}
            for name, payload in data.items():
                (root / name).write_bytes(payload)
            (root / "SHA256SUMS").write_text("".join(
                f"{sha(payload)}  {name}\n" for name, payload in data.items()), encoding="ascii")
            self.assertEqual(set(proposal.validate_viewer_asset_directory(root)), set(proposal.VIEWER_ASSETS))

            (root / "CommaMirror.apk").write_bytes(b"tampered test fixture")
            with self.assertRaisesRegex(ValueError, "checksum mismatch"):
                proposal.validate_viewer_asset_directory(root)
            (root / "extra.txt").write_text("test-only")
            with self.assertRaisesRegex(ValueError, "unexpected files"):
                proposal.validate_viewer_asset_directory(root)

    def test_sender_artifact_requires_external_digest_and_rejects_fixture_marker(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-sender-") as temp:
            root = Path(temp)
            artifact, digest = build_sender_fixture(root, marker=True)
            with self.assertRaisesRegex(ValueError, "externally supplied GitHub digest"):
                proposal.validate_sender_artifact(
                    artifact, "sha256:" + "0" * 64, "47200000000", SOURCE_SHA)
            with self.assertRaisesRegex(ValueError, "Synthetic test fixtures"):
                proposal.validate_sender_artifact(
                    artifact, "sha256:" + digest, "47200000000", SOURCE_SHA)

    def test_synthetic_complete_input_stops_before_any_proposal_is_written(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-no-release-") as temp:
            root = Path(temp)
            package = root / "package"
            package.mkdir()
            payloads = {name: b"synthetic fixture " + name.encode()
                        for name in proposal.VIEWER_ASSETS}
            for name, payload in payloads.items():
                (package / name).write_bytes(payload)
            (package / "SHA256SUMS").write_text("".join(
                f"{sha(payload)}  {name}\n" for name, payload in payloads.items()), encoding="ascii")
            artifact, digest = build_sender_fixture(root, marker=True)
            output = root / "proposal.json"
            args = SimpleNamespace(
                version=product_candidate.PRODUCT_VERSION,
                tag="v" + product_candidate.PRODUCT_VERSION, source_sha=SOURCE_SHA,
                sender_run_id="47200000000", previous_manager_version="0.2.0.1",
                output=output, package_dir=package, evidence=root / "evidence",
                previous_apk=root / "previous.apk", launcher=root / "launcher",
                tools=root / "tools", apkanalyzer=root / "apkanalyzer", abi="x86",
                version_code=product_candidate.PRODUCT_VERSION_CODE, sender_artifact=artifact,
                sender_artifact_digest="sha256:" + digest,
                sender_run=root / "run.json", sender_artifacts=root / "artifacts.json",
            )
            args.evidence.mkdir()
            for path in (args.previous_apk, args.launcher, args.tools,
                         args.apkanalyzer, args.sender_run, args.sender_artifacts):
                path.write_text("test fixture", encoding="utf-8")
            with patch.object(proposal, "_repo_state", return_value={"source_sha": SOURCE_SHA}), \
                    patch.object(proposal, "validate_sender_run_provenance", return_value={"synthetic": True}):
                with self.assertRaisesRegex(ValueError, "Synthetic test fixtures"):
                    proposal.propose(args)
            self.assertFalse(output.exists())

    def test_sender_provenance_binds_successful_main_run_and_unique_artifact(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-provenance-") as temp:
            root = Path(temp)
            repo = {"id": signed_ci.REPOSITORY_ID, "full_name": signed_ci.REPOSITORY}
            run = {
                "id": 47200000000, "workflow_id": signed_ci.WORKFLOW_ID,
                "path": signed_ci.WORKFLOW_PATH, "event": "push",
                "head_branch": "main", "head_sha": SOURCE_SHA,
                "status": "completed", "conclusion": "success",
                "repository": repo, "head_repository": repo,
            }
            digest = "sha256:" + "a" * 64
            artifact = {
                "id": 80, "name": "webrtc-sender-stage-unsigned",
                "expired": False, "size_in_bytes": 4096, "digest": digest,
                "workflow_run": {
                    "id": run["id"], "head_sha": SOURCE_SHA,
                    "head_branch": "main", "repository_id": repo["id"],
                    "head_repository_id": repo["id"],
                },
            }
            run_path, artifacts_path = root / "run.json", root / "artifacts.json"
            run_path.write_text(json.dumps(run), encoding="utf-8")
            artifacts_path.write_text(json.dumps({"artifacts": [artifact]}), encoding="utf-8")
            verified = proposal.validate_sender_run_provenance(
                run_path, artifacts_path, run_id=str(run["id"]), source_sha=SOURCE_SHA,
                artifact_digest=digest,
            )
            self.assertEqual(verified["artifact_id"], artifact["id"])
            for field, value in (("event", "workflow_dispatch"),
                                 ("conclusion", "failure"),
                                 ("head_sha", "f" * 40),
                                 ("head_branch", "other")):
                changed = {**run, field: value}
                run_path.write_text(json.dumps(changed), encoding="utf-8")
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, "successful trusted main push"):
                    proposal.validate_sender_run_provenance(
                        run_path, artifacts_path, run_id=str(run["id"]), source_sha=SOURCE_SHA,
                        artifact_digest=digest,
                    )
            wrong_id = signed_ci.REPOSITORY_ID + 1
            wrong_repo = {**repo, "id": wrong_id}
            wrong_run = {**run, "repository": wrong_repo, "head_repository": wrong_repo}
            wrong_artifact = {**artifact, "workflow_run": {
                **artifact["workflow_run"], "repository_id": wrong_id,
                "head_repository_id": wrong_id,
            }}
            run_path.write_text(json.dumps(wrong_run), encoding="utf-8")
            artifacts_path.write_text(json.dumps({"artifacts": [wrong_artifact]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "successful trusted main push"):
                proposal.validate_sender_run_provenance(
                    run_path, artifacts_path, run_id=str(run["id"]), source_sha=SOURCE_SHA,
                    artifact_digest=digest,
                )
            run_path.write_text(json.dumps(run), encoding="utf-8")
            artifacts_path.write_text(json.dumps({"artifacts": [artifact, artifact]}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "one sender-stage artifact"):
                proposal.validate_sender_run_provenance(
                    run_path, artifacts_path, run_id=str(run["id"]), source_sha=SOURCE_SHA,
                    artifact_digest=digest,
                )

    def test_nested_archive_rejects_path_traversal_and_symlinks(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-tar-") as temp:
            payload = io.BytesIO()
            with tarfile.open(fileobj=payload, mode="w:gz") as archive:
                item = tarfile.TarInfo("stage/../../outside")
                item.size = 1
                archive.addfile(item, io.BytesIO(b"x"))
            with self.assertRaisesRegex(ValueError, "unsafe or duplicate path"):
                proposal._safe_extract_tar(payload.getvalue(), Path(temp) / "out", expected_root="stage")

            payload = io.BytesIO()
            with tarfile.open(fileobj=payload, mode="w:gz") as archive:
                item = tarfile.TarInfo("stage/link")
                item.type = tarfile.SYMTYPE
                item.linkname = "/tmp/outside"
                archive.addfile(item)
            with self.assertRaisesRegex(ValueError, "unsafe or duplicate path"):
                proposal._safe_extract_tar(payload.getvalue(), Path(temp) / "link-out", expected_root="stage")

    def test_installer_sources_match_real_file_only_ci_archive(self):
        def bundle(altered=False):
            blob = io.BytesIO()
            with tarfile.open(fileobj=blob, mode="w:gz") as archive:
                for name in sorted(proposal.INSTALLER_SOURCES):
                    content = (proposal.ROOT / name).read_bytes()
                    if altered and name.endswith(".md"):
                        content = bytes([content[0] ^ 1]) + content[1:]
                    member = tarfile.TarInfo(name)
                    member.size = len(content)
                    archive.addfile(member, io.BytesIO(content))
            return blob.getvalue()
        proposal._validate_installer_sources(bundle())
        with self.assertRaisesRegex(ValueError, "does not match"):
            proposal._validate_installer_sources(bundle(altered=True))

    def test_combined_installer_requires_exact_source_and_stage_manifest(self):
        data = {proposal.BUNDLE_ARCHIVE: b"test-only archive",
                proposal.BUNDLE_DIGEST: b"a" * 64 + b"\n"}
        root = Path("/not-extracted-in-this-binding-test")
        stage_sha = "b" * 64
        verified = {"source_sha": SOURCE_SHA, "stage_manifest_sha256": stage_sha}
        with patch.object(proposal, "_safe_extract_tar") as extract, \
                patch.object(proposal.sender_bundle, "verify", return_value=verified) as verify:
            self.assertEqual(proposal._validate_combined_installer(
                data, root, SOURCE_SHA, stage_sha), "a" * 64)
            extract.assert_called_once_with(data[proposal.BUNDLE_ARCHIVE], root,
                                            expected_root=proposal.BUNDLE_ROOT)
            verify.assert_called_once_with(root / proposal.BUNDLE_ROOT, "a" * 64)
            with self.assertRaisesRegex(ValueError, "exact source and staged payload"):
                proposal._validate_combined_installer(data, root, "c" * 40, stage_sha)
            with self.assertRaisesRegex(ValueError, "exact source and staged payload"):
                proposal._validate_combined_installer(data, root, SOURCE_SHA, "d" * 64)
            bad = {**data, proposal.BUNDLE_DIGEST: b"invalid\n"}
            with self.assertRaisesRegex(ValueError, "manifest digest sidecar"):
                proposal._validate_combined_installer(bad, root, SOURCE_SHA, stage_sha)

    def test_sender_architecture_is_read_from_executable_bytes(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-elf-") as temp:
            binary = Path(temp) / "sender"
            header = bytearray(64)
            header[:7] = b"\x7fELF\x02\x01\x01"
            struct.pack_into("<HHI", header, 16, 2, 183, 1)
            struct.pack_into("<H", header, 52, 64)
            binary.write_bytes(header + b"synthetic-test-body")
            inspected = (f"{binary}:\npath\t{proposal.sender_stager.BUILD_PATH}\n"
                         "\tbuild\tGOOS=linux\n\tbuild\tGOARCH=arm64\n\tbuild\tCGO_ENABLED=0\n"
                         f"\tbuild\tvcs.revision={SOURCE_SHA}\n\tbuild\tvcs.modified=false\n")
            with patch.object(proposal.subprocess, "run") as run:
                run.return_value.stdout = inspected
                result = proposal.validate_linux_arm64_sender(binary, SOURCE_SHA)
            self.assertEqual(result["elf_machine"], "AArch64")
            self.assertEqual(run.call_args.args[0][:3], ["go", "version", "-m"])
            struct.pack_into("<H", header, 18, 40)
            binary.write_bytes(header + b"synthetic-test-body")
            with self.assertRaisesRegex(ValueError, "not a valid Linux ELF64/AArch64"):
                proposal.validate_linux_arm64_sender(binary, SOURCE_SHA)

    def test_native_encoder_provenance_binds_helper_source_abi_and_dependencies(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-native-elf-") as temp:
            stage = Path(temp) / "stage"
            helper = stage / proposal.sender_stager.ENCODER_PATH
            helper.parent.mkdir(parents=True)
            header = bytearray(64)
            header[:7] = b"\x7fELF\x02\x01\x01"
            struct.pack_into("<HHI", header, 16, 2, 183, 1)
            helper.write_bytes(header + b"test-only fake target ELF")
            (stage / proposal.sender_stager.MANIFEST).write_text(json.dumps({
                "encoder_sha256": sha(helper.read_bytes()),
            }), encoding="utf-8")
            source_hash = sha((proposal.ROOT / "native/v4l2_encoder_helper.cc").read_bytes())
            build = (f"source_sha={SOURCE_SHA}\ncompiler=aarch64-linux-gnu-g++\n"
                     "compiler_version=13.3.0\n"
                     f"encoder_source_sha256={source_hash}\n"
                     f"helper_sha256={sha(helper.read_bytes())}\n").encode("ascii")
            data = {
                "ENCODER-BUILD-INFO.txt": build,
                "ENCODER-ELF-HEADER.txt": b"  Class: ELF64\n  Machine: AArch64\n",
                "ENCODER-ELF-NEEDED.txt": b"There is no dynamic section in this file.\n",
            }
            facts = proposal.validate_native_encoder(stage, data, SOURCE_SHA)
            self.assertEqual(facts["elf_machine"], "AArch64")
            self.assertEqual(facts["needed_libraries"], [])

            data["ENCODER-ELF-NEEDED.txt"] = (
                b" 0x00000001 (NEEDED) Shared library: [libstdc++.so.6]\n")
            with self.assertRaisesRegex(ValueError, "unsupported ELF dependency"):
                proposal.validate_native_encoder(stage, data, SOURCE_SHA)
            data["ENCODER-ELF-NEEDED.txt"] = b"There is no dynamic section in this file.\n"
            data["ENCODER-BUILD-INFO.txt"] = build.replace(
                source_hash.encode("ascii"), b"0" * 64)
            with self.assertRaisesRegex(ValueError, "source digest"):
                proposal.validate_native_encoder(stage, data, SOURCE_SHA)

    def test_explicit_synthetic_hardware_receipt_never_passes(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-evidence-") as temp:
            root = Path(temp)
            hardware = root / evidence_gate.GATE_FILES[2]
            hardware.write_text(json.dumps({
                "schema": 1, "synthetic_fixture": True, "results": {},
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Synthetic hardware evidence"):
                proposal.reject_synthetic_hardware_evidence(root)

    def test_hardware_receipt_scan_rejects_traversal_and_symlink_parent(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-receipt-path-") as temp:
            root = Path(temp) / "evidence"
            root.mkdir()
            hardware = root / evidence_gate.GATE_FILES[2]
            hardware.write_text(json.dumps({"results": {
                "x": {"path": "receipts/../../outside.json"},
            }}), encoding="utf-8")
            (Path(temp) / "outside.json").write_text(
                json.dumps({"synthetic_fixture": True}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "outside the evidence directory"):
                proposal.reject_synthetic_hardware_evidence(root)

            (root / "receipts").symlink_to(Path(temp), target_is_directory=True)
            hardware.write_text(json.dumps({"results": {
                "x": {"path": "receipts/outside.json"},
            }}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "resolves outside|symlink"):
                proposal.reject_synthetic_hardware_evidence(root)

    def test_exact_source_and_clean_tree_are_required(self):
        with patch.object(proposal.subprocess, "check_output", side_effect=[SOURCE_SHA + "\n", " M local.py\n"]):
            with self.assertRaisesRegex(ValueError, "clean exact-source checkout"):
                proposal._repo_state(SOURCE_SHA)
        with patch.object(proposal.subprocess, "check_output", side_effect=[SOURCE_SHA + "\n", ""]):
            self.assertEqual(proposal._repo_state(SOURCE_SHA), {
                "source_sha": SOURCE_SHA, "working_tree": "clean",
            })
        with patch.object(proposal.subprocess, "check_output", side_effect=["f" * 40 + "\n", ""]):
            with self.assertRaisesRegex(ValueError, "exact candidate source SHA"):
                proposal._repo_state(SOURCE_SHA)

    def test_only_numbered_preview_tag_is_proposed(self):
        proposal._version_and_tag(product_candidate.PRODUCT_VERSION,
                                  "v" + product_candidate.PRODUCT_VERSION)
        for version, tag in (("0.2.0", "v0.2.0"),
                             ("0.2.0-preview.1", "v0.2.0-preview.2")):
            with self.subTest(version=version, tag=tag), self.assertRaises(ValueError):
                proposal._version_and_tag(version, tag)

    def test_existing_package_and_genuine_evidence_gates_are_invoked(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-gates-") as temp:
            root = Path(temp)
            evidence_dir = root / "evidence"
            evidence_dir.mkdir()
            args = type("Args", (), {
                "evidence": evidence_dir, "package_dir": root,
                "previous_apk": root / "previous.apk", "launcher": root / "launcher",
                "tools": root / "tools", "apkanalyzer": root / "apkanalyzer",
                "source_sha": SOURCE_SHA, "version": product_candidate.PRODUCT_VERSION,
                "version_code": product_candidate.PRODUCT_VERSION_CODE,
                "abi": "x86", "previous_manager_version": "0.2.0.1",
            })()
            required_cases = evidence_gate.cases_for_release(args.version, args.version_code)
            for name in required_cases:
                (evidence_dir / name).write_text("{}\n", encoding="utf-8")
            (evidence_dir / evidence_gate.GATE_FILES[2]).write_text(
                json.dumps({"results": {}}), encoding="utf-8")
            with patch.object(proposal.package_preflight, "check") as package_check, \
                    patch.object(proposal.release_evidence, "check") as release_check:
                hashes = proposal._run_existing_gates(args)
            package_check.assert_called_once()
            release_check.assert_called_once()
            self.assertEqual(set(hashes), set(required_cases))

    def test_manifest_output_is_exclusive_and_private(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-output-") as temp:
            output = Path(temp) / "proposal.json"
            manifest = {"classification": "proposed-prerelease-manifest-only",
                        "release_eligible": False, "publication_authorized": False}
            proposal.write_manifest(output, manifest)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            with self.assertRaisesRegex(ValueError, "new path"):
                proposal.write_manifest(output, manifest)
            with self.assertRaisesRegex(ValueError, "non-publishable"):
                proposal.write_manifest(Path(temp) / "bad.json", {
                    "classification": "proposed-prerelease-manifest-only",
                    "release_eligible": True, "publication_authorized": True,
                })

    def test_output_must_be_outside_checkout_and_all_input_trees(self):
        with tempfile.TemporaryDirectory(prefix="comma-preview-output-location-") as temp:
            root = Path(temp)
            evidence = root / "evidence"
            evidence.mkdir()
            proposal.validate_output_location(root / "proposal.json", (evidence,))
            with self.assertRaisesRegex(ValueError, "outside the source checkout"):
                proposal.validate_output_location(proposal.ROOT / "proposal.json", ())
            with self.assertRaisesRegex(ValueError, "outside the source checkout"):
                proposal.validate_output_location(evidence / "proposal.json", (evidence,))


if __name__ == "__main__":
    unittest.main()
