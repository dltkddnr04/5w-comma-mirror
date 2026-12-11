"""Validate the mode-specific constrained-baseline profile before publishing.

Level 3.1 remains the default. Only the measured 1344x760@20 road-primary
mode may select Level 3.2, and its actual SPS must match before publication.
"""

from __future__ import annotations

from zoompilot.h264_access_unit import AnnexBError, MAX_CONFIG_BYTES, parse_annex_b_units

LEVEL_31 = bytes((0x42, 0xE0, 0x1F))
LEVEL_32 = bytes((0x42, 0xE0, 0x20))
NEGOTIATED_PROFILE_LEVEL_ID = LEVEL_31


def profile_level_for_output(width: int, height: int, fps: int) -> bytes:
    """Select the minimum emitted Constrained Baseline level for a product mode.

    The only mode above Level 3.1 admitted by this preview is the bench-measured
    1344x760@20 stream. Other formats must fit Level 3.1 or fail closed; this
    does not claim decoder or full device playback support.
    """
    if (type(width) is not int or type(height) is not int or type(fps) is not int
            or width < 2 or height < 2 or fps < 1 or width % 2 or height % 2):
        raise ValueError("invalid H.264 output mode")
    mb_per_frame = ((width + 15) // 16) * ((height + 15) // 16)
    mb_per_second = mb_per_frame * fps
    if mb_per_frame <= 3600 and mb_per_second <= 108000:
        return LEVEL_31
    if ((width, height, fps) == (1344, 760, 20)
            and mb_per_frame <= 5120 and mb_per_second <= 216000):
        return LEVEL_32
    raise ValueError("H.264 output mode exceeds the verified Level 3.1/3.2 product modes")


def matches_profile_level(config: bytes, expected: bytes) -> bool:
    """Return true only when every bounded SPS matches the exact negotiated ID."""
    if (not isinstance(expected, bytes) or len(expected) != 3 or
            expected not in (LEVEL_31, LEVEL_32)):
        return False
    if not isinstance(config, bytes) or not config or len(config) > MAX_CONFIG_BYTES:
        return False
    try:
        found = [unit[4:] for kind, unit in parse_annex_b_units(config) if kind == 7]
    except AnnexBError:
        return False
    return bool(found) and all(
        len(nal) >= 4
        and nal[1] == expected[0]
        and (nal[2] & 0x4F) == 0x40
        and nal[3] == expected[2]
        for nal in found
    )


def matches_negotiated_profile(config: bytes) -> bool:
    """Return true only if every SPS in a bounded CMIP config matches."""
    # Existing passive H.264 clients remain explicitly Level 3.1.
    return matches_profile_level(config, NEGOTIATED_PROFILE_LEVEL_ID)
