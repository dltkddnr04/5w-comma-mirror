"""Check the isolated unsigned maintained-receiver candidate."""

import argparse
import json
from pathlib import Path
import re
import subprocess
import xml.etree.ElementTree as ET
import zipfile

from scripts.check_webrtc_aar import MACHINES, native_api, unique_read
from scripts.check_webrtc_jni_elf import JNI_PREFIX
from scripts.preflight_webrtc_manager_package import check_launcher
from scripts.stage_webrtc_jni_evidence import sha256
from scripts.verify_webrtc_release_apk import ACTIVITY, PACKAGE, assert_badging, release_version

ANDROID = "{http://schemas.android.com/apk/res/android}"
FIXTURE_CLASSES = (b"SurfaceInstrumentation", b"LanSurfaceInstrumentation", b"SurfaceFixture",
                   b"JniReceiveSmoke", b"ReceiverSurfaceActivity", b"org/webrtc/")


def check_manifest_root(manifest, compiled=False):
    permissions = [node.get(ANDROID + "name") for node in manifest.findall("uses-permission")]
    app = manifest.find("application")
    if manifest.get("package") != PACKAGE or permissions != ["android.permission.INTERNET"]:
        raise ValueError("Unexpected app identity or permissions")
    allowed = ["uses-permission", "application"]
    if compiled:
        required = ["uses-sdk", "uses-permission", "application"]
        sdk = manifest.findall("uses-sdk")
        if (len(sdk) != 1 or sdk[0].get(ANDROID + "minSdkVersion") != "19" or
                sdk[0].get(ANDROID + "targetSdkVersion") != "28"):
            raise ValueError("Compiled product manifest must retain API 19 / target 28")
        if (len(manifest) != len(required) or
                sorted(tag.tag for tag in manifest) != sorted(required)):
            raise ValueError("Unexpected compiled manifest components")
    elif [tag.tag for tag in manifest] != allowed:
        raise ValueError("Unexpected manifest components")
    if app is None:
        raise ValueError("Unexpected manifest components")
    if any(app.get(ANDROID + key) != "false" for key in ("allowBackup", "debuggable", "usesCleartextTraffic")):
        raise ValueError("Product candidate requires no backup, debug or cleartext")
    children = list(app)
    if (len(children) != 1 or children[0].tag != "activity" or
            children[0].get(ANDROID + "name") != ACTIVITY or
            children[0].get(ANDROID + "exported") != "true"):
        raise ValueError("Only the installed exported launcher activity is allowed")
    filters = list(children[0])
    if (len(filters) != 1 or filters[0].tag != "intent-filter" or
            [(node.tag, node.get(ANDROID + "name")) for node in filters[0]] != [
                ("action", "android.intent.action.MAIN"),
                ("category", "android.intent.category.LAUNCHER"),
            ]):
        raise ValueError("Product launcher must keep the exact MAIN/LAUNCHER intent")


def check_manifest(path):
    check_manifest_root(ET.parse(path).getroot())


def check_native(path, report, abi):
    if path.stat().st_size > 64 * 1024 * 1024 or native_api(path.read_bytes(), abi) != 19:
        raise ValueError("Expected a maintained API 19 receiver library")
    data = json.loads(report.read_text(encoding="utf-8"))
    expected = sorted(JNI_PREFIX + name for name in ("open", "offer", "answer", "poll", "destroy"))
    if (data.get("abi"), data.get("native_api"), data.get("sha256"), data.get("jni_exports")) != (
            abi, 19, sha256(path), expected):
        raise ValueError("Library does not match the maintained JNI ELF audit")


def check_apk(apk, native, abi, version, code, badging):
    assert_badging(badging, version, code, abi)
    if "application-debuggable" in badging.splitlines():
        raise ValueError("Debuggable product candidate")
    if re.findall(r"^uses-permission: name='([^']+)'", badging, re.M) != ["android.permission.INTERNET"]:
        raise ValueError("Unexpected packaged permissions")
    with zipfile.ZipFile(apk) as archive:
        names = archive.namelist()
        expected = f"lib/{abi}/libcomma_receiver.so"
        if len(names) != len(set(names)) or {name for name in names if name.startswith("lib/")} != {expected}:
            raise ValueError("Unexpected product APK library or duplicate entry")
        if unique_read(archive, expected, 64 * 1024 * 1024) != native.read_bytes():
            raise ValueError("Packaged receiver library differs from audited input")
        dex = unique_read(archive, "classes.dex", 32 * 1024 * 1024)
        if any(marker in dex for marker in FIXTURE_CLASSES) or b"Lcom/nemesis/viewer/MainActivity;" not in dex:
            raise ValueError("Product code includes a diagnostic fixture or lacks its launcher")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("manifest", "native", "elf-report"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--abi", choices=MACHINES, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--version-code", type=int, required=True)
    parser.add_argument("--apk", type=Path)
    parser.add_argument("--aapt2", type=Path)
    args = parser.parse_args()
    try:
        release_version(args.version)
        if args.version_code <= 5:
            raise ValueError("Candidate version code must be newer than the previous viewer")
        check_manifest(args.manifest)
        check_launcher(Path(__file__).resolve().parents[1] / "launcher/comma-mirror/mod.json")
        check_native(args.native, args.elf_report, args.abi)
        if args.apk is not None:
            if args.aapt2 is None:
                raise ValueError("aapt2 is required for APK validation")
            badging = subprocess.check_output([str(args.aapt2), "dump", "badging", str(args.apk)],
                                              text=True, timeout=30)
            check_apk(args.apk, args.native, args.abi, args.version, args.version_code, badging)
            print("UNSIGNED_WEBRTC_PRODUCT_CANDIDATE_PASS")
    except (OSError, ValueError, ET.ParseError, zipfile.BadZipFile, subprocess.SubprocessError) as error:
        parser.exit(2, f"Product candidate rejected: {error}\n")


if __name__ == "__main__":
    main()
