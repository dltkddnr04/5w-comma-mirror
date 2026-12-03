"""Verify the legacy Android candidate's AAR and extract only audited inputs."""

import argparse
import hashlib
import hmac
import io
from pathlib import Path
import re
import struct
import xml.etree.ElementTree as ET
import zipfile


API = 19
MACHINES = {"armeabi-v7a": 40, "x86": 3}
ANDROID_MIN = "{http://schemas.android.com/apk/res/android}minSdkVersion"


def native_api(elf, abi):
    if len(elf) < 52 or elf[:7] != b"\x7fELF\x01\x01\x01":
        raise ValueError("JNI binary must be little-endian ELF32")
    kind, machine = struct.unpack_from("<HH", elf, 16)
    if kind != 3 or machine != MACHINES[abi]:
        raise ValueError(f"JNI ELF shared-object architecture does not match {abi}")
    table = struct.unpack_from("<I", elf, 32)[0]
    stride, count = struct.unpack_from("<HH", elf, 46)
    if stride != 40 or not table or table + count * stride > len(elf):
        raise ValueError("invalid or missing ELF section table")
    versions = set()
    for section in range(table, table + count * stride, stride):
        if struct.unpack_from("<I", elf, section + 4)[0] != 7:
            continue
        off, size = struct.unpack_from("<II", elf, section + 16)
        end = off + size
        if end > len(elf):
            raise ValueError("invalid ELF note section")
        while off + 12 <= end:
            namesize, descsize, note_type = struct.unpack_from("<III", elf, off)
            off += 12
            name = elf[off:off + namesize]
            off += (namesize + 3) & ~3
            if off + descsize > end:
                raise ValueError("truncated ELF note")
            if name == b"Android\0" and note_type == 1 and descsize >= 4:
                versions.add(struct.unpack_from("<I", elf, off)[0])
            off += (descsize + 3) & ~3
    if len(versions) != 1 or not 1 <= next(iter(versions)) <= API:
        raise ValueError(f"JNI note does not establish native API <= {API}: {sorted(versions)}")
    return next(iter(versions))


def unique_read(archive, name, limit):
    entries = [entry for entry in archive.infolist() if entry.filename == name]
    if len(entries) != 1 or not 0 < entries[0].file_size <= limit:
        raise ValueError(f"missing, duplicate or oversized AAR entry: {name}")
    return archive.read(entries[0])


def check(aar, expected, abi, output):
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("expected a pinned, lowercase AAR SHA-256")
    if aar.stat().st_size > 128 * 1024 * 1024:
        raise ValueError("AAR exceeds size bound")
    data = aar.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if not hmac.compare_digest(digest, expected):
        raise ValueError("AAR SHA-256 differs from supplied pin")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        manifest = ET.fromstring(unique_read(archive, "AndroidManifest.xml", 64 * 1024))
        uses = manifest.findall("uses-sdk")
        minimum = uses[0].get(ANDROID_MIN, "") if len(uses) == 1 else ""
        if not minimum.isdecimal() or not 1 <= int(minimum) <= API:
            raise ValueError(f"full AAR manifest does not declare minSdk <= {API}: {minimum!r}")
        jar = unique_read(archive, "classes.jar", 16 * 1024 * 1024)
        with zipfile.ZipFile(io.BytesIO(jar)) as classes:
            for name in ("PeerConnection", "PeerConnectionFactory", "HardwareVideoDecoderFactory",
                         "SurfaceViewRenderer"):
                unique_read(classes, f"org/webrtc/{name}.class", 1024 * 1024)
        native = f"jni/{abi}/libjingle_peerconnection_so.so"
        if {name for name in archive.namelist() if name.startswith(f"jni/{abi}/")
                and name.endswith(".so")} != {native}:
            raise ValueError(f"unexpected JNI library set for {abi}")
        library = unique_read(archive, native, 64 * 1024 * 1024)
        jni_api = native_api(library, abi)
    target = output / "lib" / abi
    target.mkdir(parents=True, exist_ok=True)
    (output / "classes.jar").write_bytes(jar)
    (target / "libjingle_peerconnection_so.so").write_bytes(library)
    print(f"AAR sha256={digest} manifest_min_sdk={minimum} jni_api={jni_api} ABI={abi}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("aar", type=Path)
    parser.add_argument("sha256")
    parser.add_argument("abi", choices=MACHINES)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    try:
        check(args.aar, args.sha256, args.abi, args.output)
    except (OSError, ValueError, ET.ParseError, zipfile.BadZipFile) as exc:
        parser.exit(2, f"WebRTC SDK rejected: {exc}\n")
