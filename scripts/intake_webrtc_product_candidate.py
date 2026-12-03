"""Read-only structural intake for one externally pinned unsigned candidate bundle.

This checks bundle consistency, not artifact authenticity. Obtain --source-sha
from trusted CI/source provenance, never from the bundle's own metadata.
"""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.check_webrtc_aar import MACHINES
from scripts.stage_webrtc_product_candidate import PRODUCT_PACKAGE, RELEASE_EVIDENCE, verify_unsigned
from scripts.verify_webrtc_product_candidate import check_apk, check_manifest_root, check_native
from scripts.verify_webrtc_release_apk import release_version


APK_NAME = "CommaMirror-product-unsigned.apk"
STATUS_NAME = "release-status.json"
REPORT_NAME = "android-elf.json"
SBOM_NAME = "sbom.spdx.json"
MAX_TOTAL_BYTES = 256 * 1024 * 1024
STATUS_KEYS = {
    "schema", "classification", "source_commit", "package", "version", "version_code",
    "abi", "apk_sha256", "release_eligible", "production_preflight", "required_product_evidence",
}
ELF_REPORT_KEYS = {"abi", "native_api", "sha256", "needed", "optional_weak_imports", "jni_exports"}
CHECKSUM_LINE = re.compile(r"([0-9a-f]{64})  ([A-Za-z0-9._+/-]+)\Z")


def _no_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON object contains a duplicate key")
        result[key] = value
    return result


def _read_json(path, label):
    try:
        return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_no_duplicate_json_keys)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"{label} is not valid UTF-8 JSON") from error


def digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def inventory(bundle, abi):
    if bundle.is_symlink() or not bundle.is_dir():
        raise ValueError("bundle must be an extracted regular directory")
    seen_files, seen_dirs = set(), set()
    total = 0
    for base, dirs, files in os.walk(bundle, followlinks=False):
        here = Path(base)
        for name in dirs:
            path = here / name
            relative = path.relative_to(bundle).as_posix()
            if path.is_symlink():
                raise ValueError("bundle contains a symlink")
            seen_dirs.add(relative)
        for name in files:
            path = here / name
            relative = path.relative_to(bundle).as_posix()
            if path.is_symlink() or not path.is_file():
                raise ValueError("bundle contains a symlink or special file")
            size = path.stat().st_size
            total += size
            if total > MAX_TOTAL_BYTES:
                raise ValueError("bundle exceeds the total size limit")
            if relative == APK_NAME and size > 128 * 1024 * 1024:
                raise ValueError("candidate APK exceeds the size limit")
            if relative == "lib/{}/libcomma_receiver.so".format(abi) and size > 64 * 1024 * 1024:
                raise ValueError("receiver library exceeds the size limit")
            if relative in {STATUS_NAME, REPORT_NAME, SBOM_NAME, "apk-badging.txt"} and size > 4 * 1024 * 1024:
                raise ValueError("candidate metadata file exceeds the size limit")
            if relative.startswith("licenses/") and size > 8 * 1024 * 1024:
                raise ValueError("license notice exceeds the size limit")
            if relative not in {APK_NAME, STATUS_NAME, REPORT_NAME, SBOM_NAME,
                                "apk-badging.txt", "SHA256SUMS",
                                f"lib/{abi}/libcomma_receiver.so"} and not re.fullmatch(
                                    r"licenses/[A-Za-z0-9._+-]+\.txt", relative):
                raise ValueError("bundle contains a missing-ABI or unexpected file")
            seen_files.add(relative)

    allowed_dirs = {"lib", f"lib/{abi}", "licenses"}
    if seen_dirs != allowed_dirs:
        raise ValueError("bundle directory layout is incomplete or contains unexpected paths")
    if not any(name.startswith("licenses/") for name in seen_files):
        raise ValueError("bundle has no license notices")
    required = {APK_NAME, STATUS_NAME, REPORT_NAME, SBOM_NAME, "apk-badging.txt", "SHA256SUMS",
                f"lib/{abi}/libcomma_receiver.so"}
    if not required <= seen_files:
        raise ValueError("bundle is missing required candidate files")
    return seen_files


def verify_checksums(bundle, files):
    sums_path = bundle / "SHA256SUMS"
    if sums_path.stat().st_size > 1024 * 1024:
        raise ValueError("checksum manifest exceeds the size limit")
    listed = {}
    try:
        lines = sums_path.read_text(encoding="ascii").splitlines()
    except UnicodeDecodeError as error:
        raise ValueError("checksum manifest is not ASCII") from error
    for line in lines:
        match = CHECKSUM_LINE.fullmatch(line)
        if not match:
            raise ValueError("malformed checksum entry")
        checksum, name = match.groups()
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts or name == "SHA256SUMS" or name in listed:
            raise ValueError("unsafe or duplicate checksum path")
        listed[name] = checksum
    expected_names = files - {"SHA256SUMS"}
    if set(listed) != expected_names:
        raise ValueError("checksum manifest does not exactly cover the bundle")
    for name, expected in listed.items():
        if digest(bundle / name) != expected:
            raise ValueError(f"checksum mismatch: {name}")


