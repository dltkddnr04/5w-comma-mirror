#!/usr/bin/env python3
"""Wrap a signed launcher-only mod using the pinned official HMG-API SDK.

Does not sign APKs or mods, install software, access a device, or publish.
"""
import argparse
import configparser
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import zipfile

MOD_DIR = Path(__file__).resolve().parent / "comma-mirror"
SDK_VERSION = "1.1.0"
SDK_SHA256 = "2e4eba9f370b5536d1e38bdf12cba5436fdb2c784505842e1ccd6660e9d5ef8f"
SDK_EXECUTABLES = {"bin/mknemesismod.sh", "bin/nemesis-meta.py", "bin/nemesis-version.py"}
SDK_MEMBERS = SDK_EXECUTABLES | {
    "VERSION", "lib/hmgapi-engine.jar", "nemesis/bin/open.sh", "nemesis/mod/NEMESIS.data.in",
    "nemesis/mod/README.txt", "nemesis/mod/scripts/preinstall.sh",
    "nemesis/mod/scripts/postinstall.sh", "nemesis/mod/scripts/preuninstall.sh",
}
MOD_ID = "comma-mirror"
PACKAGE_ID = "hmgapi." + MOD_ID
# Owner-verified existing public author identity, corroborated by the published
# 0.1.1 HMG module. The private signing key is not part of this repository.
AUTHOR_UUID = "7b506c02-cb02-89e3-888a-8ad8be151885"
MAX_ZIP = 4 * 1024 * 1024
MOD_FILES = {"mod.json", "icon.png", "icon_night.png"}
SIGNATURE_FILES = {"META-HMGAPI/manifest.json", "META-HMGAPI/signature"}
PACKAGE_FILES = {"NEMESIS.data", "mod/id", "mod/package.zip", "bin/open.sh",
                 "scripts/preinstall.sh", "scripts/postinstall.sh", "scripts/preuninstall.sh"}
VIEWER_PACKAGE = "io.github.dltkddnr04.commamirror"
VIEWER_ACTIVITY = "com.nemesis.viewer.MainActivity"
TARGET_SYSTEM = {"product": ["NEEV.KOR."], "firmware": ["260902"]}
MOD_KEYS = {"id", "name", "version", "hmgapi", "description", "system", "provides"}


