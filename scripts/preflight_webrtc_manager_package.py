"""Locally preflight a signed WebRTC APK and its NEMESIS upgrade archives.

This is a package-structure and signer-continuity check only. It does not install,
launch, enable the sender, or establish software/hardware acceptance.
"""

import argparse
import configparser
import io
import json
from pathlib import Path
import re
import subprocess
import zipfile
import xml.etree.ElementTree as ET

from scripts.android_native import native_api, unique_read
from scripts.verify_webrtc_release_apk import (
    ACTIVITY, PACKAGE, assert_badging, assert_signer, release_version,
)
from launcher.package import validate_mod_manifest

ANDROID = "{http://schemas.android.com/apk/res/android}"
MANAGER_APK = "app/CommaMirror.apk"
USB_PACKAGE = "packages/comma.mirror.zip"
LAUNCHER_ID = "comma-mirror"
NEMESIS_ID = "comma.mirror"


def _safe_zip(path, expected_names):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 256 * 1024 * 1024:
        raise ValueError(f"Missing, symlinked or oversized package: {path}")
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if names != expected_names or len(names) != len(set(names)) or archive.testzip() is not None:
            raise ValueError(f"Unexpected or damaged package layout: {path.name}")
        return {name: archive.read(name) for name in expected_names}


def _descriptor(data, expected_type):
    parser = configparser.ConfigParser()
    parser.read_string(data.decode("utf-8"))
    if parser.sections() != ["nemesis", "app.0"]:
        raise ValueError("Expected one NEMESIS APK package descriptor")
    meta, app = parser["nemesis"], parser["app.0"]
    if (meta.get("version") != "1.1" or meta.get("id") != NEMESIS_ID
            or meta.get("type") != expected_type):
        raise ValueError("NEMESIS package identity or type changed")
    if app.get("kind") != "apk" or app.get("path") != MANAGER_APK or app.get("package") != PACKAGE:
        raise ValueError("NEMESIS descriptor does not target the installed viewer")
    package_version = meta.get("package-version", "")
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){3}", package_version):
        raise ValueError("Invalid four-part NEMESIS package version")
    return tuple(int(part) for part in package_version.split("."))


def _archive_payload(path, expected_type):
    if expected_type == "application":
        archive = _safe_zip(path, ["NEMESIS.data", MANAGER_APK])
        return _descriptor(archive["NEMESIS.data"], "application"), archive[MANAGER_APK]
    archive = _safe_zip(path, ["NEMESIS.data", USB_PACKAGE])
    usb_descriptor = configparser.ConfigParser()
    usb_descriptor.read_string(archive["NEMESIS.data"].decode("utf-8"))
    if usb_descriptor.sections() != ["nemesis"]:
        raise ValueError("Unexpected USB installer descriptor")
    usb_meta = usb_descriptor["nemesis"]
    if (usb_meta.get("version") != "1.0" or usb_meta.get("type") != "install"
            or usb_meta.get("path") != USB_PACKAGE):
        raise ValueError("USB installer descriptor identity changed")
    with zipfile.ZipFile(io.BytesIO(archive[USB_PACKAGE])) as nested:
        if nested.namelist() != ["NEMESIS.data", MANAGER_APK] or nested.testzip() is not None:
            raise ValueError("USB archive does not contain the exact Manager package")
        nested_version = _descriptor(nested.read("NEMESIS.data"), "application")
        return nested_version, nested.read(MANAGER_APK)


