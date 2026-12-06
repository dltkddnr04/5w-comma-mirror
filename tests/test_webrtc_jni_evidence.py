import hashlib
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import check_webrtc_release_evidence as release
from scripts import check_webrtc_jni_elf as elf
from scripts import stage_webrtc_jni_evidence as staging


def library(api=19):
    elf = bytearray(92)
    elf[:7] = b"\x7fELF\x01\x01\x01"
    struct.pack_into("<HH", elf, 16, 3, 3)
    struct.pack_into("<I", elf, 32, 52)
    struct.pack_into("<HH", elf, 46, 40, 1)
    struct.pack_into("<I", elf, 56, 7)
    struct.pack_into("<II", elf, 68, 92, 24)
    return elf + struct.pack("<III8sI", 8, 4, 1, b"Android\0", api)


class JniEvidenceTests(unittest.TestCase):
    def test_elf_audit_allows_only_named_optional_weak_imports(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            native = root / "libcomma_receiver.so"
            native.write_bytes(library())
            exports = {elf.JNI_PREFIX + suffix for suffix in ("open", "offer", "answer", "poll", "destroy")}
            imports = {"socket", "getentropy"}

            def symbols(_readelf, binary, undefined=False):
                if binary != native:
                    return {"socket"}
                return imports if undefined else exports

            fixture = {
                "run": lambda _tool, mode, _binary: (
                    "  (NEEDED) Shared library: [libc.so]\n  (HASH)" if mode == "--dynamic" else ""),
                "symbols": symbols,
                "optional_android_imports": lambda *_: {"getentropy"},
            }
            with patch.dict(elf.REFERENCE, fixture):
                result = elf.inspect(native, root, "x86")
                self.assertEqual(result["sha256"], staging.sha256(native))
                self.assertEqual(result["optional_weak_imports"], ["getentropy"])
                imports.add("api21_only")
                with self.assertRaisesRegex(ValueError, "api21_only"):
                    elf.inspect(native, root, "x86")

    def test_validate_diagnostic_and_reject_product_or_signed_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            native = root / "libcomma_receiver.so"
            native.write_bytes(library())
            apk = root / "fixture.apk"
            with zipfile.ZipFile(apk, "w") as package:
                package.writestr("AndroidManifest.xml", "fixture")
                package.writestr("classes.dex", "fixture")
                package.writestr("lib/x86/libcomma_receiver.so", library())
            badging = f"package: name='{staging.DIAGNOSTIC_PACKAGE}' versionCode='1'\n"
            badging += "sdkVersion:'19'\nnative-code: 'x86'\napplication-debuggable"
            staging.verify_diagnostic(apk, native, "x86", badging)
            with self.assertRaisesRegex(ValueError, "isolated Surface"):
                staging.verify_diagnostic(apk, native, "x86", badging.replace(
                    staging.DIAGNOSTIC_PACKAGE, staging.PRODUCT_PACKAGE))
            native.write_bytes(library(21))
            with self.assertRaisesRegex(ValueError, "JNI payload"):
                staging.verify_diagnostic(apk, native, "x86", badging)
            native.write_bytes(library())
            with zipfile.ZipFile(apk, "a") as package:
                package.writestr("META-INF/TEST.SF", "fixture")
            with self.assertRaisesRegex(ValueError, "signing metadata"):
                staging.verify_diagnostic(apk, native, "x86", badging)

    def test_evidence_is_required_bound_and_checked_by_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binding = {"source_commit": "a" * 40, "apk_sha256": "b" * 64}
            with self.assertRaisesRegex(ValueError, "Missing"):
                release.check_receipts(root, binding)
            receipt = root / "receipts" / "fixture.txt"
            receipt.parent.mkdir()
            receipt.write_text("Synthetic parser test receipt only", encoding="utf-8")
            evidence = {"outcome": "pass", "path": "receipts/fixture.txt",
                        "sha256": hashlib.sha256(receipt.read_bytes()).hexdigest()}
            for name, cases in release.CASES.items():
                document = {"schema": 1, "binding": binding, "reviewer": "host-test",
                            "results": dict.fromkeys(cases, evidence),
                            "environment": "parked-gen5w-and-comma-four"}
                (root / name).write_text(json.dumps(document), encoding="utf-8")
            release.check_receipts(root, binding)
            with self.assertRaisesRegex(ValueError, "binding"):
                release.check_receipts(root, dict(binding, apk_sha256="c" * 64))
            receipt.write_text("changed", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "altered"):
                release.check_receipts(root, binding)

    def test_preview_clean_install_matrix_is_exact_and_beta_update_gate_is_unchanged(self):
        def write_matrix(root, cases, binding, evidence):
            for name, required in cases.items():
                document = {"schema": 1, "binding": binding, "reviewer": "host-test",
                            "results": dict.fromkeys(required, evidence),
                            "environment": "parked-gen5w-and-comma-four"}
                (root / name).write_text(json.dumps(document), encoding="utf-8")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            receipt = root / "receipts" / "fixture.txt"
            receipt.parent.mkdir()
            receipt.write_text("Synthetic parser test receipt only", encoding="utf-8")
            result = {"outcome": "pass", "path": "receipts/fixture.txt",
                      "sha256": hashlib.sha256(receipt.read_bytes()).hexdigest()}
            preview_binding = {
                "source_commit": "a" * 40, "apk_sha256": "b" * 64,
                "previous_apk_sha256": "c" * 64, "launcher_sha256": "d" * 64,
                "certificate_sha256": "e" * 64, "abi": "armeabi-v7a",
                "version": release.PREVIEW_VERSION,
                "version_code": release.PREVIEW_VERSION_CODE,
            }
            preview_cases = release.cases_for_release(
                preview_binding["version"], preview_binding["version_code"])
            self.assertIn("clean_install_gen5w_from_nemesis", preview_cases[release.GATE_FILES[0]])
            self.assertIn("clean_install_sender_on_comma_four", preview_cases[release.GATE_FILES[0]])
            self.assertNotIn("install_from_nemesis", preview_cases[release.GATE_FILES[0]])
            self.assertIn("unapproved_upgrade_rejected", preview_cases[release.GATE_FILES[3]])
            self.assertIn("original_settings_preserved_on_reject", preview_cases[release.GATE_FILES[3]])
            self.assertIn("sender_reboot_recovery", preview_cases[release.GATE_FILES[3]])
            self.assertIn("sender_reboot_auto_start", preview_cases[release.GATE_FILES[3]])
            self.assertIn("dhcp_wifi_recovery", preview_cases[release.GATE_FILES[3]])
            self.assertIn("parked_four_feed_playback", preview_cases[release.GATE_FILES[2]])
            self.assertIn("fps_and_end_to_end_latency", preview_cases[release.GATE_FILES[2]])
            self.assertIn("fresh_install_failure_rollback", preview_cases[release.GATE_FILES[3]])
            self.assertIn("fresh_install_removal", preview_cases[release.GATE_FILES[3]])
            write_matrix(root, preview_cases, preview_binding, result)
            release.check_receipts(root, preview_binding)

            old_update_results = dict.fromkeys(release.CASES[release.GATE_FILES[3]], result)
            update_document = json.loads((root / release.GATE_FILES[3]).read_text(encoding="utf-8"))
            update_document["results"] = old_update_results
            (root / release.GATE_FILES[3]).write_text(json.dumps(update_document), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "acceptance cases"):
                release.check_receipts(root, preview_binding)

            beta_binding = dict(preview_binding, version="0.2.0", version_code=8)
            beta_cases = release.cases_for_release(beta_binding["version"], beta_binding["version_code"])
            self.assertIs(beta_cases, release.CASES)
            self.assertIn("update_without_uninstall", beta_cases[release.GATE_FILES[3]])
            self.assertIn("connection_settings_preserved", beta_cases[release.GATE_FILES[3]])
            write_matrix(root, beta_cases, beta_binding, result)
            release.check_receipts(root, beta_binding)

            preview_update_results = dict.fromkeys(preview_cases[release.GATE_FILES[3]], result)
            update_document = json.loads((root / release.GATE_FILES[3]).read_text(encoding="utf-8"))
            update_document["results"] = preview_update_results
            (root / release.GATE_FILES[3]).write_text(json.dumps(update_document), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "acceptance cases"):
                release.check_receipts(root, beta_binding)

    def test_hardware_provenance_checks_content_before_filename(self):
        for data in (
            b'{"kind":"performance-observation-check","status":"passed"}',
            b'{"hardwareAcceptance":"not-assessed"}',
            b'{"provenance":"synthetic"}\n{"event":"shown"}\n',
            b'{"test_fixture":true}',
        ):
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, "hardware acceptance"):
                release.reject_nonhardware_receipt(data, ".txt")
        release.reject_nonhardware_receipt(
            b'{"provenance":"parked-operator-observed"}\n{"event":"shown"}\n', ".txt")

    def test_clean_install_profile_is_pinned_to_current_preview_artifact_identity(self):
        self.assertIs(release.cases_for_release(release.PREVIEW_VERSION,
                                                release.PREVIEW_VERSION_CODE),
                      release.PREVIEW_CLEAN_INSTALL_CASES)
        self.assertIs(release.cases_for_release("0.2.0-preview.1", 6), release.CASES)
        self.assertIs(release.cases_for_release("0.2.0-preview.3", 8), release.CASES)
        self.assertIs(release.cases_for_release("0.2.0", 8), release.CASES)

    def test_next_preview_requires_exact_published_preview_one_reference(self):
        valid = ("package: name='io.github.dltkddnr04.commamirror' "
                 "versionCode='6' versionName='0.2.0-preview.1'\n")
        release.check_previous_reference(valid, release.PREVIEW_VERSION,
                                         release.PREVIEW_VERSION_CODE)
        invalid = (
            valid.replace("versionCode='6'", "versionCode='5'"),
            valid.replace("0.2.0-preview.1", "0.2.0-preview.0"),
            valid.replace("versionCode='6'", "versionCode='7'"),
            valid.replace("io.github.dltkddnr04.commamirror", "other.package"),
            valid + valid,
        )
        for badging in invalid:
            with self.subTest(badging=badging), self.assertRaises(ValueError):
                release.check_previous_reference(badging, release.PREVIEW_VERSION,
                                                 release.PREVIEW_VERSION_CODE)
        # Outside the exact clean-install candidate, retain the generic lower-version rule.
        release.check_previous_reference(valid, "0.2.0", 8)

    def test_inventory_copies_notices_and_records_static_pins(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            upstream, openssl, ndk, output = (root / name for name in ("upstream", "openssl", "ndk", "out"))
            for folder in (upstream, openssl, ndk, output):
                folder.mkdir()
            (upstream / "LICENSE").write_text("test upstream license")
            (openssl / "LICENSE.txt").write_text("test OpenSSL license")
            (ndk / "NOTICE.toolchain").write_text("test NDK notice")
            for name, _, _, filename, _ in staging.SUBMODULES:
                source = upstream / "deps" / name
                source.mkdir(parents=True)
                (source / filename).write_text(f"test {name} license")
            with patch.object(staging, "pinned") as pin:
                inventory = staging.inventory(output, "x86", "a" * 40, 1, "b" * 64, upstream, openssl, ndk)
            self.assertEqual(pin.call_count, len(staging.SUBMODULES))
            versions = {package["name"]: package["versionInfo"] for package in inventory["packages"]}
            self.assertEqual(versions["OpenSSL"], staging.OPENSSL_SHA)
            self.assertEqual(versions["libdatachannel"], staging.LIBDATACHANNEL_SHA)
            self.assertTrue((output / "licenses/ndk-NOTICE.toolchain.txt").exists())
