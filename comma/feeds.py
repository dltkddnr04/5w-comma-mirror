"""Shared bounded state for the read-only multi-feed viewer."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass


FEED_LABELS = {
    "ui": "Comma UI",
    "wide": "Wide Road",
    "narrow": "Narrow Road",
    "driver": "Driver Monitoring",
}
PUBLIC_FEEDS = frozenset(("ui", "wide", "narrow"))
PRIVATE_FEEDS = frozenset(("driver",))
CANONICAL_FEEDS = tuple(FEED_LABELS)


@dataclass(frozen=True)
class FrameSnapshot:
    feed_id: str
    epoch: str
    sequence: int
    jpeg: bytes
    frame_age_ms: int
    received_age_ms: int
    capture_age_ms: int | None
    received_at_ms: int


@dataclass
class _FeedSlot:
    sequence: int = 0
    jpeg: bytes | None = None
    received_monotonic_ns: int | None = None
    received_at_ms: int | None = None
    capture_monotonic_ns: int | None = None


class FeedStore:
    """Store only one recent JPEG per public feed; never store driver frames."""

    def __init__(self, max_bytes: int, frame_ttl_seconds: float, interest_lease_seconds: float, epoch: str) -> None:
        self.max_bytes = max_bytes
        self.frame_ttl_seconds = frame_ttl_seconds
        self.interest_lease_seconds = interest_lease_seconds
        self.epoch = epoch
        self._lock = threading.RLock()
        self._feeds = {feed_id: _FeedSlot() for feed_id in PUBLIC_FEEDS}
        self._interest_until: dict[str, tuple[int, int]] = {feed_id: (0, 0) for feed_id in PUBLIC_FEEDS}
        self._legacy_interest_until = 0
        self._diagnostics: dict | None = None
        self._diagnostics_at = 0.0

    def publish(self, jpeg: bytes, feed_id: str = "ui", capture_monotonic_ns: int | None = None) -> int:
        if feed_id not in PUBLIC_FEEDS:
            raise ValueError("unknown or private feed")
        if not isinstance(jpeg, bytes) or not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
            raise ValueError("frame must contain JPEG SOI and EOI markers")
        if len(jpeg) > self.max_bytes:
            raise ValueError("frame exceeds configured byte limit")
        now_ns = time.monotonic_ns()
        if capture_monotonic_ns is not None:
            if type(capture_monotonic_ns) is not int or capture_monotonic_ns <= 0:
                raise ValueError("capture timestamp must be a positive monotonic nanosecond value")
            capture_age_ns = now_ns - capture_monotonic_ns
            if capture_age_ns < 0 or capture_age_ns > 30_000_000_000:
                raise ValueError("capture timestamp is outside the accepted same-host age window")
        with self._lock:
            slot = self._feeds[feed_id]
            slot.sequence += 1
            slot.jpeg = jpeg
            slot.received_monotonic_ns = now_ns
            slot.received_at_ms = time.time_ns() // 1_000_000
            slot.capture_monotonic_ns = capture_monotonic_ns
            return slot.sequence

    def snapshot(
        self,
        feed_id: str,
        refresh_interest: bool = True,
        legacy: bool = False,
        role: str = "secondary",
    ) -> FrameSnapshot | None:
        now_ns = time.monotonic_ns()
        with self._lock:
            if feed_id not in PUBLIC_FEEDS:
                return None
            if refresh_interest:
                expiry = now_ns + int(self.interest_lease_seconds * 1_000_000_000)
                if legacy:
                    self._legacy_interest_until = expiry
                else:
                    fps = 20 if role == "primary" else 5
                    old_expiry, old_fps = self._interest_until.get(feed_id, (0, 0))
                    self._interest_until[feed_id] = (expiry, fps) if now_ns >= old_expiry or fps >= old_fps else (old_expiry, old_fps)
            slot = self._feeds[feed_id]
            if slot.jpeg is None or slot.received_monotonic_ns is None:
                return None
            received_age_ns = now_ns - slot.received_monotonic_ns
            capture_age_ns = now_ns - slot.capture_monotonic_ns if slot.capture_monotonic_ns is not None else None
            age_ns = capture_age_ns if capture_age_ns is not None else received_age_ns
            if age_ns < 0 or age_ns >= int(self.frame_ttl_seconds * 1_000_000_000):
                return None
            return FrameSnapshot(
                feed_id=feed_id,
                epoch=self.epoch,
                sequence=slot.sequence,
                jpeg=slot.jpeg,
                frame_age_ms=age_ns // 1_000_000,
                received_age_ms=max(0, received_age_ns // 1_000_000),
                capture_age_ms=(max(0, capture_age_ns // 1_000_000) if capture_age_ns is not None else None),
                received_at_ms=slot.received_at_ms or 0,
            )

    def feeds_status(self) -> list[dict]:
        now_ns = time.monotonic_ns()
        ttl_ms = round(self.frame_ttl_seconds * 1000)
        with self._lock:
            result = []
            for feed_id in CANONICAL_FEEDS:
                private = feed_id in PRIVATE_FEEDS
                slot = self._feeds.get(feed_id)
                age_ns = None
                if not private and slot is not None and slot.received_monotonic_ns is not None:
                    origin_ns = slot.capture_monotonic_ns or slot.received_monotonic_ns
                    age_ns = max(0, now_ns - origin_ns)
                fresh = not private and slot is not None and slot.jpeg is not None and age_ns is not None and age_ns < int(self.frame_ttl_seconds * 1_000_000_000)
                age_ms = None
                received_age_ms = None
                capture_age_ms = None
                role = None
                if not private and slot and slot.received_monotonic_ns is not None:
                    received_age_ns = max(0, now_ns - slot.received_monotonic_ns)
                    age_ms = age_ns // 1_000_000 if age_ns is not None else None
                    received_age_ms = received_age_ns // 1_000_000
                    if slot.capture_monotonic_ns is not None:
                        capture_age_ms = max(0, (now_ns - slot.capture_monotonic_ns) // 1_000_000)
                if not private:
                    lease_expiry, lease_fps = self._interest_until.get(feed_id, (0, 0))
                    if now_ns < lease_expiry:
                        role = "primary" if lease_fps == 20 else "secondary"
                result.append({
                    "id": feed_id,
                    "label": FEED_LABELS[feed_id],
                    "available": bool(fresh),
                    "private": private,
                    "epoch": self.epoch,
                    "sequence": slot.sequence if slot is not None and slot.sequence else None,
                    "capture_age_ms": capture_age_ms,
                    "received_at_ms": slot.received_at_ms if slot is not None else None,
                    "age_ms": age_ms,
                    "received_age_ms": received_age_ms,
                    "frame_ttl_ms": ttl_ms,
                    "role": role,
                })
            return result

    def demand_fps(self) -> int:
        now_ns = time.monotonic_ns()
        with self._lock:
            if any(now_ns < expiry and fps == 20 for expiry, fps in self._interest_until.values()):
                return 20
            if now_ns < self._legacy_interest_until:
                return 5
            if any(now_ns < expiry and fps > 0 for expiry, fps in self._interest_until.values()):
                return 5
            return 0

    def update_diagnostics(self, snapshot: dict) -> None:
        with self._lock:
            self._diagnostics = dict(snapshot)
            self._diagnostics_at = time.monotonic()

    def diagnostics(self) -> dict | None:
        with self._lock:
            return dict(self._diagnostics) if self._diagnostics is not None else None

    def diagnostics_age_ms(self) -> int | None:
        with self._lock:
            if self._diagnostics is None:
                return None
            return round((time.monotonic() - self._diagnostics_at) * 1000)