def check_launcher(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 256 * 1024:
        raise ValueError("Invalid HMG-API launcher metadata")
    mod = validate_mod_manifest(path.read_bytes())
    tiles = mod.get("provides", {}).get("launcher") if isinstance(mod.get("provides"), dict) else None
    if (mod.get("id") != LAUNCHER_ID or not isinstance(tiles, list) or len(tiles) != 1
            or not isinstance(tiles[0], dict)
            or (tiles[0].get("id"), tiles[0].get("package"), tiles[0].get("class"))
            != (LAUNCHER_ID, PACKAGE, ACTIVITY)):
        raise ValueError("HMG-API launcher package/class differs from the installed app")
    if mod.get("hmgapi") != ">=1.1.0":
        raise ValueError("HMG-API compatibility declaration changed")
    for field, expected in (("icon", "icon.png"), ("icon_night", "icon_night.png")):
        icon = tiles[0].get(field)
        if icon != expected:
            raise ValueError(f"Unexpected launcher asset path: {field}")
        icon_path = path.parent / icon if isinstance(icon, str) else None
        if icon_path is None or icon_path.is_symlink() or not icon_path.is_file():
            raise ValueError(f"Missing day/night launcher asset: {field}")


def check_manifest(xml_text):
    root = ET.fromstring(xml_text)
    if root.tag != "manifest" or root.get("package") != PACKAGE:
        raise ValueError("APK package ID differs from the installed viewer")
    sdk = root.find("uses-sdk")
    if sdk is None or sdk.get(ANDROID + "minSdkVersion") != "19" or sdk.get(ANDROID + "targetSdkVersion") != "28":
        raise ValueError("APK must retain the checked API 19 / target 28 contract")
    permissions = [node.get(ANDROID + "name") for node in root.findall("uses-permission")]
    if permissions != ["android.permission.INTERNET"]:
        raise ValueError("Unexpected APK permission set")
    app = root.find("application")
    if app is None or any(app.get(ANDROID + key) != "false" for key in
                          ("allowBackup", "debuggable", "usesCleartextTraffic")):
        raise ValueError("APK must disable backup, debugging and cleartext traffic")
    activities = app.findall("activity")
    if ([node.tag for node in root] != ["uses-sdk", "uses-permission", "application"]
            or [node.tag for node in app] != ["activity"]
            or len(activities) != 1 or activities[0].get(ANDROID + "name") != ACTIVITY
            or activities[0].get(ANDROID + "exported") != "true"
            or [node.tag for node in activities[0]] != ["intent-filter"]):
        raise ValueError("APK must keep the installed launcher activity")
    filters = activities[0].findall("intent-filter")
    if (len(filters) != 1
            or [item.get(ANDROID + "name") for item in filters[0].findall("action")]
            != ["android.intent.action.MAIN"]
            or [item.get(ANDROID + "name") for item in filters[0].findall("category")]
            != ["android.intent.category.LAUNCHER"]
            or [item.tag for item in filters[0]] != ["action", "category"]):
        raise ValueError("APK launcher intent changed")


def _package_info(apk, tools, apkanalyzer, abi):
    badging = subprocess.check_output([str(tools / "aapt2"), "dump", "badging", str(apk)],
                                     text=True, timeout=30)
    package = re.findall(r"^package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'", badging, re.M)
    if len(package) != 1 or package[0][0] != PACKAGE:
        raise ValueError("APK does not preserve the installed package ID")
    code = int(package[0][1])
    if re.findall(r"^(?:minSdkVersion|sdkVersion):'([0-9]+)'$", badging, re.M) != ["19"]:
        raise ValueError("APK does not declare API 19 minimum")
    native_rows = re.findall(r"^native-code:(.*)$", badging, re.M)
    if len(native_rows) != 1 or re.findall(r"'([^']+)'", native_rows[0]) != [abi]:
        raise ValueError("APK ABI does not match the selected maintained receiver")
    xml = subprocess.check_output([str(apkanalyzer), "manifest", "print", str(apk)],
                                  text=True, timeout=30)
    check_manifest(xml)
    return code, package[0][2], badging


def check_product_payload(apk, abi):
    with zipfile.ZipFile(apk) as archive:
        names = archive.namelist()
        if len(names) != len(set(names)):
            raise ValueError("APK contains duplicate entries")
        native_name = f"lib/{abi}/libcomma_receiver.so"
        base = {"AndroidManifest.xml", "classes.dex", native_name}
        signature_files = {name for name in names if name.startswith("META-INF/")}
        if (not base <= set(names) or set(names) - base - signature_files
                or "META-INF/MANIFEST.MF" not in signature_files
                or len([name for name in signature_files if re.fullmatch(r"META-INF/[^/]+\.SF", name)]) != 1
                or len([name for name in signature_files if re.fullmatch(r"META-INF/[^/]+\.(?:RSA|DSA|EC)", name)]) != 1
                or signature_files - {"META-INF/MANIFEST.MF"} - {
                    name for name in signature_files if re.fullmatch(r"META-INF/[^/]+\.(?:SF|RSA|DSA|EC)", name)
                }):
            raise ValueError("APK contains unexpected or diagnostic payload files")
        observed = {name for name in names if name.startswith("lib/")}
        if observed != {native_name}:
            raise ValueError("APK contains a diagnostic, extra ABI or unexpected native library")
        native = unique_read(archive, native_name, 64 * 1024 * 1024)
        if native_api(native, abi) != 19:
            raise ValueError("Receiver library does not declare Android API 19")
        dex = unique_read(archive, "classes.dex", 32 * 1024 * 1024)
        if any(marker in dex for marker in (b"SurfaceInstrumentation", b"LanSurfaceInstrumentation",
                                             b"SurfaceFixture", b"JniReceiveSmoke", b"org/webrtc/")):
            raise ValueError("Diagnostic APK cannot be used as a production update")
        if b"Lcom/nemesis/viewer/MainActivity;" not in dex:
            raise ValueError("Product launcher class is missing")


def _check_signature(apk, tools, fingerprint):
    verified = subprocess.check_output(
        [str(tools / "apksigner"), "verify", "--verbose", "--print-certs",
         "--min-sdk-version", "19", str(apk)], text=True, timeout=30)
    assert_signer(verified, fingerprint)


def check(args):
    launcher = args.launcher / "mod.json" if args.launcher.is_dir() else args.launcher
    check_launcher(launcher)
    pin = args.certificate.read_text(encoding="ascii").strip()
    previous = args.previous_apk
    _check_signature(previous, args.tools, pin)
    old_code, _, old_badging = _package_info(previous, args.tools, args.apkanalyzer, args.abi)
    if f"launchable-activity: name='{ACTIVITY}'" not in old_badging:
        raise ValueError("Previous APK is not the installed app identity")

    manager_version, manager_apk = _archive_payload(args.manager, "application")
    usb_version, usb_apk = _archive_payload(args.usb, "install")
    if manager_version != usb_version or manager_apk != usb_apk:
        raise ValueError("Manager and USB artifacts do not carry the same APK")
    if manager_version <= args.previous_manager_version:
        raise ValueError("NEMESIS package version must increase for an update")
    if args.apk.is_symlink() or not args.apk.is_file() or args.apk.stat().st_size > 128 * 1024 * 1024:
        raise ValueError("Candidate APK is missing, symlinked or oversized")
    if previous.is_symlink() or not previous.is_file() or previous.stat().st_size > 128 * 1024 * 1024:
        raise ValueError("Previous installed APK is missing, symlinked or oversized")
    if args.apk.read_bytes() != manager_apk:
        raise ValueError("Standalone APK differs from the packaged APK")
    _check_signature(args.apk, args.tools, pin)
    new_code, new_version, badging = _package_info(args.apk, args.tools, args.apkanalyzer, args.abi)
    release_version(new_version)
    if new_code <= old_code:
        raise ValueError("APK version code must increase for an in-place update")
    assert_badging(badging, new_version, new_code, args.abi)
    if "application-debuggable" in badging.splitlines():
        raise ValueError("Debug APK cannot be used as a production update")
    check_product_payload(args.apk, args.abi)
    print("WEBRTC_PACKAGE_PREFLIGHT_PASS")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apk", type=Path, required=True)
    parser.add_argument("--previous-apk", type=Path, required=True)
    parser.add_argument("--manager", type=Path, required=True, help="comma.mirror.zip")
    parser.add_argument("--usb", type=Path, required=True, help="comma.mirror-usb.zip")
    parser.add_argument("--previous-manager-version", required=True,
                        help="previous four-part NEMESIS package-version from its installed bundle")
    parser.add_argument("--launcher", type=Path, required=True, help="HMG-API mod.json or module directory")
    parser.add_argument("--certificate", type=Path, default=Path(__file__).resolve().parents[1] /
                        "android/release-cert-sha256.txt")
    parser.add_argument("--tools", type=Path, required=True, help="Android Build Tools directory")
    parser.add_argument("--apkanalyzer", type=Path, required=True,
                        help="Android SDK command-line tools apkanalyzer executable")
    parser.add_argument("--abi", choices=("armeabi-v7a", "x86"), required=True)
    args = parser.parse_args()
    try:
        if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){3}",
                            args.previous_manager_version):
            raise ValueError("Previous NEMESIS version must have four numeric components")
        parts = tuple(int(value) for value in args.previous_manager_version.split("."))
        args.previous_manager_version = parts
        check(args)
    except (OSError, ValueError, ET.ParseError, zipfile.BadZipFile, KeyError,
            subprocess.SubprocessError, configparser.Error) as error:
        parser.exit(2, f"WebRTC package preflight rejected: {error}\n")


if __name__ == "__main__":
    main()