def verify_status(bundle, args, apk_hash):
    status = _read_json(bundle / STATUS_NAME, "release status")
    if not isinstance(status, dict) or set(status) != STATUS_KEYS:
        raise ValueError("release status has missing or unexpected claims")
    if (status.get("schema") != 1 or type(status.get("schema")) is not int or
            status.get("classification") != "unsigned-product-candidate" or
            status.get("release_eligible") is not False or
            status.get("production_preflight") != "blocked-unsigned-no-release-certificate"):
        raise ValueError("bundle is not explicitly blocked as an unsigned candidate")
    if status.get("source_commit") != args.source_sha:
        raise ValueError("bundle source commit differs from the externally supplied source SHA")
    if (status.get("package"), status.get("version"), status.get("version_code"), status.get("abi")) != (
            PRODUCT_PACKAGE, args.version, args.version_code, args.abi):
        raise ValueError("bundle identity, version or ABI differs from the requested intake")
    if status.get("apk_sha256") != apk_hash:
        raise ValueError("release status APK digest does not match the APK bytes")
    if status.get("required_product_evidence") != list(RELEASE_EVIDENCE):
        raise ValueError("candidate evidence gate declaration changed")
    return status


def verify_sbom(bundle, source_sha, apk_hash, abi):
    sbom = _read_json(bundle / SBOM_NAME, "SPDX inventory")
    if not isinstance(sbom, dict):
        raise ValueError("SPDX inventory must be a JSON object")
    def has_release_eligible_claim(value):
        if isinstance(value, dict):
            return any((key.lower().replace("-", "_") in {"release_eligible", "releaseeligible"}
                        and item is True) or has_release_eligible_claim(item)
                       for key, item in value.items())
        if isinstance(value, list):
            return any(has_release_eligible_claim(item) for item in value)
        return False
    if has_release_eligible_claim(sbom):
        raise ValueError("SPDX inventory contains a release-eligible claim")
    packages = sbom.get("packages")
    if (sbom.get("spdxVersion") != "SPDX-2.3" or not isinstance(packages, list) or not packages or
            not isinstance(packages[0], dict) or
            packages[0].get("SPDXID") != "SPDXRef-ProductCandidate" or
            packages[0].get("versionInfo") != source_sha or
            packages[0].get("checksums") != [{"algorithm": "SHA256", "checksumValue": apk_hash}] or
            sbom.get("name") != f"comma-mirror-{abi}-unsigned-product-candidate"):
        raise ValueError("SPDX source, ABI or APK digest binding differs from the requested intake")


def inspect(bundle, args):
    if not re.fullmatch(r"[0-9a-f]{40}", args.source_sha):
        raise ValueError("expected a full lowercase 40-character source commit SHA")
    release_version(args.version)
    if type(args.version_code) is not int or args.version_code <= 5:
        raise ValueError("version code must advance past the prior development viewer")
    if args.abi not in MACHINES:
        raise ValueError("unsupported candidate ABI")

    files = inventory(bundle, args.abi)
    verify_checksums(bundle, files)
    apk = bundle / APK_NAME
    native = bundle / f"lib/{args.abi}/libcomma_receiver.so"
    apk_hash = digest(apk)
    verify_status(bundle, args, apk_hash)
    verify_sbom(bundle, args.source_sha, apk_hash, args.abi)

    report_path = bundle / REPORT_NAME
    report = _read_json(report_path, "ELF audit report")
    if not isinstance(report, dict) or set(report) != ELF_REPORT_KEYS:
        raise ValueError("ELF audit report has missing or unexpected fields")
    check_native(native, report_path, args.abi)
    verify_unsigned(apk)

    actual_badging = subprocess.check_output(
        [str(args.aapt2), "dump", "badging", str(apk)], text=True, timeout=30)
    recorded_badging = (bundle / "apk-badging.txt").read_text(encoding="utf-8").strip()
    if actual_badging.strip() != recorded_badging:
        raise ValueError("recorded APK metadata differs from Android SDK inspection")
    check_apk(apk, native, args.abi, args.version, args.version_code, actual_badging)
    manifest = subprocess.check_output(
        [str(args.apkanalyzer), "manifest", "print", str(apk)], text=True, timeout=30)
    check_manifest_text(manifest)
    return {"result": "unsigned-candidate-structure-pass", "release_eligible": False,
            "source_sha_matched_external_input": True,
            "note": "Checksums detect accidental changes, not authenticity; verify CI artifact provenance separately."}


def check_manifest_text(text):
    try:
        root = ET.fromstring(text)
    except ET.ParseError as error:
        raise ValueError("Android manifest inspection returned malformed XML") from error
    if root.tag != "manifest":
        raise ValueError("APK manifest root is invalid")
    check_manifest_root(root, compiled=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True, help="one extracted unsigned product candidate")
    parser.add_argument("--source-sha", required=True, help="exact source SHA from trusted external provenance")
    parser.add_argument("--version", required=True, help="intended product version")
    parser.add_argument("--version-code", required=True, type=int, help="intended product version code")
    parser.add_argument("--abi", choices=tuple(MACHINES), required=True)
    parser.add_argument("--aapt2", type=Path, required=True)
    parser.add_argument("--apkanalyzer", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        report = inspect(args.bundle, args)
    except (OSError, ValueError, ET.ParseError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        print(f"candidate intake rejected: {error}", file=sys.stderr)
        return 2
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