def validate_mod_manifest(blob):
    """Reject compatibility claims or component identities outside this reviewed tile."""
    try:
        mod = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Invalid HMG-API mod metadata") from exc
    if not isinstance(mod, dict) or set(mod) != MOD_KEYS:
        raise ValueError("Unsupported HMG-API or firmware declaration in mod metadata")
    if (mod.get("id") != MOD_ID or mod.get("hmgapi") != ">=1.1.0"
            or not isinstance(mod.get("version"), str)
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", mod["version"])):
        raise ValueError("Unsupported HMG-API compatibility or mod version")
    if mod.get("system") != TARGET_SYSTEM:
        raise ValueError("HMG-API launcher target must be exactly NEEV.KOR. firmware 260902")
    provides = mod.get("provides")
    tiles = provides.get("launcher") if isinstance(provides, dict) else None
    if (not isinstance(provides, dict) or set(provides) != {"launcher"}
            or not isinstance(tiles, list) or len(tiles) != 1 or not isinstance(tiles[0], dict)
            or set(tiles[0]) != {"id", "package", "class", "icon", "icon_night"}
            or (tiles[0].get("id"), tiles[0].get("package"), tiles[0].get("class"))
            != (MOD_ID, VIEWER_PACKAGE, VIEWER_ACTIVITY)
            or tiles[0].get("icon") != "icon.png"
            or tiles[0].get("icon_night") != "icon_night.png"):
        raise ValueError("HMG-API launcher package/class differs from the installed viewer")
    return mod


def inventory(blob, expected):
    if not 0 < len(blob) <= MAX_ZIP:
        raise ValueError("Launcher archive is outside the size limit")
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        rows = archive.infolist()
        names = [row.filename for row in rows]
        if len(rows) != len(expected) or set(names) != expected:
            raise ValueError("Launcher archive has an unexpected or duplicate entry")
        if any((row.external_attr >> 16) & 0o170000 not in (0, 0o100000) for row in rows):
            raise ValueError("Launcher archive contains a non-regular item")
        if sum(row.file_size for row in rows) > MAX_ZIP or any(row.file_size == 0 for row in rows):
            raise ValueError("Invalid uncompressed launcher archive size")
        return {name: archive.read(name) for name in names}


def signed_entries(signed, directory=MOD_DIR):
    entries = inventory(signed, MOD_FILES | SIGNATURE_FILES)
    if any(entries[name] != (directory / name).read_bytes() for name in MOD_FILES):
        raise ValueError("Signed launcher mod differs from the checked-in sources")
    validate_mod_manifest(entries["mod.json"])
    return entries


def descriptor(blob):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_string(blob.decode("utf-8"))
    return cfg


def verify_wrappers(signed, manager, usb):
    package = inventory(manager, PACKAGE_FILES)
    meta = descriptor(package["NEMESIS.data"])
    nemesis = meta["nemesis"]
    if (nemesis.get("type"), nemesis.get("id")) != ("application", PACKAGE_ID):
        raise ValueError("NEMESIS launcher package identity changed")
    if (package["mod/id"] != (MOD_ID + "\n").encode() or
            package["mod/package.zip"] != signed or set(meta.sections()) != {"nemesis", "app.0"} or
            meta["app.0"].get("kind") != "sh" or meta["app.0"].get("path") != "bin/open.sh"):
        raise ValueError("NEMESIS wrapper no longer contains the exact tile-only mod")
    path = f"packages/{PACKAGE_ID}.zip"
    stick = inventory(usb, {"NEMESIS.data", "README.txt", path})
    usb_meta = descriptor(stick["NEMESIS.data"])["nemesis"]
    if usb_meta.get("type") != "install" or usb_meta.get("path") != path or stick[path] != manager:
        raise ValueError("USB wrapper does not install the exact NEMESIS mod package")


def extract_sdk(archive, sdk):
    """Extract only executable dependencies from the exact official archive."""
    with archive.open("rb") as f:
        data = f.read(MAX_ZIP + 1)
    if len(data) > MAX_ZIP or hashlib.sha256(data).hexdigest() != SDK_SHA256:
        raise ValueError(f"HMG-API {SDK_VERSION} SDK archive SHA-256 does not match the official release")
    sdk.mkdir(mode=0o700)
    with zipfile.ZipFile(io.BytesIO(data)) as zipped:
        if zipped.read("VERSION").decode("ascii").strip() != SDK_VERSION:
            raise ValueError("SDK version does not match the official release")
        for member in sorted(SDK_MEMBERS):
            destination = sdk / member
            destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            with destination.open("xb") as f:
                f.write(zipped.read(member))
            if member in SDK_EXECUTABLES:
                destination.chmod(0o700)


def package(sdk_archive, source, out, author_uuid, expected_sha256):
    if author_uuid != AUTHOR_UUID:
        raise ValueError("HMG-API author UUID does not match the pinned public project identity")
    if not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("An externally supplied signed-module SHA-256 is required")
    if source.is_symlink() or not source.is_file() or not 0 < source.stat().st_size <= MAX_ZIP:
        raise ValueError("Signed launcher archive is missing, symlinked or oversized")
    payload = source.read_bytes()
    if hashlib.sha256(payload).hexdigest() != expected_sha256:
        raise ValueError("Signed launcher archive SHA-256 differs from the approved input")
    entries = signed_entries(payload)
    mod = json.loads(entries["mod.json"])
    name = f"{MOD_ID}-{mod['version']}"
    if out.exists() or out.is_symlink():
        raise ValueError("Output directory must not already exist")
    with tempfile.TemporaryDirectory(prefix="comma-hmgapi-") as scratch:
        root = Path(scratch)
        sdk = root / "sdk"
        extract_sdk(sdk_archive, sdk)
        verified = root / "verify"
        verified.mkdir()
        for member, value in entries.items():
            dest = verified / member
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(value)
        subprocess.run(
            ["java", "-cp", str(sdk / "lib" / "hmgapi-engine.jar"),
             "hmgapi.engine.Signing", "verify", str(verified), author_uuid],
            check=True, cwd=root, timeout=60,
        )
        signed = root / f"{name}.zip"
        signed.write_bytes(payload)
        wrappers = root / "wrappers"
        subprocess.run(["sh", str(sdk / "bin" / "mknemesismod.sh"), str(signed), str(wrappers)],
                       check=True, cwd=root, timeout=60)
        manager = wrappers / f"{name}-nemesis-package.zip"
        usb = wrappers / f"{name}-nemesis.zip"
        if any(x.stat().st_size > MAX_ZIP for x in (manager, usb)):
            raise ValueError("Wrapped launcher archive exceeds the size limit")
        manager_bytes, usb_bytes = manager.read_bytes(), usb.read_bytes()
        verify_wrappers(payload, manager_bytes, usb_bytes)
        files = {signed.name: payload, manager.name: manager_bytes, usb.name: usb_bytes}
        files["SHA256SUMS"] = "".join(f"{hashlib.sha256(data).hexdigest()}  {member}\n"
                                     for member, data in files.items()).encode("ascii")
        out.mkdir(mode=0o755)
        try:
            for member, data in files.items():
                with (out / member).open("xb") as file:
                    file.write(data)
        except Exception:
            shutil.rmtree(out)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-archive", type=Path, required=True,
                        help=f"Exact official HMG-API {SDK_VERSION} SDK ZIP")
    parser.add_argument("--signed-mod", type=Path, required=True)
    parser.add_argument("--signed-mod-sha256", required=True,
                        help="Externally supplied lowercase SHA-256 of the immutable signed mod")
    parser.add_argument("--author-uuid", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        package(args.sdk_archive.resolve(), args.signed_mod.absolute(), args.out.absolute(),
                args.author_uuid, args.signed_mod_sha256)
    except (OSError, ValueError, KeyError, configparser.Error, zipfile.BadZipFile, subprocess.SubprocessError) as exc:
        parser.exit(2, f"Launcher package rejected: {exc}\n")


if __name__ == "__main__":
    main()
