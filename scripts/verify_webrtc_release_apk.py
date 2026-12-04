"""Inspect a production WebRTC APK, not the separately named compile candidate."""

import argparse
import re
import subprocess
import zipfile
from pathlib import Path

from scripts.check_webrtc_aar import MACHINES, native_api, unique_read

PACKAGE = "io.github.dltkddnr04.commamirror"
ACTIVITY = "com.nemesis.viewer.MainActivity"
SDK = 19
PREVIOUS_DEV_VERSION_CODE = 5
VERSION_RE = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-preview\.([1-9][0-9]*))?")
HEX_RE = re.compile(r"[0-9a-f]{64}")


def release_version(value):
    match = VERSION_RE.fullmatch(value)
    if not match:
        raise ValueError("Expected x.y.z or x.y.z-preview.n")
    major, minor, patch, preview = match.groups()
    if preview is not None and int(preview) >= 999:
        raise ValueError("Preview number must sort before the stable package")
    return ".".join((major, minor, patch, preview or "999"))


def assert_badging(data, version, version_code, abi):
    package_rows = re.findall(r"^package: name='([^']+)' versionCode='([^']*)' versionName='([^']*)'", data, re.M)
    if package_rows != [(PACKAGE, str(version_code), version)]:
        raise ValueError("APK must retain the installed app ID and have the expected release version")
    if version_code <= PREVIOUS_DEV_VERSION_CODE:
        raise ValueError("APK version code must increase from the prior development build")
    if re.findall(r"^(?:minSdkVersion|sdkVersion):'([0-9]+)'$", data, re.M) != [str(SDK)]:
        raise ValueError("APK must declare API 19 support")
    if re.findall(r"^launchable-activity: name='([^']+)'", data, re.M) != [ACTIVITY]:
        raise ValueError("APK must retain the installed launcher's activity")
    rows = re.findall(r"^native-code:(.*)$", data, re.M)
    if len(rows) != 1 or re.findall(r"'([^']+)'", rows[0]) != [abi]:
        raise ValueError("APK does not declare exactly the selected native ABI")


def assert_signer(data, fingerprint):
    if not HEX_RE.fullmatch(fingerprint):
        raise ValueError("Invalid pinned release certificate digest")
    digests = re.findall(r"^Signer #[0-9]+ certificate SHA-256 digest: ([0-9a-f]+)$", data, re.M)
    if digests != [fingerprint]:
        raise ValueError("APK is not signed with the expected single release certificate")
    if "Verified using v1 scheme (JAR signing): true" not in data.splitlines():
        raise ValueError("Missing v1 signature required by API 19")


def assert_payload(apk, abi):
    if apk.stat().st_size > 128 * 1024 * 1024:
        raise ValueError("APK is larger than the release check bound")
    with zipfile.ZipFile(apk) as package:
        if len(package.namelist()) != len(set(package.namelist())):
            raise ValueError("APK has duplicate entries")
        unique_read(package, "classes.dex", 64 * 1024 * 1024)
        unique_read(package, "AndroidManifest.xml", 1024 * 1024)
        expected = f"lib/{abi}/libcomma_receiver.so"
        observed = {entry for entry in package.namelist() if entry.startswith("lib/")}
        if observed != {expected}:
            raise ValueError("APK must contain only the selected maintained receiver library")
        if native_api(unique_read(package, expected, 64 * 1024 * 1024), abi) != SDK:
            raise ValueError("Product native library must declare API 19")


def check_apk(apk, tool_dir, version, version_code, abi, cert=None):
    release_version(version)
    assert_payload(apk, abi)
    badging = subprocess.check_output([str(tool_dir / "aapt2"), "dump", "badging", str(apk)],
                                      text=True, timeout=30)
    assert_badging(badging, version, version_code, abi)
    if cert is not None:
        verified = subprocess.check_output(
            [str(tool_dir / "apksigner"), "verify", "--verbose", "--print-certs",
             "--min-sdk-version", str(SDK), str(apk)], text=True, timeout=30)
        assert_signer(verified, cert.read_text(encoding="ascii").strip())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("apk", type=Path)
    parser.add_argument("--tools", required=True, type=Path)
    parser.add_argument("--version", required=True)
    parser.add_argument("--version-code", required=True, type=int)
    parser.add_argument("--abi", required=True, choices=MACHINES)
    parser.add_argument("--certificate", type=Path)
    args = parser.parse_args()
    try:
        check_apk(args.apk, args.tools, args.version, args.version_code, args.abi, args.certificate)
    except (OSError, ValueError, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        parser.exit(2, f"WebRTC release APK rejected: {exc}\n")


if __name__ == "__main__":
    main()
