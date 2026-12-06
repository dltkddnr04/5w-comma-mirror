"""Fail-closed release evidence check for a future maintained WebRTC product."""

import argparse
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
CASES = {
    GATE_FILES[0]: ("run_product_web_rtc", "launch_from_hmg_api", "install_from_nemesis"),
    GATE_FILES[1]: ("api19_native_load", "authenticated_video_on_surface", "invalid_bearer_denied",
                    "untrusted_certificate_denied", "stale_hidden_and_reconnect", "driver_denied"),
    GATE_FILES[2]: ("parked_gen5w_video", "parked_comma_four_capture", "oem_rear_camera_priority",
                    "oem_warning_priority", "performance_measurement"),
    GATE_FILES[3]: ("update_without_uninstall", "connection_settings_preserved", "sender_rollback",
                    "viewer_recovery", "launcher_cleanup"),
}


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


def check_receipts(root, binding):
    for name, expected in CASES.items():
        document = read_json(root / name)
        if document.get("binding") != binding or document.get("schema") != 1:
            raise ValueError(f"Evidence binding does not match the candidate: {name}")
        reviewer = document.get("reviewer")
        if not isinstance(reviewer, str) or not reviewer.strip():
            raise ValueError(f"No named reviewer in {name}")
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
                    or not 0 < receipt.stat().st_size <= 16 * 1024 * 1024 or sha256(receipt) != digest):
                raise ValueError(f"Missing or altered receipt: {case}")
        if name == GATE_FILES[2] and document.get("environment") != "parked-gen5w-and-comma-four":
            raise ValueError("Hardware gate requires parked Gen5W and comma four")


def checked_signer(apk, tools, fingerprint):
    assert_signer(capture(str(tools / "apksigner"), "verify", "--verbose", "--print-certs",
                          "--min-sdk-version", "19", str(apk)), fingerprint)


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
    previous_rows = re.findall(r"^package: name='([^']+)' versionCode='(\d+)'", previous, re.M)
    if len(previous_rows) != 1 or previous_rows[0][0] != PACKAGE or int(previous_rows[0][1]) >= args.version_code:
        raise ValueError("Previous APK identity or version does not establish a valid update")
    check_receipts(args.evidence, {
        "source_commit": args.commit, "apk_sha256": sha256(args.apk),
        "previous_apk_sha256": sha256(args.previous_apk), "launcher_sha256": sha256(args.launcher),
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
