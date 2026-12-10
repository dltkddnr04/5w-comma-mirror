"""Validate the H.264 profile advertised by the receive-only WebRTC peers.

The shipped Android and browser offer contract is constrained baseline,
profile-level-id=42e01f. Hardware configuration is not trusted as proof: the
actual SPS bytes must match before a CMIP record is offered to the broker.
"""

from __future__ import annotations

from zoompilot.h264_access_unit import AnnexBError, MAX_CONFIG_BYTES, parse_annex_b_units

NEGOTIATED_PROFILE_LEVEL_ID = bytes((0x42, 0xE0, 0x1F))


def matches_negotiated_profile(config: bytes) -> bool:
    """Return true only if every SPS in a bounded CMIP config matches."""
    if not isinstance(config, bytes) or not config:
        return False
    if len(config) > MAX_CONFIG_BYTES:
        return False
    try:
        found = [unit[4:] for kind, unit in parse_annex_b_units(config) if kind == 7]
    except AnnexBError:
        return False
    # RFC 6184 Table 5 identifies profile_idc=0x42/profile-iop=x1xx0000
    # as the same Constrained Baseline sub-profile. x264 commonly emits
    # 42c01f while the receiver advertises 42e01f; both satisfy that exact
    # constrained-baseline set at level 3.1. The SPS is inspected, never
    # rewritten or relabeled. High/Main and other levels fail closed.
    return bool(found) and all(
        len(nal) >= 4
        and nal[1] == NEGOTIATED_PROFILE_LEVEL_ID[0]
        and (nal[2] & 0x4F) == 0x40
        and nal[3] == NEGOTIATED_PROFILE_LEVEL_ID[2]
        for nal in found
    )
