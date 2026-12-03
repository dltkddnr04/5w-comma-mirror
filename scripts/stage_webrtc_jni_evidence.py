"""Audit and inventory an unsigned diagnostic APK for CI artifact storage."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import zipfile

from scripts.check_webrtc_aar import MACHINES, native_api, unique_read
from scripts.verify_webrtc_release_apk import PACKAGE as PRODUCT_PACKAGE


DIAGNOSTIC_PACKAGE = "io.github.dltkddnr04.commamirror.receiversurfacesmoke"
LIBDATACHANNEL_SHA = "6b1e2e620f1e37f0eafeee702eaea0043cb305fd"
OPENSSL_SHA = "c8bd5a57108599ac650bbae77fcabe3109dab2e8"
SUBMODULES = (
    ("libjuice", "b89c792e3612faf2f12cf35bcc56857313a06be3", "MPL-2.0", "LICENSE", "paullouisageneau/libjuice"),
    ("libsrtp", "24b3bf8f19b6f5ab4cd2bcceb4f4064efca86fd5", "BSD-3-Clause", "LICENSE", "cisco/libsrtp"),
    ("plog", "94899e0b926ac1b0f4750bfbd495167b4a6ae9ef", "MIT", "LICENSE", "SergiusTheBest/plog"),
    ("usrsctp", "fec583d54493f879d2ae44a743423bf8a04371ab", "BSD-3-Clause", "LICENSE.md", "paullouisageneau/usrsctp"),
)
GATE_FILES = ("product-identity.json", "software-acceptance.json",
              "hardware-acceptance.json", "update-and-rollback.json")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def capture(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


def pinned(path, commit):
    if capture("git", "-C", str(path), "rev-parse", "HEAD") != commit:
        raise ValueError(f"Unexpected pinned revision: {path.name}")
    if capture("git", "-C", str(path), "status", "--porcelain", "--ignore-submodules=none"):
        raise ValueError(f"Modified dependency source: {path.name}")


def verify_diagnostic(apk, native, abi, badging):
    if not badging.startswith(f"package: name='{DIAGNOSTIC_PACKAGE}' "):
        raise ValueError("Only the isolated Surface diagnostic package may be staged")
    if re.findall(r"^(?:minSdkVersion|sdkVersion):'(\d+)'$", badging, re.M) != ["19"]:
        raise ValueError("Diagnostic APK must declare API 19")
    if re.findall(r"^native-code:\s*'([^']+)'$", badging, re.M) != [abi]:
        raise ValueError("Diagnostic APK must declare exactly the selected ABI")
    if "application-debuggable" not in badging.splitlines():
        raise ValueError("The staged APK must be the explicitly opted-in diagnostic build")
    if apk.stat().st_size > 128 * 1024 * 1024 or native.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Diagnostic artifact exceeds size bound")
    with zipfile.ZipFile(apk) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or any(name.upper().startswith("META-INF/") and
                name.upper().endswith((".SF", ".RSA", ".DSA", ".EC")) for name in names):
            raise ValueError("Duplicate entries or unexpected APK signing metadata")
        entry = f"lib/{abi}/libcomma_receiver.so"
        if {name for name in names if name.startswith("lib/")} != {entry}:
            raise ValueError("APK must contain one maintained JNI library")
        library = unique_read(archive, entry, 64 * 1024 * 1024)
        if library != native.read_bytes() or native_api(library, abi) != 19:
            raise ValueError("APK JNI payload does not match the audited API 19 library")
        unique_read(archive, "classes.dex", 32 * 1024 * 1024)
        unique_read(archive, "AndroidManifest.xml", 1024 * 1024)
        with apk.open("rb") as stream:
            if archive.start_dir >= 16:
                stream.seek(archive.start_dir - 16)
                if stream.read(16) == b"APK Sig Block 42":
                    raise ValueError("Unexpected APK signing block")


def inventory(out, abi, commit, timestamp, apk_digest, libdatachannel, openssl, ndk):
    licenses = out / "licenses"
    licenses.mkdir()
    components = [
        ("libdatachannel", LIBDATACHANNEL_SHA, "MPL-2.0", libdatachannel / "LICENSE",
         "https://github.com/paullouisageneau/libdatachannel"),
        ("OpenSSL", OPENSSL_SHA, "Apache-2.0", openssl / "LICENSE.txt", "https://github.com/openssl/openssl"),
    ]
    for name, version, license_id, filename, repo in SUBMODULES:
        source = libdatachannel / "deps" / name
        pinned(source, version)
        components.append((name, version, license_id, source / filename, f"https://github.com/{repo}"))
    notices = [path for path in (ndk / "NOTICE", ndk / "NOTICE.toolchain") if path.is_file()]
    if not notices:
        raise ValueError("NDK license notices unavailable")
    for notice in notices:
        shutil.copyfile(notice, licenses / f"ndk-{notice.name}.txt")
    packages = [{
        "name": "Comma Mirror Surface diagnostic", "SPDXID": "SPDXRef-Diagnostic",
        "versionInfo": commit, "downloadLocation": "NOASSERTION", "filesAnalyzed": False,
        "licenseConcluded": "NOASSERTION", "licenseDeclared": "NOASSERTION",
        "copyrightText": "NOASSERTION",
        "checksums": [{"algorithm": "SHA256", "checksumValue": apk_digest}],
    }]
    relationships = [{"spdxElementId": "SPDXRef-DOCUMENT", "relationshipType": "DESCRIBES",
                      "relatedSpdxElement": "SPDXRef-Diagnostic"}]
    for name, version, license_id, original, url in components:
        shutil.copyfile(original, licenses / f"{name}.txt")
        identifier = f"SPDXRef-{name}"
        packages.append({"name": name, "SPDXID": identifier, "versionInfo": version,
                         "downloadLocation": f"git+{url}.git@{version}", "filesAnalyzed": False,
                         "licenseConcluded": "NOASSERTION", "licenseDeclared": license_id,
                         "copyrightText": "NOASSERTION"})
        relationships.append({"spdxElementId": "SPDXRef-Diagnostic",
                              "relationshipType": "STATIC_LINK" if name != "plog" else "DEPENDS_ON",
                              "relatedSpdxElement": identifier})
    packages.append({"name": "Android NDK r25c C++ runtime and toolchain", "SPDXID": "SPDXRef-NDK",
                     "versionInfo": "25.2.9519653", "filesAnalyzed": False,
                     "downloadLocation": "https://dl.google.com/android/repository/android-ndk-r25c-linux.zip",
                     "licenseConcluded": "NOASSERTION", "licenseDeclared": "NOASSERTION",
                     "copyrightText": "NOASSERTION"})
    relationships.append({"spdxElementId": "SPDXRef-Diagnostic", "relationshipType": "STATIC_LINK",
                          "relatedSpdxElement": "SPDXRef-NDK"})
    created = datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"spdxVersion": "SPDX-2.3", "dataLicense": "CC0-1.0", "SPDXID": "SPDXRef-DOCUMENT",
            "name": f"comma-mirror-{abi}-diagnostic",
            "documentNamespace": f"https://github.com/dltkddnr04/5w-comma-mirror/sbom/{apk_digest}",
            "creationInfo": {"created": created, "creators": ["Tool: stage_webrtc_jni_evidence.py"]},
            "packages": packages, "relationships": relationships}


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def stage(args):
    pinned(args.libdatachannel, LIBDATACHANNEL_SHA)
    pinned(args.openssl, OPENSSL_SHA)
    android_tools = args.sdk / "build-tools/35.0.0"
    badging = capture(str(android_tools / "aapt2"), "dump", "badging", str(args.apk))
    verify_diagnostic(args.apk, args.native, args.abi, badging)
    elf = json.loads(args.elf_report.read_text())
    if (elf.get("abi"), elf.get("native_api"), elf.get("sha256")) != (args.abi, 19, sha256(args.native)):
        raise ValueError("Missing matching JNI audit")
    commit = capture("git", "rev-parse", "HEAD")
    timestamp = int(capture("git", "show", "-s", "--format=%ct", commit))
    args.output.mkdir()
    apk_name = "receiver-surface-fixture-unsigned.apk"
    shutil.copyfile(args.apk, args.output / apk_name)
    shutil.copyfile(args.native, args.output / "libcomma_receiver.so")
    shutil.copyfile(args.elf_report, args.output / "android-elf.json")
    (args.output / "apk-badging.txt").write_text(badging + "\n", encoding="utf-8")
    write_json(args.output / "sbom.spdx.json", inventory(args.output, args.abi, commit, timestamp,
               sha256(args.apk), args.libdatachannel, args.openssl, args.ndk))
    write_json(args.output / "release-status.json", {
        "schema": 1, "classification": "unsigned-diagnostic", "source_commit": commit,
        "package": DIAGNOSTIC_PACKAGE, "expected_product_package": PRODUCT_PACKAGE,
        "release_eligible": False, "required_product_evidence": list(GATE_FILES),
    })
    with (args.output / "SHA256SUMS").open("x", encoding="ascii") as sums:
        for path in sorted(args.output.rglob("*")):
            if path.is_file() and path.name != "SHA256SUMS":
                sums.write(f"{sha256(path)}  {path.relative_to(args.output).as_posix()}\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("apk", "native", "elf-report", "libdatachannel", "openssl", "ndk", "sdk", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--abi", choices=MACHINES, required=True)
    try:
        stage(parser.parse_args())
    except (OSError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(2, f"Diagnostic evidence rejected: {error}\n")
