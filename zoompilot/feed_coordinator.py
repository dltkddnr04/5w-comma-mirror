"""Hardware-independent source demand and typed input coordination.

This coordinator selects existing read-only source adapters and preserves their
native metadata. It intentionally has no encoder, decoder, WebRTC peer, or
network sender; callers must not treat raw frames as encoded output.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import itertools
import threading
from typing import Protocol

from comma.media_contract import (
    CapturedFrame,
    ClockDomain,
    DriverConsent as SessionConsent,
    PRIMARY,
    SECONDARY,
    QualityProfile,
    require_feed,
)
from zoompilot.driver_source import (
    DriverConsent,
    DriverFeedSample,
    DriverFeedSource,
)
from zoompilot.road_source import H264AccessUnit, RoadFrame


class SourceFormat(str, Enum):
    RGBA = "rgba"
    NV12 = "nv12"
    H264 = "h264"


class BackendUnavailable(RuntimeError):
    """No real encoder/transport backend is installed for this input format."""


class FrameReader(Protocol):
    def read_frame(self, feed_id: str) -> RoadFrame | None: ...


class H264Reader(Protocol):
    def read_access_unit(self, feed_id: str) -> H264AccessUnit | None: ...


class DriverReader(Protocol):
    def poll(self) -> bool: ...
    def get_latest(self) -> DriverFeedSample | None: ...


@dataclass(frozen=True)
class RawLayout:
    pixel_format: SourceFormat
    stride: int | None = None
    uv_offset: int | None = None
    visible_crop: tuple[int, int, int, int] | None = None
    orientation: str | None = None


@dataclass(frozen=True)
class MediaInput:
    """Owned M1-timestamped input plus source-specific layout/codec metadata.

    ``visible_crop=None`` means the upstream source does not publish crop
    metadata; the coordinator does not infer one from allocation dimensions.
    """

    feed_id: str
    sequence: int
    captured_at_ns: int
    clock_domain: ClockDomain
    width: int
    height: int
    payload: bytes
    layout: RawLayout
    codec_config: bytes = b""
    keyframe: bool = False
    source_epoch: str | None = None
    driver_sample: DriverFeedSample | None = None
    consent_epoch: int | None = None

    def __post_init__(self) -> None:
        require_feed(self.feed_id)
        if not isinstance(self.payload, bytes) or not self.payload:
            raise ValueError("coordinated input must contain owned non-empty bytes")
        if self.layout.pixel_format == SourceFormat.NV12:
            if self.layout.stride is None or self.layout.uv_offset is None:
                raise ValueError("NV12 input must preserve stride and UV offset")
            if self.layout.orientation is None:
                raise ValueError("NV12 input must preserve source orientation")


@dataclass(frozen=True)
class FeedLease:
    lease_id: int
    feed_id: str
    profile: QualityProfile
    consent_epoch: int | None


@dataclass
class _Demand:
    count: int
    profile: QualityProfile
    source: object
    source_kind: str
    consent_epoch: int | None


class FeedCoordinator:
    """Demand/refcount coordinator for existing source adapters only.

    Road H.264 is preferred only when explicitly selected. No fallback is
    silently guessed. Driver consent is mirrored into the source adapter and
    the M1 MediaSession grant table using a shared grant id and generation.
    """

    def __init__(self, *, ui_reader=None, road_h264: H264Reader | None = None,
                 road_nv12: FrameReader | None = None,
                 driver: DriverReader | DriverFeedSource | None = None,
                 road_source_kind: str = "h264", media_session=None) -> None:
        if road_source_kind not in ("h264", "nv12"):
            raise ValueError("road source must be explicitly h264 or nv12")
        self._sources = {
            "ui": (ui_reader, "ui"),
            "wide": (road_h264 if road_source_kind == "h264" else road_nv12, road_source_kind),
            "narrow": (road_h264 if road_source_kind == "h264" else road_nv12, road_source_kind),
            "driver": (driver, "driver"),
        }
        self._lock = threading.RLock()
        self._next_id = itertools.count(1)
        self._leases: dict[int, FeedLease] = {}
        self._demands: dict[tuple[str, QualityProfile], _Demand] = {}
        self._feed_demand_counts: dict[str, int] = {}
        self._pending: dict[int, MediaInput] = {}
        self._driver_grant: DriverConsent | None = None
        self._driver_session_grant: SessionConsent | None = None
        self._driver_epoch = 0
        self._media_session = media_session

    @property
    def driver_epoch(self) -> int:
        with self._lock:
            return self._driver_epoch

    def grant_driver(self, consent: DriverConsent) -> int:
        if not consent.grant_id:
            raise ValueError("explicit driver consent is required")
        with self._lock:
            source = self._sources["driver"][0]
            old_grant = self._driver_grant
            if old_grant is not None:
                # Invalidate locally before any teardown can fail. This also
                # prevents a held sample from surviving a grant replacement.
                self._driver_epoch += 1
                self._driver_grant = None
                self._driver_session_grant = None
                cleanup_errors = []
                for lease_id, lease in list(self._leases.items()):
                    if lease.feed_id == "driver":
                        try:
                            self._close_locked(lease_id)
                        except Exception as exc:
                            cleanup_errors.append(exc)
                old_revoke = getattr(source, "revoke_consent", None)
                if callable(old_revoke):
                    try:
                        old_revoke(old_grant)
                    except Exception as exc:
                        cleanup_errors.append(exc)
                if self._media_session is not None:
                    try:
                        self._media_session.revoke_driver(SessionConsent(old_grant.grant_id))
                    except Exception as exc:
                        cleanup_errors.append(exc)
                if cleanup_errors:
                    raise RuntimeError("driver grant replacement teardown failed; grant remains revoked") from cleanup_errors[0]

            # Register both sides while the public coordinator state remains
            # inactive. Any partial success is rolled back on either error.
            self._driver_epoch += 1
            new_session_grant = SessionConsent(consent.grant_id)
            try:
                if self._media_session is not None:
                    self._media_session.grant_driver(new_session_grant)
                grant = getattr(source, "grant_consent", None)
                if callable(grant):
                    grant(consent)
            except Exception as exc:
                rollback_errors = []
                revoke = getattr(source, "revoke_consent", None)
                if callable(revoke):
                    try:
                        revoke(consent)
                    except Exception as rollback_exc:
                        rollback_errors.append(rollback_exc)
                if self._media_session is not None:
                    try:
                        self._media_session.revoke_driver(new_session_grant)
                    except Exception as rollback_exc:
                        rollback_errors.append(rollback_exc)
                self._driver_epoch += 1
                self._driver_grant = None
                self._driver_session_grant = None
                if rollback_errors:
                    raise RuntimeError("driver grant failed and partial grants could not all be revoked") from exc
                raise RuntimeError("driver grant failed; partial grants were revoked") from exc

            self._driver_grant = consent
            self._driver_session_grant = new_session_grant
            return self._driver_epoch

    def revoke_driver(self, consent: DriverConsent) -> None:
        with self._lock:
            if self._driver_grant != consent:
                return
            self._driver_epoch += 1
            self._driver_grant = None
            self._driver_session_grant = None
            errors = []
            for lease_id, lease in list(self._leases.items()):
                if lease.feed_id == "driver":
                    try:
                        self._close_locked(lease_id)
                    except Exception as exc:
                        errors.append(exc)
            source = self._sources["driver"][0]
            revoke = getattr(source, "revoke_consent", None)
            if callable(revoke):
                try:
                    revoke(consent)
                except Exception as exc:
                    errors.append(exc)
            if self._media_session is not None:
                try:
                    self._media_session.revoke_driver(SessionConsent(consent.grant_id))
                except Exception as exc:
                    errors.append(exc)
            if errors:
                raise RuntimeError("driver revocation encountered source cleanup errors") from errors[0]

    def acquire(self, feed_id: str, profile: QualityProfile = PRIMARY) -> FeedLease:
        require_feed(feed_id)
        if profile not in (PRIMARY, SECONDARY):
            raise ValueError("unsupported media profile")
        with self._lock:
            source, source_kind = self._sources[feed_id]
            if source is None:
                raise BackendUnavailable(f"no {source_kind} source adapter for {feed_id}")
            grant_epoch = self._driver_epoch if feed_id == "driver" else None
            if feed_id == "driver" and (self._driver_grant is None or self._driver_session_grant is None):
                raise PermissionError("driver feed requires an explicit active grant")
            key = (feed_id, profile)
            demand = self._demands.get(key)
            if demand is None:
                if self._feed_demand_counts.get(feed_id, 0) == 0:
                    if source_kind in ("h264", "nv12", "driver"):
                        source.acquire(feed_id)
                    elif feed_id == "ui":
                        start = getattr(source, "start", None)
                        if not callable(start):
                            raise BackendUnavailable("UI AF_UNIX receiver has no start operation")
                        start()
                demand = _Demand(0, profile, source, source_kind, grant_epoch)
                self._demands[key] = demand
            elif demand.consent_epoch != grant_epoch:
                raise PermissionError("driver consent generation changed")
            demand.count += 1
            self._feed_demand_counts[feed_id] = self._feed_demand_counts.get(feed_id, 0) + 1
            lease = FeedLease(next(self._next_id), feed_id, profile, grant_epoch)
            self._leases[lease.lease_id] = lease
            return lease

    def release(self, lease: FeedLease) -> None:
        with self._lock:
            current = self._leases.get(lease.lease_id)
            if current != lease:
                return
            self._close_locked(lease.lease_id)

    def read(self, lease: FeedLease) -> MediaInput | None:
        with self._lock:
            if not self._lease_current(lease):
                self._pending.pop(lease.lease_id, None)
                return None
            source, kind = self._sources[lease.feed_id]
            if source is None:
                raise BackendUnavailable(f"no {kind} source adapter for {lease.feed_id}")
            if kind == "ui":
                getter = getattr(source, "get_latest", None)
                frame = getter() if callable(getter) else None
                sample = None if frame is None else _from_captured(frame)
            elif kind == "h264":
                frame = source.read_access_unit(lease.feed_id)
                sample = None if frame is None else _from_h264(frame)
            elif kind == "nv12" and lease.feed_id in ("wide", "narrow"):
                frame = source.read_frame(lease.feed_id)
                sample = None if frame is None else _from_road_nv12(frame)
            elif kind == "driver":
                source.poll()
                driver_sample = source.get_latest()
                sample = (None if driver_sample is None else
                          _from_driver(driver_sample, lease.consent_epoch))
            else:
                raise BackendUnavailable(f"unsupported source format {kind}")
            if sample is not None:
                self._pending[lease.lease_id] = sample
            return self.take_latest(lease)

    def stage(self, lease: FeedLease, sample: MediaInput) -> bool:
        """Stage a source sample for controlled testing or an adapter callback."""
        with self._lock:
            if not self._lease_current(lease) or sample.feed_id != lease.feed_id:
                return False
            if lease.feed_id == "driver" and sample.consent_epoch != lease.consent_epoch:
                return False
            self._pending[lease.lease_id] = sample
            return True

    def take_latest(self, lease: FeedLease) -> MediaInput | None:
        """Deliver only a sample still belonging to the active lease generation."""
        with self._lock:
            sample = self._pending.pop(lease.lease_id, None)
            if sample is None or not self._lease_current(lease):
                return None
            if lease.feed_id == "driver" and sample.consent_epoch != self._driver_epoch:
                return None
            return sample

    @staticmethod
    def require_encoder_backend(media_input: MediaInput) -> None:
        """Fail closed: this stage has no real encoder/transport implementation."""
        if media_input.layout.pixel_format != SourceFormat.H264:
            raise BackendUnavailable(
                f"{media_input.layout.pixel_format.value} cannot be encoded: no hardware encoder backend is installed"
            )
        raise BackendUnavailable("H.264 packet forwarding transport is not implemented")

    def _close_locked(self, lease_id: int) -> None:
        self._pending.pop(lease_id, None)
        lease = self._leases.pop(lease_id, None)
        if lease is None:
            return
        key = (lease.feed_id, lease.profile)
        demand = self._demands.get(key)
        if demand is None:
            return
        demand.count -= 1
        feed_count = self._feed_demand_counts.get(lease.feed_id, 0) - 1
        if feed_count > 0:
            self._feed_demand_counts[lease.feed_id] = feed_count
        else:
            self._feed_demand_counts.pop(lease.feed_id, None)
        if demand.count > 0:
            return
        del self._demands[key]
        if feed_count <= 0:
            release = getattr(demand.source, "release", None)
            if demand.source_kind in ("h264", "nv12", "driver") and callable(release):
                release(lease.feed_id)
            elif demand.source_kind == "ui":
                close = getattr(demand.source, "close", None)
                if callable(close):
                    close()

    def _lease_current(self, lease: FeedLease) -> bool:
        if self._leases.get(lease.lease_id) != lease:
            return False
        return lease.feed_id != "driver" or (
            self._driver_grant is not None and lease.consent_epoch == self._driver_epoch
        )


def _from_captured(frame: CapturedFrame) -> MediaInput:
    return MediaInput(frame.feed_id, frame.sequence, frame.captured_at_ns,
                      frame.clock_domain, frame.width, frame.height, frame.payload,
                      RawLayout(SourceFormat.RGBA, visible_crop=(0, 0, frame.width, frame.height)))


def _from_road_nv12(frame: RoadFrame) -> MediaInput:
    return MediaInput(frame.feed_id, frame.sequence, frame.timestamp_eof_ns,
                      frame.clock_domain, frame.width, frame.height, frame.payload,
                      RawLayout(SourceFormat.NV12, frame.stride, frame.uv_offset,
                                None, frame.orientation), source_epoch=frame.epoch)


def _from_h264(frame: H264AccessUnit) -> MediaInput:
    return MediaInput(frame.feed_id, frame.sequence, frame.timestamp_eof_ns,
                      frame.clock_domain, frame.width, frame.height, frame.payload,
                      RawLayout(SourceFormat.H264, visible_crop=(0, 0, frame.width, frame.height)),
                      codec_config=frame.codec_config, keyframe=frame.keyframe,
                      source_epoch=frame.epoch)


def _from_driver(sample: DriverFeedSample, epoch: int) -> MediaInput:
    frame = sample.frame
    return MediaInput("driver", frame.frame_id, frame.captured_at_ns,
                      frame.clock_domain, frame.width, frame.height, frame.payload,
                      RawLayout(SourceFormat.NV12, frame.stride, frame.uv_offset,
                                None, "upstream_native_mirrored" if frame.mirrored_horizontally
                                else "upstream_native"),
                      driver_sample=sample, consent_epoch=epoch)


__all__ = ["BackendUnavailable", "FeedCoordinator", "FeedLease", "MediaInput",
           "RawLayout", "SourceFormat"]
