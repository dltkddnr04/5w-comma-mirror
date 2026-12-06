"""Shared H.264 Annex-B bounds and access-unit parsing.

This module is used by the native sender and H.264 profile checks. It has no
encoder, subprocess, or device dependency.
"""

from __future__ import annotations

from comma.media_contract import MAX_IPC_PAYLOAD


MAX_WIDTH = 3840
MAX_HEIGHT = 2160
MAX_RAW_BYTES = MAX_IPC_PAYLOAD
MAX_AU_BYTES = 1024 * 1024
MAX_CONFIG_BYTES = 64 * 1024
MAX_ANNEX_B_BYTES = MAX_AU_BYTES + MAX_CONFIG_BYTES


class H264StreamError(RuntimeError):
    """Shared bounded H.264 source or encoder failure."""


class AnnexBError(H264StreamError):
    """Malformed or over-sized Annex-B byte sequence."""


def parse_annex_b_units(data: bytes) -> list[tuple[int, bytes]]:
    """Parse bounded Annex-B NALs and return canonical four-byte prefixes."""
    if not isinstance(data, bytes) or not data or len(data) > MAX_ANNEX_B_BYTES:
        raise AnnexBError("encoder output is outside the Annex-B byte bound")
    starts: list[tuple[int, int]] = []
    index = 0
    while index + 3 <= len(data):
        if data[index:index + 4] == b"\x00\x00\x00\x01":
            starts.append((index, 4))
            index += 4
        elif data[index:index + 3] == b"\x00\x00\x01":
            starts.append((index, 3))
            index += 3
        else:
            index += 1
    if not starts or any(data[:starts[0][0]]):
        raise AnnexBError("encoder output is not Annex-B H.264")
    units = []
    for offset, (start, prefix) in enumerate(starts):
        end = starts[offset + 1][0] if offset + 1 < len(starts) else len(data)
        nal = data[start + prefix:end].rstrip(b"\x00")
        if not nal or nal[0] & 0x80:
            raise AnnexBError("encoder output contains an invalid NAL unit")
        units.append((nal[0] & 0x1F, b"\x00\x00\x00\x01" + nal))
    return units
