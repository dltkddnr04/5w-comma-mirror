"""Validate the H.264 profile advertised by the receive-only WebRTC peers.

The shipped Android and browser offer contract is constrained baseline,
profile-level-id=42e01f. Hardware configuration is not trusted as proof: the
actual SPS bytes must match before a CMIP record is offered to the broker.
"""

from __future__ import annotations

NEGOTIATED_PROFILE_LEVEL_ID = bytes((0x42, 0xE0, 0x1F))


def _annex_b_nals(data: bytes) -> list[bytes]:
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
        return []
    result = []
    for offset, (start, prefix) in enumerate(starts):
        end = starts[offset + 1][0] if offset + 1 < len(starts) else len(data)
        nal = data[start + prefix:end].rstrip(b"\x00")
        if not nal or nal[0] & 0x80:
            return []
        result.append(nal)
    return result


def matches_negotiated_profile(config: bytes) -> bool:
    """Return true only when a bounded CMIP config contains the negotiated SPS."""
    if not isinstance(config, bytes) or not config:
        return False
    if len(config) > 64 * 1024:
        return False
    nals = _annex_b_nals(config)
    found = [nal for nal in nals if nal and (nal[0] & 0x1F) == 7]
    # RFC 6184 Table 5 identifies profile_idc=0x42/profile-iop=x1xx0000
    # as the same Constrained Baseline sub-profile. x264 commonly emits
    # 42c01f while the receiver advertises 42e01f; both satisfy that exact
    # constrained-baseline set at level 3.1. The SPS is inspected, never
    # rewritten or relabeled. High/Main and other levels fail closed.
    return any(
        len(nal) >= 4
        and nal[1] == NEGOTIATED_PROFILE_LEVEL_ID[0]
        and (nal[2] & 0x4F) == 0x40
        and nal[3] == NEGOTIATED_PROFILE_LEVEL_ID[2]
        for nal in found
    )

