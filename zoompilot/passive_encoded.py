"""Fail-closed bridge from passive road H.264 samples to version 3 IPC."""
from __future__ import annotations

from comma.media_contract import PRIMARY, SECONDARY
from comma.media_ipc_v3 import EncodedEnvelope
from comma.media_contract import ClockDomain


class UnsupportedPassiveFeed(ValueError):
    pass


def encode_passive_road_sample(sample, profile=PRIMARY) -> bytes:
    """Encode a validated H264AccessUnit; never enables or creates a source."""
    if sample.feed_id not in ("wide", "narrow"):
        raise UnsupportedPassiveFeed("only passive wide/narrow H.264 sources are supported")
    if sample.clock_domain != ClockDomain.BOOTTIME_NS:
        raise UnsupportedPassiveFeed("source clock must be BOOTTIME")
    if not sample.epoch or sample.timestamp_eof_ns <= 0:
        raise UnsupportedPassiveFeed("source epoch and capture timestamp are required")
    if profile not in (PRIMARY, SECONDARY):
        raise UnsupportedPassiveFeed("unsupported quality profile")
    return EncodedEnvelope(
        feed_id=sample.feed_id,
        profile=profile,
        kind="idr" if sample.keyframe else "p",
        clock_domain="boottime_ns",
        epoch=sample.epoch,
        sequence=sample.sequence,
        captured_at_ns=sample.timestamp_eof_ns,
        config=sample.codec_config,
        payload=sample.payload,
    ).encode()
