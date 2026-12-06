"""Fail-closed release evidence check for a future maintained WebRTC product."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import zipfile

from scripts.android_native import MACHINES, native_api, unique_read
from scripts.stage_webrtc_jni_evidence import GATE_FILES, capture, sha256
from scripts.verify_webrtc_release_apk import ACTIVITY, PACKAGE, assert_badging, assert_signer, release_version
from launcher.package import validate_mod_manifest


ROOT = Path(__file__).resolve().parents[1]
PIN = ROOT / "android/release-cert-sha256.txt"
# This scope is approved for this exact preview, not inherited on a version bump.
PREVIEW_VERSION = "0.2.0-preview.2"
PREVIEW_VERSION_CODE = 7
PREVIOUS_PUBLISHED_PREVIEW_VERSION = "0.2.0-preview.1"
PREVIOUS_PUBLISHED_PREVIEW_VERSION_CODE = 6
PREVIOUS_PUBLISHED_PREVIEW_APK_SHA256 = (
    "1884542691d9182a87af2fb8496f07c3930b1c47bd030e4261c1d78d73edb12d"
)
CASES = {
    GATE_FILES[0]: ("run_product_web_rtc", "launch_from_hmg_api", "install_from_nemesis"),
    GATE_FILES[1]: ("api19_native_load", "authenticated_video_on_surface", "invalid_bearer_denied",
                    "untrusted_certificate_denied", "stale_hidden_and_reconnect", "driver_denied"),
    GATE_FILES[2]: ("parked_gen5w_video", "parked_comma_four_capture", "oem_rear_camera_priority",
                    "oem_warning_priority", "performance_measurement"),
    GATE_FILES[3]: ("update_without_uninstall", "connection_settings_preserved", "sender_rollback",
                    "viewer_recovery", "launcher_cleanup"),
}
PREVIEW_CLEAN_INSTALL_CASES = {
    GATE_FILES[0]: (
        "run_product_web_rtc", "launch_from_hmg_api",
        "clean_install_gen5w_from_nemesis", "clean_install_sender_on_comma_four",
    ),
    GATE_FILES[1]: CASES[GATE_FILES[1]],
    GATE_FILES[2]: CASES[GATE_FILES[2]] + (
        "parked_four_feed_playback", "fps_and_end_to_end_latency",
        "recording_and_inference_coexistence", "resource_usage_measurement",
        "parked_remote_input_safety",
    ),
    GATE_FILES[3]: (
        "unapproved_upgrade_rejected", "original_settings_preserved_on_reject",
        "sender_reboot_recovery", "sender_reboot_auto_start", "sender_service_failure_recovery",
        "dhcp_wifi_recovery", "fresh_install_failure_rollback",
        "fresh_install_removal", "viewer_recovery", "launcher_cleanup",
    ),
}


def cases_for_release(version, version_code):
    """Select a pinned acceptance matrix from artifact identity, never a CLI scope flag."""
    if (version, version_code) == (PREVIEW_VERSION, PREVIEW_VERSION_CODE):
        return PREVIEW_CLEAN_INSTALL_CASES
    return CASES


def read_evidence_bytes(path):
    limit = 1024 * 1024
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"Missing or oversized evidence file: {path.name}")
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"Missing or oversized evidence file: {path.name}")
    return data


def read_json(path):
    value = json.loads(read_evidence_bytes(path))
    if not isinstance(value, dict):
        raise ValueError(f"Evidence file must be an object: {path.name}")
    return value


def require_digest(value, length=64):
    if not isinstance(value, str) or not re.fullmatch(f"[0-9a-f]{{{length}}}", value):
        raise ValueError("Expected a lowercase hexadecimal digest")


def reject_nonhardware_receipt(data: bytes, suffix: str) -> None:
    """Reject identifiable synthetic artifacts even when renamed as text."""
    if b"COMMA_TEST_FIXTURE" in data:
        raise ValueError("Synthetic test fixture cannot satisfy a hardware acceptance case")
    if suffix != ".json" and not data.lstrip().startswith(b"{"):
        return
    try:
        text = data.decode("utf-8")
        try:
            record = json.loads(text)
        except json.JSONDecodeError:
            if suffix == ".json":
                raise
            # .txt may contain the operator trace as JSONL. Its first non-empty
            # line establishes the declared provenance, not the filename.
            record = json.loads(next(line for line in text.splitlines() if line.strip()))
    except (UnicodeError, json.JSONDecodeError, StopIteration) as error:
        raise ValueError("Hardware JSON or JSONL receipt is invalid") from error
    if isinstance(record, dict) and (
            record.get("synthetic_fixture") is True or record.get("test_fixture") is True
            or record.get("provenance") == "synthetic"
            or record.get("kind") == "performance-observation-check"
            or record.get("hardwareAcceptance") in ("not-assessed", "not-run")):
        raise ValueError("Synthetic or offline assessor output cannot satisfy hardware acceptance")


def check_receipts(root, binding):
    cases = cases_for_release(binding.get("version"), binding.get("version_code"))
    for name, expected in cases.items():
        document = read_json(root / name)
        if document.get("binding") != binding or document.get("schema") != 1:
            raise ValueError(f"Evidence binding does not match the candidate: {name}")
        reviewer = document.get("reviewer")
        if not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError(f"No named reviewer in {name}")
        is_hardware = name == GATE_FILES[2]
        if is_hardware and (document.get("synthetic_fixture") is True or document.get("test_fixture") is True):
            raise ValueError("Synthetic evidence is not hardware acceptance")
        results = document.get("results")
        if not isinstance(results, dict) or results.keys() != set(expected):
            raise ValueError(f"Missing or unexpected acceptance cases in {name}")
        for case, result in results.items():
            if not isinstance(result, dict) or result.get("outcome") != "pass":
                raise ValueError(f"Acceptance case is open: {case}")
            digest = result.get("sha256")
            require_digest(digest)
            relative = result.get("path")
            if not isinstance(relative, str) or not re.fullmatch(r"receipts/[a-zA-Z0-9_-]+\.(txt|json)", relative):
                raise ValueError(f"Receipt path outside the evidence directory: {case}")
            receipt = root / relative
            if (receipt.parent.is_symlink() or receipt.is_symlink() or not receipt.is_file()
                    or not 0 < receipt.stat().st_size <= 16 * 1024 * 1024):
                raise ValueError(f"Missing or altered receipt: {case}")
            if is_hardware:
                with receipt.open("rb") as stream:
                    data = stream.read(16 * 1024 * 1024 + 1)
                if len(data) > 16 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != digest:
                    raise ValueError(f"Missing or altered receipt: {case}")
                reject_nonhardware_receipt(data, receipt.suffix)
            elif sha256(receipt) != digest:
                raise ValueError(f"Missing or altered receipt: {case}")
        if is_hardware and document.get("environment") != "parked-gen5w-and-comma-four":
            raise ValueError("Hardware gate requires parked Gen5W and comma four")


def checked_signer(apk, tools, fingerprint):
    assert_signer(capture(str(tools / "apksigner"), "verify", "--verbose", "--print-certs",
                          "--min-sdk-version", "19", str(apk)), fingerprint)


def check_previous_reference(badging, version, version_code):
    rows = re.findall(r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'", badging, re.M)
    if len(rows) != 1:
        raise ValueError("Prior signed APK reference must have one unambiguous package identity")
    package, raw_code, previous_version = rows[0]
    previous_code = int(raw_code)
    if (version, version_code) == (PREVIEW_VERSION, PREVIEW_VERSION_CODE):
        if (package, previous_version, previous_code) != (
                PACKAGE, PREVIOUS_PUBLISHED_PREVIEW_VERSION, PREVIOUS_PUBLISHED_PREVIEW_VERSION_CODE):
            raise ValueError("The preview requires the already published preview.1 APK as its signed reference")
    elif package != PACKAGE or previous_code >= version_code:
        raise ValueError("Prior signed APK reference must match the product and have a lower version")


def check(args):
    require_digest(args.commit, 40)
    release_version(args.version)
    if any(apk.stat().st_size > 128 * 1024 * 1024 for apk in (args.apk, args.previous_apk)):
        raise ValueError("APK exceeds release evidence size limit")
    badging = capture(str(args.tools / "aapt2"), "dump", "badging", str(args.apk))
    assert_badging(badging, args.version, args.version_code, args.abi)
    if "application-debuggable" in badging.splitlines():
        raise ValueError("A debuggable APK cannot pass the product gate")
    with zipfile.ZipFile(args.apk) as archive:
        names = archive.namelist()
        entry = f"lib/{args.abi}/libcomma_receiver.so"
        if len(names) != len(set(names)) or {name for name in names if name.startswith("lib/")} != {entry}:
            raise ValueError("Product APK must contain only the maintained receiver library")
        if native_api(unique_read(archive, entry, 64 * 1024 * 1024), args.abi) != 19:
            raise ValueError("Product native library must declare API 19")
        unique_read(archive, "classes.dex", 32 * 1024 * 1024)
    launcher = validate_mod_manifest(read_evidence_bytes(args.launcher))
    provides = launcher.get("provides")
    tiles = provides.get("launcher") if isinstance(provides, dict) else None
    if (launcher.get("id") != "comma-mirror" or not isinstance(tiles, list) or len(tiles) != 1
            or not isinstance(tiles[0], dict) or (
                tiles[0].get("id"), tiles[0].get("package"), tiles[0].get("class")) != ("comma-mirror", PACKAGE, ACTIVITY)):
        raise ValueError("HMG-API launcher identity changed")
    fingerprint = PIN.read_text(encoding="ascii").strip()
    require_digest(fingerprint)
    checked_signer(args.apk, args.tools, fingerprint)
    checked_signer(args.previous_apk, args.tools, fingerprint)
    previous = capture(str(args.tools / "aapt2"), "dump", "badging", str(args.previous_apk))
    check_previous_reference(previous, args.version, args.version_code)
    previous_digest = sha256(args.previous_apk)
    if ((args.version, args.version_code) == (PREVIEW_VERSION, PREVIEW_VERSION_CODE)
            and previous_digest != PREVIOUS_PUBLISHED_PREVIEW_APK_SHA256):
        raise ValueError("Prior APK bytes differ from the published preview.1 asset")
    check_receipts(args.evidence, {
        "source_commit": args.commit, "apk_sha256": sha256(args.apk),
        "previous_apk_sha256": previous_digest, "launcher_sha256": sha256(args.launcher),
        "certificate_sha256": fingerprint, "abi": args.abi, "version": args.version,
        "version_code": args.version_code,
    })
    print("WEBRTC_PRODUCT_EVIDENCE_PASS")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("evidence", "apk", "previous-apk", "launcher", "tools"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--version-code", required=True, type=int)
    parser.add_argument("--abi", required=True, choices=MACHINES)
    try:
        check(parser.parse_args())
    except (OSError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(2, f"WebRTC release blocked: {error}\n")
