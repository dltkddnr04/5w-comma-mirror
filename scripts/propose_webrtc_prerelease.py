"""Validate local WebRTC preview inputs and write a proposal manifest only.

This command never signs, copies assets, tags a commit, or publishes a release.
The sender artifact digest and source SHA must be supplied independently from
the trusted Actions run metadata; archive checksums alone are not provenance.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile

from scripts import check_webrtc_release_evidence as release_evidence
from scripts import preflight_webrtc_manager_package as package_preflight
from scripts import stage_webrtc_sender as sender_stager
from scripts import webrtc_signed_ci as signed_ci
from scripts import verify_webrtc_sender_bundle as sender_bundle
from scripts.package import launcher_artifacts
from scripts.verify_webrtc_release_apk import PACKAGE, release_version
from launcher.package import SDK_SHA256, SDK_VERSION, TARGET_SYSTEM, signed_entries


ROOT = Path(__file__).resolve().parents[1]
VIEWER_ASSETS = ("CommaMirror.apk", "comma.mirror.zip", "comma.mirror-usb.zip")
SENDER_ASSETS = (
    "BUILD-INFO.txt", "ELF-HEADER.txt", "README.txt", "SOURCE-SHA", "SHA256SUMS",
    "STAGE-MANIFEST-SHA256", "ENCODER-BUILD-INFO.txt", "ENCODER-ELF-HEADER.txt",
    "ENCODER-ELF-NEEDED.txt", "comma-mirror-webrtc-sender-unsigned.tar.gz",
    "comma-mirror-webrtc-installer-sources.tar.gz",
    "comma-mirror-webrtc-sender-installer-unsigned.tar.gz", "SENDER-BUNDLE-MANIFEST-SHA256",
)
SENDER_ARCHIVE = "comma-mirror-webrtc-sender-unsigned.tar.gz"
INSTALLER_ARCHIVE = "comma-mirror-webrtc-installer-sources.tar.gz"
BUNDLE_ARCHIVE = "comma-mirror-webrtc-sender-installer-unsigned.tar.gz"
BUNDLE_DIGEST = "SENDER-BUNDLE-MANIFEST-SHA256"
BUNDLE_ROOT = "comma-mirror-webrtc-sender"
INSTALLER_SOURCES = {
    "scripts/install_webrtc_sender.py",
    "scripts/stage_webrtc_sender.py",
    "docs/webrtc-sender-installation.md",
}
MAX_APK = 128 * 1024 * 1024
MAX_PACKAGE = 256 * 1024 * 1024
MAX_SENDER_ARTIFACT = 160 * 1024 * 1024
MAX_SENDER_EXPANDED = 128 * 1024 * 1024
MAX_INNER_TAR = 96 * 1024 * 1024
MAX_TAR_MEMBERS = 1024
MAX_PROVENANCE_BYTES = 1024 * 1024
SHA_LINE = re.compile(r"([0-9a-f]{64})  ([A-Za-z0-9._/-]+)\Z")
SOURCE_SHA = re.compile(r"[0-9a-f]{40}\Z")
RUN_ID = re.compile(r"[1-9][0-9]{0,18}\Z")
TEST_FIXTURE_SENTINEL = b"COMMA_TEST_FIXTURE"


def hmgapi_launcher_disposition(*, included: bool = False, source_sha256: str | None = None,
                                asset_names: list[str] | None = None,
                                signature_evidence: dict | None = None) -> dict:
    """Describe whether the separately signed launcher was verified and assembled."""
    return {
        "status": "included-and-verified" if included else "not-included",
        "target": {
            "product": list(TARGET_SYSTEM["product"]),
            "firmware": list(TARGET_SYSTEM["firmware"]),
        },
        "vehicle_map_status": "mapped_not_vehicle_verified",
        "signed_module_sha256": source_sha256,
        "assets": sorted(asset_names or []),
        "signature_evidence": signature_evidence,
        "reason": (
            "The protected candidate workflow does not supply a pre-signed HMG-API module; "
            "this proposal is incomplete without the separately authorized launcher artifacts."
            if not included else
            "The supplied module digest, exact target manifest, author signature and pinned SDK were verified. "
            "Vehicle application remains unverified."
        ),
    }


def hmgapi_signature_evidence(args, included: bool) -> dict | None:
    if not included:
        return None
    source = args.hmgapi_signed_mod
    payload = _read_limited(source, 4 * 1024 * 1024, "signed HMG-API module")
    actual_digest = hashlib.sha256(payload).hexdigest()
    if actual_digest != args.hmgapi_signed_mod_sha256:
        raise ValueError("HMG-API module changed after its SDK signature verification")
    entries = signed_entries(payload)
    return {
        "author_uuid": args.hmgapi_author_uuid,
        "sdk_version": SDK_VERSION,
        "sdk_sha256": SDK_SHA256,
        "mod_json_sha256": hashlib.sha256(entries["mod.json"]).hexdigest(),
        "signature_manifest_sha256": hashlib.sha256(entries["META-HMGAPI/manifest.json"]).hexdigest(),
        "signature_sha256": hashlib.sha256(entries["META-HMGAPI/signature"]).hexdigest(),
    }


def assemble_hmgapi_launcher(args) -> dict[str, bytes]:
    """Build HMG attachments only after an explicit request and complete pinned inputs."""
    requested = bool(getattr(args, "include_hmgapi_launcher", False))
    names = (
        "hmgapi_signed_mod", "hmgapi_signed_mod_sha256",
        "hmgapi_sdk_archive", "hmgapi_author_uuid",
    )
    values = tuple(getattr(args, name, None) for name in names)
    if not requested:
        if any(value is not None for value in values):
            raise ValueError("HMG-API inputs require --include-hmgapi-launcher")
        return {}
    if any(value is None for value in values):
        raise ValueError(
            "HMG-API launcher inclusion requires signed module, external SHA-256, pinned SDK and author UUID"
        )
    return launcher_artifacts(
        values[0], values[2], values[3], values[1],
    )


def _regular_file(path: Path, limit: int, label: str) -> Path:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must be a regular, non-symlink file")
    if path.stat().st_size <= 0 or path.stat().st_size > limit:
        raise ValueError(f"{label} is empty or exceeds its size bound")
    return path


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_limited(path: Path, limit: int, label: str) -> bytes:
    _regular_file(path, limit, label)
    data = path.read_bytes()
    if len(data) > limit:
        raise ValueError(f"{label} grew beyond its size bound")
    return data


def _checksums(path: Path, expected: set[str]) -> dict[str, str]:
    raw = _read_limited(path, 64 * 1024, "SHA256SUMS")
    try:
        lines = raw.decode("ascii").splitlines()
    except UnicodeError as error:
        raise ValueError("SHA256SUMS must be ASCII") from error
    values = {}
    for line in lines:
        match = SHA_LINE.fullmatch(line)
        if not match:
            raise ValueError("Malformed SHA256SUMS entry")
        digest, name = match.groups()
        if name in values:
            raise ValueError("Duplicate SHA256SUMS entry")
        values[name] = digest
    if set(values) != expected:
        raise ValueError("SHA256SUMS inventory differs from the fixed release asset set")
    return values


def validate_viewer_asset_directory(root: Path) -> dict[str, Path]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Viewer package directory must be a real directory")
    expected = set(VIEWER_ASSETS) | {"SHA256SUMS"}
    observed = {entry.name for entry in root.iterdir()}
    if observed != expected:
        raise ValueError("Viewer package directory has missing or unexpected files")
    limits = {"CommaMirror.apk": MAX_APK,
              "comma.mirror.zip": MAX_PACKAGE,
              "comma.mirror-usb.zip": MAX_PACKAGE}
    assets = {}
    for name in VIEWER_ASSETS:
        path = _regular_file(root / name, limits[name], name)
        assets[name] = path
    checksums = _checksums(root / "SHA256SUMS", set(VIEWER_ASSETS))
    for name, path in assets.items():
        if sha256_file(path) != checksums[name]:
            raise ValueError(f"Viewer asset checksum mismatch: {name}")
    return assets


def _artifact_members(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    members = archive.infolist()
    if len(members) != len(SENDER_ASSETS) or len({member.filename for member in members}) != len(members):
        raise ValueError("Sender Actions artifact has duplicate or unexpected entries")
    if sum(member.file_size for member in members) > MAX_SENDER_EXPANDED:
        raise ValueError("Sender Actions artifact expands beyond its total size bound")
    observed = {}
    for member in members:
        if member.filename not in SENDER_ASSETS or member.is_dir():
            raise ValueError("Sender Actions artifact inventory differs from the fixed CI output")
        mode = (member.external_attr >> 16) & 0xFFFF
        file_type = stat.S_IFMT(mode)
        if file_type not in (0, stat.S_IFREG):
            raise ValueError("Sender Actions artifact contains a non-regular file")
        limit = MAX_INNER_TAR if member.filename.endswith(".tar.gz") else 1024 * 1024
        if member.file_size <= 0 or member.file_size > limit:
            raise ValueError("Sender Actions artifact entry is empty or oversized")
        observed[member.filename] = member
    if set(observed) != set(SENDER_ASSETS):
        raise ValueError("Sender Actions artifact is missing a required file")
    return observed


def reject_synthetic_hardware_evidence(root: Path) -> None:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Release evidence must be a real directory")
    hardware_name = release_evidence.GATE_FILES[2]
    document = release_evidence.read_json(root / hardware_name)
    if document.get("synthetic_fixture") is True or document.get("test_fixture") is True:
        raise ValueError("Synthetic hardware evidence cannot satisfy the production proposal gate")
    results = document.get("results")
    if not isinstance(results, dict):
        raise ValueError("Hardware evidence results are missing")
    for item in results.values():
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise ValueError("Hardware receipt path is invalid")
        relative = item["path"]
        receipt_path = PurePosixPath(relative)
        if (receipt_path.is_absolute() or not receipt_path.parts
                or receipt_path.parts[0] != "receipts" or ".." in receipt_path.parts
                or receipt_path.as_posix() != relative or "\\" in relative):
            raise ValueError("Hardware receipt path is outside the evidence directory")
        receipt = root / relative
        try:
            receipt.resolve(strict=True).relative_to(root.resolve(strict=True))
        except (OSError, ValueError) as error:
            raise ValueError("Hardware receipt resolves outside the evidence directory") from error
        if receipt.parent.is_symlink() or receipt.is_symlink():
            raise ValueError("Hardware receipt path cannot traverse a symlink")
        data = _read_limited(receipt, 16 * 1024 * 1024, "hardware acceptance receipt")
        if TEST_FIXTURE_SENTINEL in data:
            raise ValueError("Synthetic test fixture cannot satisfy a hardware acceptance case")
        if receipt.suffix == ".json":
            try:
                parsed = json.loads(data.decode("utf-8"))
            except (UnicodeError, json.JSONDecodeError) as error:
                raise ValueError("Hardware JSON receipt is invalid") from error
            if isinstance(parsed, dict) and (parsed.get("synthetic_fixture") is True
                                             or parsed.get("test_fixture") is True):
                raise ValueError("Synthetic hardware evidence cannot satisfy the production proposal gate")


def _safe_extract_tar(data: bytes, destination: Path, *, expected_root: str | None,
                      max_total: int = MAX_INNER_TAR) -> set[str]:
    if len(data) > max_total:
        raise ValueError("Nested sender archive exceeds its size bound")
    observed = set()
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            members = archive.getmembers()
            if not members or len(members) > MAX_TAR_MEMBERS:
                raise ValueError("Nested sender archive has an invalid member count")
            for member in members:
                name = member.name.rstrip("/")
                relative = PurePosixPath(name)
                if (not name or relative.is_absolute() or ".." in relative.parts
                        or relative.as_posix() != name or "\\" in name or "\x00" in name
                        or (expected_root is not None and relative.parts[0] != expected_root)
                        or name in observed or not (member.isdir() or member.isfile())):
                    raise ValueError("Nested sender archive contains an unsafe or duplicate path")
                if member.isfile():
                    total += member.size
                    if member.size <= 0 or total > max_total:
                        raise ValueError("Nested sender archive exceeds its expanded size bound")
                observed.add(name)
            destination.mkdir(mode=0o700)
            for member in members:
                name = member.name.rstrip("/")
                target = destination.joinpath(*PurePosixPath(name).parts)
                if member.isdir():
                    target.mkdir(mode=member.mode & 0o777, parents=True, exist_ok=True)
                    target.chmod(member.mode & 0o777)
                    continue
                if not target.parent.is_dir():
                    raise ValueError("Nested sender archive file has no declared parent directory")
                incoming = archive.extractfile(member)
                if incoming is None:
                    raise ValueError("Nested sender archive member cannot be read")
                with incoming, target.open("xb") as outgoing:
                    shutil.copyfileobj(incoming, outgoing, length=1024 * 1024)
                if target.stat().st_size != member.size:
                    raise ValueError("Nested sender archive member length changed")
                target.chmod(member.mode & 0o777)
    except (tarfile.TarError, OSError) as error:
        raise ValueError("Nested sender archive is invalid") from error
    return observed


def _validate_installer_sources(data: bytes) -> None:
    # The CI archive contains exactly three file entries and no directory members.
    # Compare the sources directly without extracting anything to disk.
    if not 0 < len(data) <= 4 * 1024 * 1024:
        raise ValueError("Sender installer-source archive exceeds its size bound")
    names = set()
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for member in archive:
                relative = member.name
                if relative not in INSTALLER_SOURCES or relative in names or not member.isfile():
                    raise ValueError("Sender installer-source archive differs from its fixed file list")
                trusted = _read_limited(ROOT / relative, 4 * 1024 * 1024, "trusted installer source")
                if member.size != len(trusted):
                    raise ValueError(f"Installer source does not match the exact source tree: {relative}")
                source = archive.extractfile(member)
                if source is None or source.read(len(trusted) + 1) != trusted:
                    raise ValueError(f"Installer source does not match the exact source tree: {relative}")
                names.add(relative)
    except (tarfile.TarError, OSError) as error:
        raise ValueError("Sender installer-source archive is invalid") from error
    if names != INSTALLER_SOURCES:
        raise ValueError("Sender installer-source archive differs from its fixed file list")


def validate_linux_arm64_sender(binary: Path, source_sha: str) -> dict[str, str]:
    """Inspect the staged executable itself, not only its provenance sidecars."""
    data = _read_limited(binary, sender_stager.MAX_BINARY_BYTES, "staged sender executable")
    if (len(data) < 64 or data[:7] != b"\x7fELF\x02\x01\x01"
            or int.from_bytes(data[16:18], "little") not in (2, 3)
            or int.from_bytes(data[18:20], "little") != 183
            or int.from_bytes(data[20:24], "little") != 1
            or int.from_bytes(data[52:54], "little") != 64):
        raise ValueError("Staged sender executable is not a valid Linux ELF64/AArch64 binary")
    try:
        inspected = subprocess.run(["go", "version", "-m", str(binary)], check=True,
                                  capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("Go tool is required to inspect the staged sender build metadata") from error
    records = {line.strip() for line in inspected.splitlines()[1:]}
    expected = {
        f"path\t{sender_stager.BUILD_PATH}", "build\tGOOS=linux",
        "build\tGOARCH=arm64", "build\tCGO_ENABLED=0",
        f"build\tvcs.revision={source_sha}", "build\tvcs.modified=false",
    }
    if not expected <= records:
        raise ValueError("Staged sender executable build info does not match the exact Linux ARM64 source")
    return {"elf_class": "ELF64", "elf_machine": "AArch64",
            "go_build_source_sha": source_sha}


def validate_native_encoder(stage: Path, data: dict[str, bytes], source_sha: str) -> dict[str, str]:
    """Bind the native V4L2 helper bytes and build evidence to this exact source.

    These checks prove package shape and CI provenance fields, not that the
    MSM VIDC driver or the target's C runtime will run the helper.
    """
    helper = stage / sender_stager.ENCODER_PATH
    helper_bytes = _read_limited(helper, sender_stager.MAX_ENCODER_BYTES,
                                 "staged native V4L2 helper")
    sender_stager.validate_encoder_bytes(helper_bytes)

    build_raw = data["ENCODER-BUILD-INFO.txt"]
    try:
        build_lines = build_raw.decode("ascii").splitlines()
    except UnicodeError as error:
        raise ValueError("Native helper build information must be ASCII") from error
    build_info = {}
    for line in build_lines:
        if "=" not in line:
            raise ValueError("Native helper build information is malformed")
        key, value = line.split("=", 1)
        if key in build_info or not value:
            raise ValueError("Native helper build information has duplicate or empty fields")
        build_info[key] = value
    expected_keys = {"source_sha", "compiler", "compiler_version",
                     "encoder_source_sha256", "helper_sha256"}
    if set(build_info) != expected_keys:
        raise ValueError("Native helper build information has an unexpected field inventory")
    if (build_info["source_sha"] != source_sha
            or build_info["compiler"] != "aarch64-linux-gnu-g++"
            or not re.fullmatch(r"[0-9][A-Za-z0-9.+~:-]{0,63}", build_info["compiler_version"])):
        raise ValueError("Native helper build information does not match the pinned target toolchain/source")
    expected_source_hash = sha256_file(ROOT / "native/v4l2_encoder_helper.cc")
    if build_info["encoder_source_sha256"] != expected_source_hash:
        raise ValueError("Native helper source digest differs from the exact source checkout")
    helper_hash = hashlib.sha256(helper_bytes).hexdigest()
    if build_info["helper_sha256"] != helper_hash:
        raise ValueError("Native helper build digest differs from the staged executable")
    manifest = json.loads((stage / sender_stager.MANIFEST).read_text(encoding="utf-8"))
    if manifest.get("encoder_sha256") != helper_hash:
        raise ValueError("Native helper digest differs from its stage ownership manifest")

    header = data["ENCODER-ELF-HEADER.txt"].decode("utf-8", errors="strict")
    if (not re.search(r"(?m)^\s*Class:\s*ELF64\s*$", header)
            or not re.search(r"(?m)^\s*Machine:\s*AArch64\s*$", header)):
        raise ValueError("Native helper build is not a verified ELF64/AArch64 target")
    needed = data["ENCODER-ELF-NEEDED.txt"].decode("utf-8", errors="strict")
    allowed_libraries = {"libc.so.6", "libm.so.6", "librt.so.1", "libpthread.so.0",
                         "ld-linux-aarch64.so.1"}
    parsed_dependencies = []
    for line in needed.splitlines():
        if "NEEDED" not in line:
            continue
        match = re.search(r"\(NEEDED\).*Shared library: \[([^\]]+)\]", line)
        if not match:
            raise ValueError("Native helper ELF dependency report is malformed")
        library = match.group(1)
        if library not in allowed_libraries:
            raise ValueError(f"Native helper has an unsupported ELF dependency: {library}")
        parsed_dependencies.append(library)
    if len(parsed_dependencies) != len(set(parsed_dependencies)):
        raise ValueError("Native helper ELF dependency report contains duplicates")
    if re.search(r"libstdc\+\+|libgcc_s", needed):
        raise ValueError("Native helper must not depend on dynamic C++ runtime libraries")
    return {"helper_sha256": helper_hash, "compiler": build_info["compiler"],
            "compiler_version": build_info["compiler_version"],
            "source_sha": source_sha, "encoder_source_sha256": expected_source_hash,
            "elf_class": "ELF64", "elf_machine": "AArch64",
            "needed_libraries": parsed_dependencies}


def _validate_combined_installer(data: dict[str, bytes], root: Path,
                                 source_sha: str, stage_manifest_sha: str) -> str:
    digest_bytes = data[BUNDLE_DIGEST]
    if not re.fullmatch(rb"[0-9a-f]{64}\n", digest_bytes):
        raise ValueError("Invalid combined installer manifest digest sidecar")
    digest = digest_bytes[:-1].decode("ascii")
    _safe_extract_tar(data[BUNDLE_ARCHIVE], root, expected_root=BUNDLE_ROOT)
    facts = sender_bundle.verify(root / BUNDLE_ROOT, digest)
    if facts["source_sha"] != source_sha or facts["stage_manifest_sha256"] != stage_manifest_sha:
        raise ValueError("Combined installer differs from the exact source and staged payload")
    return digest


def validate_sender_artifact(artifact: Path, expected_digest: str, run_id: str, source_sha: str) -> dict:
    if not SOURCE_SHA.fullmatch(source_sha):
        raise ValueError("Expected an externally supplied exact source SHA")
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("Expected a numeric trusted Actions run ID")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", expected_digest):
        raise ValueError("Expected the GitHub Actions artifact digest in sha256:<hex> form")
    raw = _read_limited(artifact, MAX_SENDER_ARTIFACT, "sender Actions artifact ZIP")
    observed_digest = hashlib.sha256(raw).hexdigest()
    if expected_digest != "sha256:" + observed_digest:
        raise ValueError("Downloaded sender artifact differs from its externally supplied GitHub digest")

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as bundle:
            members = _artifact_members(bundle)
            data = {name: bundle.read(members[name]) for name in SENDER_ASSETS}
    except (zipfile.BadZipFile, KeyError, OSError) as error:
        raise ValueError("Sender Actions artifact ZIP is invalid") from error
    if any(TEST_FIXTURE_SENTINEL in content for content in data.values()):
        raise ValueError("Synthetic test fixtures cannot qualify as the sender release artifact")

    with tempfile.TemporaryDirectory(prefix="comma-release-sender-sidecars-") as temp:
        root = Path(temp)
        for name, content in data.items():
            (root / name).write_bytes(content)
        checksum_values = _checksums(root / "SHA256SUMS", set(SENDER_ASSETS) - {"SHA256SUMS"})
        for name, digest in checksum_values.items():
            if hashlib.sha256(data[name]).hexdigest() != digest:
                raise ValueError(f"Sender artifact sidecar checksum mismatch: {name}")
        if data["SOURCE-SHA"].decode("ascii").strip() != source_sha:
            raise ValueError("Sender artifact source SHA differs from the external exact SHA")
        build_info = data["BUILD-INFO.txt"].decode("utf-8")
        required_build = {
            "path\tgithub.com/dltkddnr04/5w-comma-mirror/webrtc/cmd/mirror-integration",
            "build\tGOOS=linux", "build\tGOARCH=arm64", "build\tCGO_ENABLED=0",
            "build\tvcs.revision=" + source_sha, "build\tvcs.modified=false",
        }
        if not required_build <= {line.strip() for line in build_info.splitlines()[1:]}:
            raise ValueError("Sender binary build metadata does not bind Linux ARM64 to the exact source SHA")
        elf = data["ELF-HEADER.txt"].decode("utf-8")
        if not re.search(r"(?m)^\s*Class:\s*ELF64\s*$", elf) or not re.search(
                r"(?m)^\s*Machine:\s*AArch64\s*$", elf):
            raise ValueError("Sender binary is not a verified 64-bit AArch64 ELF")
        readme = data["README.txt"].decode("utf-8")
        if ("Classification: unsigned-stage-untrusted" not in readme
                or "Activation default: disabled" not in readme
                or "hardware acceptance was not run" not in readme.lower()):
            raise ValueError("Sender artifact is missing its inactive unsigned-stage classification")

        stage_root = root / "stage-extract"
        stage_names = _safe_extract_tar(data[SENDER_ARCHIVE], stage_root,
                                        expected_root=sender_stager.NAME)
        stage = stage_root / sender_stager.NAME
        if f"{sender_stager.NAME}/manifest.json" not in stage_names:
            raise ValueError("Sender archive lacks its stage manifest")
        observed_stage = sender_stager.status(stage)
        if not observed_stage["private_directory_empty"] or observed_stage["activation_default"] is not False:
            raise ValueError("Sender archive must remain private-state-free and inactive by default")
        executable_facts = validate_linux_arm64_sender(
            stage / "bin/mirror-integration", source_sha,
        )
        encoder_facts = validate_native_encoder(stage, data, source_sha)
        stage_manifest_sha = sha256_file(stage / sender_stager.MANIFEST)
        manifest_line = data["STAGE-MANIFEST-SHA256"].decode("ascii").strip().splitlines()
        if manifest_line != [f"{stage_manifest_sha}  manifest.json"]:
            raise ValueError("Sender stage manifest digest differs from its archive sidecar")
        _validate_installer_sources(data[INSTALLER_ARCHIVE])
        bundle_manifest_sha = _validate_combined_installer(
            data, root / "installer-extract", source_sha, stage_manifest_sha)

        return {
            "run_id": run_id,
            "artifact_sha256": observed_digest,
            "source_sha": source_sha,
            "binary_sha256": observed_stage["binary_sha256"],
            "stage_manifest_sha256": stage_manifest_sha,
            "bundle_manifest_sha256": bundle_manifest_sha,
            "executable": executable_facts,
            "native_encoder": encoder_facts,
            "classification": "unsigned-stage-untrusted",
            "activation_default": False,
            "hardware_acceptance": "separately-bound-by-release-evidence",
            "asset_data": {
                BUNDLE_ARCHIVE: data[BUNDLE_ARCHIVE],
                BUNDLE_DIGEST: data[BUNDLE_DIGEST],
            },
        }


def validate_sender_run_provenance(run_path: Path, artifacts_path: Path, *, run_id: str,
                                   source_sha: str, artifact_digest: str) -> dict:
    """Bind the downloaded stage ZIP to its successful trusted main push run."""
    if not RUN_ID.fullmatch(run_id) or not SOURCE_SHA.fullmatch(source_sha):
        raise ValueError("Sender run provenance requires a numeric run ID and exact source SHA")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", artifact_digest):
        raise ValueError("Sender run provenance requires the external artifact digest")

    def load(path: Path, label: str) -> dict:
        raw = _read_limited(path, MAX_PROVENANCE_BYTES, label)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as error:
            raise ValueError(f"{label} is not valid JSON") from error
        if not isinstance(value, dict):
            raise ValueError(f"{label} must be a JSON object")
        return value

    run = load(run_path, "GitHub Actions run metadata")
    artifacts = load(artifacts_path, "GitHub Actions artifact metadata")
    repo = run.get("repository") or {}
    head_repo = run.get("head_repository") or {}
    expected_id = int(run_id)
    if (run.get("id") != expected_id or run.get("workflow_id") != signed_ci.WORKFLOW_ID
            or run.get("path") != signed_ci.WORKFLOW_PATH or run.get("event") != "push"
            or run.get("head_branch") != "main" or run.get("head_sha") != source_sha
            or run.get("status") != "completed" or run.get("conclusion") != "success"
            or repo.get("full_name") != signed_ci.REPOSITORY
            or head_repo.get("full_name") != signed_ci.REPOSITORY
            or not signed_ci.integer(repo.get("id"))
            or head_repo.get("id") != repo.get("id")):
        raise ValueError("Sender source must be a successful trusted main push for the exact SHA")

    entries = artifacts.get("artifacts")
    if not isinstance(entries, list):
        raise ValueError("Sender run artifact metadata has no artifact list")
    matches = [entry for entry in entries if isinstance(entry, dict)
               and entry.get("name") == "webrtc-sender-stage-unsigned"]
    if len(matches) != 1:
        raise ValueError("Expected one sender-stage artifact from the source run")
    entry = matches[0]
    link = entry.get("workflow_run") or {}
    digest = entry.get("digest")
    size = entry.get("size_in_bytes")
    if (entry.get("expired") is not False or not signed_ci.integer(entry.get("id"))
            or not signed_ci.integer(size) or size > MAX_SENDER_ARTIFACT
            or digest != artifact_digest or link.get("id") != expected_id
            or link.get("head_sha") != source_sha or link.get("head_branch") != "main"
            or link.get("repository_id") != repo.get("id")
            or link.get("head_repository_id") != repo.get("id")):
        raise ValueError("Sender artifact metadata is not bound to the exact successful source run")
    return {"run_id": run_id, "workflow_id": signed_ci.WORKFLOW_ID,
            "workflow_path": signed_ci.WORKFLOW_PATH, "event": "push",
            "ref": "refs/heads/main", "source_sha": source_sha,
            "artifact_id": entry["id"], "artifact_name": entry["name"],
            "artifact_digest": digest, "artifact_size": size}


def _repo_state(source_sha: str) -> dict:
    head = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                   text=True, timeout=10).strip()
    status = subprocess.check_output(["git", "-C", str(ROOT), "status", "--porcelain",
                                      "--untracked-files=all"], text=True, timeout=10)
    if head != source_sha:
        raise ValueError("Local preflight code is not checked out at the exact candidate source SHA")
    if status.strip():
        raise ValueError("Local preflight requires a clean exact-source checkout")
    return {"source_sha": head, "working_tree": "clean"}


def _version_and_tag(version: str, tag: str) -> None:
    release_version(version)
    if "-preview." not in version or tag != "v" + version:
        raise ValueError("Preview tag must be exactly v<version> with a numbered preview suffix")


def _run_existing_gates(args) -> dict:
    if args.evidence.is_symlink() or not args.evidence.is_dir():
        raise ValueError("Release evidence must be a real directory")
    evidence_args = argparse.Namespace(
        evidence=args.evidence, apk=args.package_dir / "CommaMirror.apk",
        previous_apk=args.previous_apk, launcher=args.launcher / "mod.json" if args.launcher.is_dir() else args.launcher,
        tools=args.tools, commit=args.source_sha, version=args.version,
        version_code=args.version_code, abi=args.abi,
    )
    package_args = argparse.Namespace(
        apk=args.package_dir / "CommaMirror.apk", previous_apk=args.previous_apk,
        manager=args.package_dir / "comma.mirror.zip", usb=args.package_dir / "comma.mirror-usb.zip",
        previous_manager_version=tuple(int(part) for part in args.previous_manager_version.split(".")),
        launcher=args.launcher, certificate=ROOT / "android/release-cert-sha256.txt",
        tools=args.tools, apkanalyzer=args.apkanalyzer, abi=args.abi,
    )
    package_preflight.check(package_args)
    release_evidence.check(evidence_args)
    reject_synthetic_hardware_evidence(args.evidence)
    evidence_hashes = {}
    cases = release_evidence.cases_for_release(args.version, args.version_code)
    for name in cases:
        path = args.evidence / name
        evidence_hashes[name] = sha256_file(path)
    return evidence_hashes


def _receipt_inventory(evidence_root: Path, version: str, version_code: int) -> dict[str, str]:
    receipts = {}
    cases = release_evidence.cases_for_release(version, version_code)
    for name in cases:
        document = release_evidence.read_json(evidence_root / name)
        for result in document["results"].values():
            relative = result["path"]
            path = evidence_root / relative
            receipts[relative] = sha256_file(path)
    return dict(sorted(receipts.items()))


def validate_output_location(output: Path, protected_paths) -> None:
    if output.exists() or output.is_symlink():
        raise ValueError("Proposal output must be a new path")
    resolved_output = output.resolve()
    for item in (ROOT, *protected_paths):
        protected = item.resolve()
        if resolved_output == protected or (protected.is_dir() and protected in resolved_output.parents):
            raise ValueError("Proposal output must be outside the source checkout and all release inputs")


def propose(args) -> dict:
    _version_and_tag(args.version, args.tag)
    if not SOURCE_SHA.fullmatch(args.source_sha):
        raise ValueError("Expected a lowercase 40-character candidate source SHA")
    if not RUN_ID.fullmatch(args.sender_run_id):
        raise ValueError("Expected the trusted sender CI run ID")
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){3}",
                        args.previous_manager_version):
        raise ValueError("Previous NEMESIS version must have four numeric components")
    hmgapi_input_paths = tuple(
        path for path in (
            getattr(args, "hmgapi_signed_mod", None),
            getattr(args, "hmgapi_sdk_archive", None),
        ) if path is not None
    )
    validate_output_location(args.output, (
        args.package_dir, args.previous_apk, args.launcher, args.tools,
        args.apkanalyzer, args.evidence, args.sender_artifact,
        args.sender_run, args.sender_artifacts, *hmgapi_input_paths,
    ))
    hmgapi_files = assemble_hmgapi_launcher(args)
    hmgapi_signature = hmgapi_signature_evidence(args, bool(hmgapi_files))
    repo = _repo_state(args.source_sha)
    sender_provenance = validate_sender_run_provenance(
        args.sender_run, args.sender_artifacts, run_id=args.sender_run_id,
        source_sha=args.source_sha, artifact_digest=args.sender_artifact_digest,
    )
    viewer_assets = validate_viewer_asset_directory(args.package_dir)
    sender = validate_sender_artifact(
        args.sender_artifact, args.sender_artifact_digest, args.sender_run_id, args.source_sha,
    )
    evidence_hashes = _run_existing_gates(args)
    receipt_hashes = _receipt_inventory(args.evidence, args.version, args.version_code)
    launcher_mod = args.launcher / "mod.json" if args.launcher.is_dir() else args.launcher

    payload_assets = {
        name: (path, path.stat().st_size, sha256_file(path))
        for name, path in viewer_assets.items()
    }
    for name, data in sender["asset_data"].items():
        payload_assets[name] = (None, len(data), hashlib.sha256(data).hexdigest())
    for name, data in hmgapi_files.items():
        payload_assets[name] = (None, len(data), hashlib.sha256(data).hexdigest())
    checksums_text = "".join(
        f"{digest}  {name}\n" for name, (_, _, digest) in sorted(payload_assets.items())
    )
    checksum_bytes = checksums_text.encode("ascii")
    manifest = {
        "schema": 1,
        "classification": "proposed-prerelease-manifest-only",
        "release_eligible": False,
        "publication_authorized": False,
        "tag": args.tag,
        "prerelease": True,
        "source": repo,
        "package": {
            "application_id": PACKAGE,
            "version": args.version,
            "version_code": args.version_code,
            "abi": args.abi,
            "pinned_certificate_sha256": (ROOT / "android/release-cert-sha256.txt").read_text(
                encoding="ascii").strip(),
            "previous_apk_sha256": sha256_file(args.previous_apk),
            "launcher_mod_sha256": sha256_file(launcher_mod),
            "previous_manager_version": args.previous_manager_version,
        },
        "product_completeness": (
            "hmgapi_launcher_attached" if hmgapi_files
            else "incomplete_hmgapi_launcher_omitted"
        ),
        "hmgapi_launcher": hmgapi_launcher_disposition(
            included=bool(hmgapi_files),
            source_sha256=getattr(args, "hmgapi_signed_mod_sha256", None) if hmgapi_files else None,
            asset_names=list(hmgapi_files),
            signature_evidence=hmgapi_signature,
        ),
        "sender": {key: value for key, value in sender.items() if key != "asset_data"},
        "sender_provenance": sender_provenance,
        "release_evidence": {
            "gate": "WEBRTC_PRODUCT_EVIDENCE_PASS",
            "gate_file_sha256": evidence_hashes,
            "receipt_sha256": receipt_hashes,
        },
        "assets": [
            {"name": name, "size": size, "sha256": digest}
            for name, (_, size, digest) in sorted(payload_assets.items())
        ],
        "release_asset_names": sorted([*payload_assets, "SHA256SUMS"]),
        "proposed_sha256sums": {
            "name": "SHA256SUMS",
            "size": len(checksum_bytes),
            "content": checksums_text,
            "sha256": hashlib.sha256(checksum_bytes).hexdigest(),
        },
        "notice": (
            "This is a local proposal only. The sender installer contains an unsigned, inactive payload. "
            + ("The separate HMG-API launcher module is included as separately verified NEMESIS assets. "
               if hmgapi_files else
               "The separate HMG-API launcher module is omitted; this is not a complete product preview. ")
            + "A human must review evidence authenticity and approve the exact assets before any release."
        ),
    }
    return manifest


def write_manifest(path: Path, manifest: dict) -> None:
    if (manifest.get("classification") != "proposed-prerelease-manifest-only"
            or manifest.get("release_eligible") is not False
            or manifest.get("publication_authorized") is not False):
        raise ValueError("Only a non-publishable prerelease proposal manifest may be written")
    if path.exists() or path.is_symlink():
        raise ValueError("Proposal output must be a new path")
    parent = path.parent
    if not parent.is_dir():
        raise ValueError("Proposal output parent must already exist and cannot be a symlink")
    resolved_parent = parent.resolve(strict=True)
    if not resolved_parent.is_dir():
        raise ValueError("Proposal output parent must be a directory")
    target = resolved_parent / path.name
    content = (json.dumps(manifest, sort_keys=True, indent=2) + "\n").encode("utf-8")
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "wb", closefd=False) as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
    finally:
        os.close(fd)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("package-dir", "previous-apk", "launcher", "tools", "apkanalyzer",
                 "evidence", "sender-artifact", "sender-run", "sender-artifacts", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--sender-run-id", required=True)
    parser.add_argument("--sender-artifact-digest", required=True,
                        help="external GitHub Actions artifact digest sha256:<hex>")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--version-code", required=True, type=int)
    parser.add_argument("--abi", required=True, choices=("armeabi-v7a", "x86"))
    parser.add_argument("--previous-manager-version", required=True)
    parser.add_argument("--include-hmgapi-launcher", action="store_true",
                        help="Require and assemble all inputs for the separate signed HMG-API tile")
    parser.add_argument("--hmgapi-signed-mod", type=Path,
                        help="Immutable pre-signed HMG-API module archive")
    parser.add_argument("--hmgapi-signed-mod-sha256",
                        help="Externally supplied exact SHA-256 of the signed module")
    parser.add_argument("--hmgapi-sdk-archive", type=Path,
                        help="Official pinned HMG-API 1.1.0 SDK archive")
    parser.add_argument("--hmgapi-author-uuid",
                        help="Existing public HMG-API author UUID used to verify the module")
    args = parser.parse_args()
    try:
        manifest = propose(args)
        write_manifest(args.output, manifest)
    except (OSError, ValueError, zipfile.BadZipFile, tarfile.TarError,
            subprocess.SubprocessError, json.JSONDecodeError, UnicodeError,
            KeyError, TypeError, IndexError) as error:
        parser.exit(2, f"Prerelease proposal blocked: {error}\n")
    print("WEBRTC_PRERELEASE_PROPOSAL_ONLY")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
