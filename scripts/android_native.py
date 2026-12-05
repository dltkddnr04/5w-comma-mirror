"""Inspect bounded Android native archives and API/ABI ELF metadata."""

from __future__ import annotations

import struct


API = 19
MACHINES = {"armeabi-v7a": 40, "x86": 3}


def native_api(elf: bytes, abi: str) -> int:
    if abi not in MACHINES:
        raise ValueError("unsupported Android ABI")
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


def unique_read(archive, name: str, limit: int) -> bytes:
    entries = [entry for entry in archive.infolist() if entry.filename == name]
    if len(entries) != 1 or not 0 < entries[0].file_size <= limit:
        raise ValueError(f"missing, duplicate or oversized archive entry: {name}")
    return archive.read(entries[0])
