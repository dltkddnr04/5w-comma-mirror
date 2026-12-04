"""Stage an unsigned maintained WebRTC APK beside audited build evidence.

This artifact is a CI build candidate only. It is intentionally unsigned and
cannot satisfy the production package preflight or hardware acceptance gates.
"""

import argparse
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import zipfile

from scripts.check_webrtc_aar import MACHINES
from scripts.stage_webrtc_jni_evidence import sha256
from scripts.verify_webrtc_product_candidate import check_apk, check_manifest, check_native

PRODUCT_PACKAGE = "io.github.dltkddnr04.commamirror"
PRODUCT_VERSION = "0.2.0-preview.1"
PRODUCT_VERSION_CODE = 6
RELEASE_EVIDENCE = (
    "product-identity.json", "software-acceptance.json", "hardware-acceptance.json",
    "update-and-rollback.json",
)


def verify_unsigned(apk):
    if apk.is_symlink() or not apk.is_file() or not 0 < apk.stat().st_size <= 128 * 1024 * 1024:
        raise ValueError("Candidate APK is missing or exceeds the package bound")
    with zipfile.ZipFile(apk) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("Candidate APK contains duplicate ZIP entries")
        if any(name.upper().startswith("META-INF/") for name in names):
            raise ValueError("Product candidate must not contain signing metadata")
        with apk.open("rb") as stream:
            if archive.start_dir >= 16:
                stream.seek(archive.start_dir - 16)
                if stream.read(16) == b"APK Sig Block 42":
                    raise ValueError("Product candidate must not contain an APK signing block")
        required = {"AndroidManifest.xml", "classes.dex"}
        if not required <= set(names):
            raise ValueError("Candidate APK is missing its manifest or DEX")


def verify_checksums(root):
    sums = root / "SHA256SUMS"
    if sums.is_symlink() or not sums.is_file():
        raise ValueError("Audited JNI artifact lacks SHA256SUMS")
    observed = set()
    for line in sums.read_text(encoding="ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9._/-]+)", line)
        if not match:
            raise ValueError("Malformed source artifact checksum list")
        digest, relative = match.groups()
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or relative in observed or relative == "SHA256SUMS":
            raise ValueError("Unsafe or duplicate source artifact path")
        observed.add(relative)
        target = root / path
        cursor = root
        linked = False
        for part in path.parts:
            cursor = cursor / part
            linked = linked or cursor.is_symlink()
        if linked or not target.is_file() or sha256(target) != digest:
            raise ValueError(f"Audited source artifact checksum mismatch: {relative}")
    required = {"release-status.json", "sbom.spdx.json", "android-elf.json", "libcomma_receiver.so"}
    if not required <= observed or not any(name.startswith("licenses/") for name in observed):
        raise ValueError("Audited source artifact is missing native audit or notices")


def product_sbom(source, abi, commit, apk_digest):
    result = deepcopy(source)
    if (result.get("spdxVersion") != "SPDX-2.3" or not result.get("packages") or
            result["packages"][0].get("SPDXID") != "SPDXRef-Diagnostic" or
            not result.get("relationships")):
        raise ValueError("Audited SPDX inventory is incomplete")
    result["name"] = f"comma-mirror-{abi}-unsigned-product-candidate"
    result["documentNamespace"] = f"https://github.com/dltkddnr04/5w-comma-mirror/sbom/{apk_digest}"
    package = result["packages"][0]
    package.update({
        "name": "Comma Mirror maintained WebRTC product candidate (unsigned)",
        "SPDXID": "SPDXRef-ProductCandidate",
        "versionInfo": commit,
        "checksums": [{"algorithm": "SHA256", "checksumValue": apk_digest}],
    })
    for relationship in result["relationships"]:
        if relationship.get("spdxElementId") == "SPDXRef-Diagnostic":
            relationship["spdxElementId"] = "SPDXRef-ProductCandidate"
        if relationship.get("relatedSpdxElement") == "SPDXRef-Diagnostic":
            relationship["relatedSpdxElement"] = "SPDXRef-ProductCandidate"
    return result


def stage(args):
    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        raise ValueError("Expected an exact checked-out source commit")
    if (args.version, args.version_code) != (PRODUCT_VERSION, PRODUCT_VERSION_CODE):
        raise ValueError("Candidate identity and version must match the checked-in CI contract")
    if args.output.exists() or args.output.is_symlink():
        raise FileExistsError("Candidate output directory must be new")
    source = args.jni_artifact
    if source.is_symlink() or not source.is_dir():
        raise ValueError("Audited native artifact directory is missing")
    verify_checksums(source)
    status = json.loads((source / "release-status.json").read_text(encoding="utf-8"))
    if (status.get("classification"), status.get("release_eligible"), status.get("source_commit")) != (
            "unsigned-diagnostic", False, args.commit):
        raise ValueError("Native artifact is not the same-run audited diagnostic output")
    native = source / "libcomma_receiver.so"
    report = source / "android-elf.json"
    check_manifest(args.manifest)
    check_native(native, report, args.abi)
    tools = args.android_tools
    badging = subprocess.check_output([str(tools / "aapt2"), "dump", "badging", str(args.apk)],
                                      text=True, timeout=30)
    check_apk(args.apk, native, args.abi, args.version, args.version_code, badging)
    verify_unsigned(args.apk)

    source_sbom = json.loads((source / "sbom.spdx.json").read_text(encoding="utf-8"))
    output = args.output
    output.mkdir(parents=True)
    shutil.copyfile(args.apk, output / "CommaMirror-product-unsigned.apk")
    abi_dir = output / "lib" / args.abi
    abi_dir.mkdir(parents=True)
    shutil.copyfile(native, abi_dir / native.name)
    shutil.copyfile(report, output / report.name)
    (output / "apk-badging.txt").write_text(badging + "\n", encoding="utf-8")
    shutil.copytree(source / "licenses", output / "licenses")
    apk_digest = sha256(output / "CommaMirror-product-unsigned.apk")
    (output / "sbom.spdx.json").write_text(json.dumps(
        product_sbom(source_sbom, args.abi, args.commit, apk_digest), indent=2, sort_keys=True) + "\n",
        encoding="utf-8")
    (output / "release-status.json").write_text(json.dumps({
        "schema": 1,
        "classification": "unsigned-product-candidate",
        "source_commit": args.commit,
        "package": PRODUCT_PACKAGE,
        "version": args.version,
        "version_code": args.version_code,
        "abi": args.abi,
        "apk_sha256": apk_digest,
        "release_eligible": False,
        "production_preflight": "blocked-unsigned-no-release-certificate",
        "required_product_evidence": list(RELEASE_EVIDENCE),
    }, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    with (output / "SHA256SUMS").open("x", encoding="ascii") as sums:
        for path in sorted(output.rglob("*")):
            if path.is_file() and path.name != "SHA256SUMS":
                sums.write(f"{sha256(path)}  {path.relative_to(output).as_posix()}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("apk", "manifest", "jni-artifact", "android-tools", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--version-code", type=int, required=True)
    parser.add_argument("--abi", choices=MACHINES, required=True)
    args = parser.parse_args()
    try:
        stage(args)
        print("UNSIGNED_WEBRTC_PRODUCT_CANDIDATE_STAGED")
    except (OSError, ValueError, json.JSONDecodeError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(2, f"Product candidate staging rejected: {error}\n")


if __name__ == "__main__":
    main()
