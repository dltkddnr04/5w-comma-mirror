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
