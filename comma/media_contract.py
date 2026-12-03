"""Hardware-independent contracts for a future read-only H.264 media path.

This module deliberately has no socket, camera, encoder, or WebRTC integration.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import itertools
import struct
import threading
import time
from typing import Callable, Generic, TypeVar


CANONICAL_FEEDS = ("ui", "wide", "narrow", "driver")
MAX_IPC_PAYLOAD = 8 * 1024 * 1024
_IPC_HEADER = struct.Struct("!4sBBBBBBQQIII")
_IPC_MAGIC = b"CMIP"
_IPC_VERSION = 2
_FEED_INDEX = {feed: index for index, feed in enumerate(CANONICAL_FEEDS)}


@dataclass(frozen=True)
class QualityProfile:
    name: str
    fps: int


PRIMARY = QualityProfile("primary", 20)
SECONDARY = QualityProfile("secondary", 5)


def secondary_feeds(primary_feed: str) -> tuple[str, ...]:
    require_feed(primary_feed)
    return tuple(feed for feed in CANONICAL_FEEDS if feed != primary_feed)


def require_feed(feed_id: str) -> None:
    if not isinstance(feed_id, str) or feed_id not in CANONICAL_FEEDS:
        raise ValueError("unknown canonical feed")


class ClockDomain(str, Enum):
    MONOTONIC_NS = "monotonic_ns"
    BOOTTIME_NS = "boottime_ns"


class AccessUnitKind(str, Enum):
    CONFIG = "config"
    IDR = "idr"
    P = "p"
    DISCONTINUITY = "discontinuity"


@dataclass(frozen=True)
class CapturedFrame:
    """Owned immutable source bytes; capture time is tagged with its clock domain."""
    feed_id: str
    sequence: int
    captured_at_ns: int
    clock_domain: ClockDomain
    width: int
    height: int
    payload: bytes

    def __post_init__(self) -> None:
        require_feed(self.feed_id)
        if (not isinstance(self.sequence, int) or isinstance(self.sequence, bool)
                or not 0 <= self.sequence <= 0xFFFFFFFFFFFFFFFF
                or not isinstance(self.captured_at_ns, int) or isinstance(self.captured_at_ns, bool)
                or not 0 < self.captured_at_ns <= 0xFFFFFFFFFFFFFFFF):
            raise ValueError("invalid sequence or capture time")
        if not isinstance(self.clock_domain, ClockDomain):
            raise ValueError("unsupported capture clock domain")
        if (not isinstance(self.width, int) or isinstance(self.width, bool)
                or not 1 <= self.width <= 0xFFFFFFFF
                or not isinstance(self.height, int) or isinstance(self.height, bool)
                or not 1 <= self.height <= 0xFFFFFFFF):
            raise ValueError("invalid frame dimensions")
        if not isinstance(self.payload, bytes) or not self.payload or len(self.payload) > MAX_IPC_PAYLOAD:
            raise ValueError("frame payload must be non-empty bytes")

    @property
    def aspect_ratio(self) -> float:
        return self.width / self.height


@dataclass(frozen=True)
class EncodedAccessUnit:
    """Owned AU bytes with source clock domain and explicit access-unit kind."""
    feed_id: str
    sequence: int
    captured_at_ns: int
    clock_domain: ClockDomain
    kind: AccessUnitKind
    payload: bytes
    profile: QualityProfile = PRIMARY

    def __post_init__(self) -> None:
        require_feed(self.feed_id)
        if (not isinstance(self.sequence, int) or isinstance(self.sequence, bool)
                or not 0 <= self.sequence <= 0xFFFFFFFFFFFFFFFF
                or not isinstance(self.captured_at_ns, int) or isinstance(self.captured_at_ns, bool)
                or not 0 < self.captured_at_ns <= 0xFFFFFFFFFFFFFFFF):
            raise ValueError("invalid sequence or capture time")
        if not isinstance(self.clock_domain, ClockDomain):
            raise ValueError("unsupported capture clock domain")
        if not isinstance(self.kind, AccessUnitKind):
            raise ValueError("unsupported access-unit kind")
        if not isinstance(self.profile, QualityProfile) or self.profile not in (PRIMARY, SECONDARY):
            raise ValueError("unsupported quality profile")
        empty_marker = self.kind == AccessUnitKind.DISCONTINUITY
        if (not isinstance(self.payload, bytes)
                or (not self.payload and not empty_marker)
                or len(self.payload) > MAX_IPC_PAYLOAD):
            raise ValueError("access unit payload must be non-empty bytes")


_AU_KINDS = tuple(AccessUnitKind)
_CLOCK_DOMAINS = tuple(ClockDomain)


def encode_ipc_message(message: CapturedFrame | EncodedAccessUnit) -> bytes:
    """Serialize one versioned, bounded IPC record with an explicit clock ID."""
    feed_index = _FEED_INDEX[message.feed_id]
    if isinstance(message, CapturedFrame):
        message_type, kind, profile, width, height = 0, 0, 0, message.width, message.height
    elif isinstance(message, EncodedAccessUnit):
        profile_index = 0 if message.profile == PRIMARY else 1 if message.profile == SECONDARY else -1
        if profile_index < 0:
            raise ValueError("unsupported IPC quality profile")
        message_type, kind, profile, width, height = 1, _AU_KINDS.index(message.kind), profile_index, 0, 0
    else:
        raise TypeError("unsupported IPC message type")
    if len(message.payload) > MAX_IPC_PAYLOAD:
        raise ValueError("IPC payload exceeds configured maximum")
    clock_domain = _CLOCK_DOMAINS.index(message.clock_domain)
    return _IPC_HEADER.pack(_IPC_MAGIC, _IPC_VERSION, message_type, feed_index, kind,
                            profile, clock_domain, message.sequence, message.captured_at_ns, width, height,
                            len(message.payload)) + message.payload


def decode_ipc_message(record: bytes) -> CapturedFrame | EncodedAccessUnit:
    """Validate a complete IPC record before constructing owned message bytes."""
    if not isinstance(record, bytes) or len(record) < _IPC_HEADER.size:
        raise ValueError("truncated IPC header")
    magic, version, message_type, feed_index, kind, profile, clock_domain, sequence, captured_at_ns, width, height, size = (
        _IPC_HEADER.unpack_from(record)
    )
    if magic != _IPC_MAGIC or version != _IPC_VERSION:
        raise ValueError("unknown IPC framing version")
    if feed_index >= len(CANONICAL_FEEDS):
        raise ValueError("unknown IPC feed id")
    if clock_domain >= len(_CLOCK_DOMAINS):
        raise ValueError("unknown IPC clock domain")
    domain = _CLOCK_DOMAINS[clock_domain]
    valid_empty_marker = (message_type == 1 and kind == _AU_KINDS.index(AccessUnitKind.DISCONTINUITY))
    if ((size < 1 and not valid_empty_marker) or size > MAX_IPC_PAYLOAD
            or len(record) != _IPC_HEADER.size + size):
        raise ValueError("invalid IPC payload length")
    payload = record[_IPC_HEADER.size:]
    feed_id = CANONICAL_FEEDS[feed_index]
    if message_type == 0 and kind == 0 and profile == 0:
        return CapturedFrame(feed_id, sequence, captured_at_ns,
                             domain, width, height, payload)
    if message_type == 1 and kind < len(_AU_KINDS) and profile in (0, 1) and width == 0 and height == 0:
        return EncodedAccessUnit(feed_id, sequence, captured_at_ns,
                                 domain, _AU_KINDS[kind], payload,
                                 PRIMARY if profile == 0 else SECONDARY)
    raise ValueError("invalid IPC message type or metadata")


class Encoder:
    def acquire(self, feed_id: str, profile: QualityProfile) -> None:
        pass

    def release(self, feed_id: str, profile: QualityProfile) -> None:
        pass

    def encode(self, frame: CapturedFrame, profile: QualityProfile) -> tuple[EncodedAccessUnit, ...]:
        raise NotImplementedError


class Source:
    def acquire(self, feed_id: str) -> None:
        raise NotImplementedError

    def release(self, feed_id: str) -> None:
        raise NotImplementedError


class QueueResult(str, Enum):
    ACCEPTED = "accepted"
    DROPPED_UNTIL_IDR = "dropped_until_idr"
    OVERFLOW_RECOVERY = "overflow_recovery"


T = TypeVar("T")


class SubscriberQueue(Generic[T]):
    """Bounded queue preserving H.264 references across overflow and loss."""

    def __init__(self, max_items: int, max_bytes: int) -> None:
        if max_items < 2 or max_bytes < 1:
            raise ValueError("queue bounds must allow a config and IDR")
        self.max_items = max_items
        self.max_bytes = max_bytes
        self._items: list[EncodedAccessUnit] = []
        self._config: EncodedAccessUnit | None = None
        self._config_consumed = False
        self._decodable = False
        self._lock = threading.Lock()

    def put(self, unit: EncodedAccessUnit) -> QueueResult:
        with self._lock:
            if unit.kind == AccessUnitKind.DISCONTINUITY:
                self._reset()
                return QueueResult.DROPPED_UNTIL_IDR
            if unit.kind == AccessUnitKind.CONFIG:
                if self._config is not None and self._config.payload == unit.payload:
                    return QueueResult.ACCEPTED
                self._reset()
                if len(unit.payload) > self.max_bytes:
                    self._decodable = False
                    return QueueResult.OVERFLOW_RECOVERY
                self._config = unit
                self._config_consumed = False
                self._append(unit)
                return QueueResult.ACCEPTED
            if unit.kind == AccessUnitKind.IDR:
                if self._config is None:
                    self._reset()
                    return QueueResult.OVERFLOW_RECOVERY
                needs_config = not self._config_consumed
                self._clear_items()
                needed = (self._config, unit) if needs_config else (unit,)
                if not self._fits(needed):
                    self._reset()
                    return QueueResult.OVERFLOW_RECOVERY
                if needs_config:
                    self._append(self._config)
                self._append(unit)
                self._decodable = True
                return QueueResult.ACCEPTED
            if not self._decodable:
                return QueueResult.DROPPED_UNTIL_IDR
            if not self._fits((unit,)):
                self._reset()
                return QueueResult.OVERFLOW_RECOVERY
            self._append(unit)
            return QueueResult.ACCEPTED

    def get(self) -> EncodedAccessUnit | None:
        with self._lock:
            if not self._items:
                return None
            unit = self._items.pop(0)
            if unit.kind == AccessUnitKind.CONFIG:
                self._config_consumed = True
            return unit

    def mark_discontinuity(self) -> None:
        with self._lock:
            self._reset()

    @property
    def depth(self) -> int:
        with self._lock:
            return len(self._items)

    @property
    def byte_depth(self) -> int:
        with self._lock:
            return (len(self._config.payload) if self._config else 0) + sum(
                len(item.payload) for item in self._items if item.kind != AccessUnitKind.CONFIG
            )

    def _fits(self, units: tuple[EncodedAccessUnit, ...]) -> bool:
        existing_config = self._config
        configs = [unit for unit in units if unit.kind == AccessUnitKind.CONFIG]
        config = configs[-1] if configs else existing_config
        config_bytes = len(config.payload) if config else 0
        queued_bytes = sum(len(item.payload) for item in self._items if item.kind != AccessUnitKind.CONFIG)
        added_bytes = sum(len(unit.payload) for unit in units if unit.kind != AccessUnitKind.CONFIG)
        return (len(self._items) + len(units) <= self.max_items and
                config_bytes + queued_bytes + added_bytes <= self.max_bytes)

    def _append(self, unit: EncodedAccessUnit) -> None:
        self._items.append(unit)

    def _clear_items(self) -> None:
        self._items.clear()

    def _reset(self) -> None:
        self._clear_items()
        self._config = None
        self._config_consumed = False
        self._decodable = False


@dataclass(frozen=True)
class DriverConsent:
    grant_id: str


@dataclass
class _Subscription:
    feed_id: str
    profile: QualityProfile
    queue: SubscriberQueue[EncodedAccessUnit]
    consent: DriverConsent | None
    closed: bool = False


@dataclass
class _Demand:
    count: int
    stop_at: float
    creating: bool = True
    error: BaseException | None = None


class Subscription:
    def __init__(self, owner: "MediaSession", subscriber_id: int) -> None:
        self._owner = owner
        self.subscriber_id = subscriber_id

    def get(self) -> EncodedAccessUnit | None:
        return self._owner.get(self.subscriber_id)

    def close(self) -> None:
        self._owner.unsubscribe(self.subscriber_id)


class MediaSession:
    """Deduplicates source work per feed and encode work per profile."""

    def __init__(self, source: Source, encoder: Encoder, *,
                 queue_items: int = 32, queue_bytes: int = 2_000_000,
                 idle_seconds: float = 0.5, max_subscribers: int = 16,
                 max_total_queue_bytes: int = 32 * 1024 * 1024,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if idle_seconds <= 0:
            raise ValueError("idle timeout must be positive")
        # Validate configured per-subscriber bounds before any feed is acquired.
        SubscriberQueue(queue_items, queue_bytes)
        if max_subscribers < 1 or max_total_queue_bytes < queue_bytes:
            raise ValueError("invalid aggregate subscriber budget")
        self.source, self.encoder = source, encoder
        self.queue_items, self.queue_bytes = queue_items, queue_bytes
        self.max_subscribers = max_subscribers
        self.max_total_queue_bytes = max_total_queue_bytes
        self.idle_seconds, self._clock = idle_seconds, clock
        self._lock = threading.RLock()
        self._condition = threading.Condition(self._lock)
        # A slow acquire/encode/release for one feed must not block unrelated feeds.
        # The feed lock also serializes source lifetime with encoder use and teardown.
        self._feed_locks = {feed: threading.RLock() for feed in CANONICAL_FEEDS}
        self._next_id = itertools.count(1)
        self._subscriptions: dict[int, _Subscription] = {}
        self._demand: dict[tuple[str, QualityProfile], _Demand] = {}
        self._source_refs: dict[str, int] = {}
        self._driver_grants: dict[str, int] = {}
        self._driver_epoch = 0
        self._reserved_subscribers = 0
        self._reserved_queue_bytes = 0
        self._teardown_faults: dict[tuple[str, QualityProfile | None], BaseException] = {}

    def grant_driver(self, consent: DriverConsent) -> None:
        if not consent.grant_id:
            raise ValueError("driver consent requires an explicit grant id")
        with self._condition:
            self._driver_epoch += 1
            self._driver_grants[consent.grant_id] = self._driver_epoch

    def revoke_driver(self, consent: DriverConsent) -> None:
        with self._condition:
            self._driver_epoch += 1
            self._driver_grants.pop(consent.grant_id, None)
            for subscriber_id, sub in list(self._subscriptions.items()):
                if sub.feed_id == "driver" and sub.consent == consent:
                    self._remove_subscription_locked(subscriber_id)
            self._condition.notify_all()

    def subscribe(self, feed_id: str, profile: QualityProfile,
                  *, consent: DriverConsent | None = None,
                  queue_items: int | None = None,
                  queue_bytes: int | None = None) -> Subscription:
        require_feed(feed_id)
        if profile not in (PRIMARY, SECONDARY):
            raise ValueError("unsupported quality profile")
        item_limit = self.queue_items if queue_items is None else queue_items
        byte_limit = self.queue_bytes if queue_bytes is None else queue_bytes
        queue = SubscriberQueue(item_limit, byte_limit)
        key = (feed_id, profile)
        feed_lock = self._feed_locks[feed_id]
        with feed_lock:
            with self._condition:
                fault = self._teardown_faults.get((feed_id, None)) or self._teardown_faults.get(key)
                if fault is not None:
                    raise RuntimeError("media resource teardown is unresolved") from fault
                self._reserve_capacity_locked(byte_limit)
                try:
                    grant_epoch = self._require_driver_grant(feed_id, consent)
                except BaseException:
                    self._release_capacity_locked(byte_limit)
                    raise
                demand = self._demand.get(key)
                if demand is not None:
                    if demand.creating:
                        # Same-feed creation is serialized by feed_lock; this is an invariant.
                        self._release_capacity_locked(byte_limit)
                        raise RuntimeError("feed demand is unexpectedly being created")
                    if demand.error:
                        self._release_capacity_locked(byte_limit)
                        raise RuntimeError("source acquisition failed") from demand.error
                    demand.count += 1
                    demand.stop_at = float("inf")
                    try:
                        self._require_driver_grant(feed_id, consent, grant_epoch)
                        subscriber_id = next(self._next_id)
                        self._subscriptions[subscriber_id] = _Subscription(feed_id, profile, queue, consent)
                        return Subscription(self, subscriber_id)
                    except BaseException:
                        self._release_demand(key)
                        self._release_capacity_locked(byte_limit)
                        raise

                demand = _Demand(0, float("inf"), creating=True)
                self._demand[key] = demand
                source_needed = self._source_refs.get(feed_id, 0) == 0

            source_attempted = False
            encoder_attempted = False
            try:
                if source_needed:
                    source_attempted = True
                    self.source.acquire(feed_id)
                encoder_attempted = True
                self.encoder.acquire(feed_id, profile)
            except BaseException as exc:
                rollback_errors = []
                encoder_rollback_failed = False
                if encoder_attempted:
                    try:
                        self.encoder.release(feed_id, profile)
                    except Exception as cleanup_exc:
                        encoder_rollback_failed = True
                        rollback_errors.append((key, cleanup_exc))
                if source_attempted and not encoder_rollback_failed:
                    try:
                        self.source.release(feed_id)
                    except Exception as cleanup_exc:
                        rollback_errors.append(((feed_id, None), cleanup_exc))
                with self._condition:
                    for fault_key, cleanup_exc in rollback_errors:
                        self._teardown_faults[fault_key] = cleanup_exc
                    if encoder_rollback_failed:
                        self._teardown_faults[(feed_id, None)] = rollback_errors[0][1]
                    if source_attempted and (encoder_rollback_failed or any(
                        fault_key == (feed_id, None) for fault_key, _ in rollback_errors
                    )):
                        self._source_refs[feed_id] = 1
                    if self._demand.get(key) is demand:
                        del self._demand[key]
                    demand.error = exc
                    demand.creating = False
                    self._release_capacity_locked(byte_limit)
                    self._condition.notify_all()
                if rollback_errors:
                    raise RuntimeError("media acquisition rollback failed") from exc
                raise

            registration_error = None
            source_ref_committed = False
            with self._condition:
                try:
                    self._require_driver_grant(feed_id, consent, grant_epoch)
                    self._source_refs[feed_id] = self._source_refs.get(feed_id, 0) + 1
                    source_ref_committed = True
                    demand.count = 1
                    demand.creating = False
                    subscriber_id = next(self._next_id)
                    self._subscriptions[subscriber_id] = _Subscription(feed_id, profile, queue, consent)
                    self._condition.notify_all()
                    return Subscription(self, subscriber_id)
                except BaseException as exc:
                    if source_ref_committed:
                        remaining = self._source_refs[feed_id] - 1
                        if remaining:
                            self._source_refs[feed_id] = remaining
                        else:
                            del self._source_refs[feed_id]
                    if self._demand.get(key) is demand:
                        del self._demand[key]
                    demand.error = exc
                    demand.creating = False
                    self._release_capacity_locked(byte_limit)
                    registration_error = exc
                    self._condition.notify_all()
            # The grant may have been revoked during source/encoder acquisition.
            rollback_errors = []
            encoder_rollback_failed = False
            try:
                self.encoder.release(feed_id, profile)
            except Exception as cleanup_exc:
                encoder_rollback_failed = True
                rollback_errors.append((key, cleanup_exc))
            if source_needed and not encoder_rollback_failed:
                try:
                    self.source.release(feed_id)
                except Exception as cleanup_exc:
                    rollback_errors.append(((feed_id, None), cleanup_exc))
            if rollback_errors:
                with self._condition:
                    for fault_key, cleanup_exc in rollback_errors:
                        self._teardown_faults[fault_key] = cleanup_exc
                    if encoder_rollback_failed:
                        self._teardown_faults[(feed_id, None)] = rollback_errors[0][1]
                    if source_needed and (encoder_rollback_failed or any(
                        fault_key == (feed_id, None) for fault_key, _ in rollback_errors
                    )):
                        self._source_refs[feed_id] = 1
            if rollback_errors:
                raise RuntimeError("media acquisition rollback failed") from registration_error
            raise registration_error

    def publish(self, frame: CapturedFrame) -> dict[int, QueueResult]:
        with self._feed_locks[frame.feed_id]:
            with self._condition:
                targets = [(sid, sub) for sid, sub in self._subscriptions.items()
                           if sub.feed_id == frame.feed_id and not sub.closed]
                profiles = {sub.profile for _, sub in targets}
            results: dict[int, QueueResult] = {}
            encoded_by_profile = {}
            try:
                for profile in profiles:
                    units = self.encoder.encode(frame, profile)
                    if not isinstance(units, tuple) or any(
                        not isinstance(unit, EncodedAccessUnit)
                        or unit.feed_id != frame.feed_id
                        or unit.sequence != frame.sequence
                        or unit.captured_at_ns != frame.captured_at_ns
                        or unit.clock_domain != frame.clock_domain
                        or unit.profile != profile
                        for unit in units
                    ):
                        raise ValueError("encoder returned mismatched access-unit metadata")
                    encoded_by_profile[profile] = units
            except BaseException:
                with self._condition:
                    for sid, sub in targets:
                        if self._subscriptions.get(sid) is sub:
                            sub.queue.mark_discontinuity()
                raise
            with self._condition:
                for sid, sub in targets:
                    if self._subscriptions.get(sid) is not sub or sub.closed:
                        continue
                    if sub.feed_id == "driver" and (
                        sub.consent is None or sub.consent.grant_id not in self._driver_grants
                    ):
                        self._remove_subscription_locked(sid)
                        continue
                    units = encoded_by_profile[sub.profile]
                    if not units:
                        sub.queue.mark_discontinuity()
                        result = QueueResult.DROPPED_UNTIL_IDR
                    else:
                        result = QueueResult.ACCEPTED
                        for unit in units:
                            result = sub.queue.put(unit)
                            if unit.kind != AccessUnitKind.DISCONTINUITY and result != QueueResult.ACCEPTED:
                                break
                    results[sid] = result
                self._condition.notify_all()
            return results

    def get(self, subscriber_id: int) -> EncodedAccessUnit | None:
        with self._condition:
            sub = self._subscriptions.get(subscriber_id)
            if sub is None or sub.closed:
                return None
            return sub.queue.get()

    def unsubscribe(self, subscriber_id: int) -> None:
        with self._condition:
            self._remove_subscription_locked(subscriber_id)

    def cleanup_idle(self) -> tuple[tuple[str, QualityProfile], ...]:
        with self._condition:
            now = self._clock()
            grouped: dict[str, list[tuple[str, QualityProfile]]] = {}
            for key, demand in self._demand.items():
                if demand.count == 0 and not demand.creating and demand.stop_at <= now:
                    grouped.setdefault(key[0], []).append(key)
        expired = []
        errors = []
        for feed_id, candidate_keys in grouped.items():
            with self._feed_locks[feed_id]:
                with self._condition:
                    now = self._clock()
                    keys = [key for key in candidate_keys
                            if (self._demand.get(key) is not None
                                and self._demand[key].count == 0
                                and not self._demand[key].creating
                                and self._demand[key].stop_at <= now)]
                    if not keys:
                        continue
                    for key in keys:
                        del self._demand[key]
                    expired.extend(keys)
                    remaining = self._source_refs.get(feed_id, 0) - len(keys)
                    if remaining < 0:
                        raise RuntimeError("source reference count underflow")
                    if remaining:
                        self._source_refs[feed_id] = remaining
                    else:
                        del self._source_refs[feed_id]
                encoder_failures = []
                for key in keys:
                    try:
                        self.encoder.release(feed_id, key[1])
                    except Exception as exc:
                        errors.append(exc)
                        with self._condition:
                            self._teardown_faults[key] = exc
                            self._teardown_faults[(feed_id, None)] = exc
                        encoder_failures.append(exc)
                with self._condition:
                    release_source = feed_id not in self._source_refs
                    prior_encoder_fault = any(
                        fault_feed == feed_id and profile is not None
                        for fault_feed, profile in self._teardown_faults
                    )
                    if release_source and (encoder_failures or prior_encoder_fault):
                        # Keep source memory alive while any encoder teardown is uncertain.
                        self._source_refs[feed_id] = 1
                        release_source = False
                if release_source:
                    try:
                        self.source.release(feed_id)
                    except Exception as exc:
                        errors.append(exc)
                        with self._condition:
                            self._teardown_faults[(feed_id, None)] = exc
                            self._source_refs[feed_id] = 1
        if errors:
            raise RuntimeError("media teardown failed") from errors[0]
        return tuple(expired)

    def _require_driver_grant(self, feed_id: str, consent: DriverConsent | None,
                              expected_epoch: int | None = None) -> int | None:
        if feed_id != "driver":
            return None
        current = None if consent is None else self._driver_grants.get(consent.grant_id)
        if current is None or (expected_epoch is not None and current != expected_epoch):
            raise PermissionError("driver feed requires an active explicit consent grant")
        return current

    def _reserve_capacity_locked(self, queue_bytes: int) -> None:
        if self._reserved_subscribers >= self.max_subscribers:
            raise RuntimeError("subscriber limit reached")
        if self._reserved_queue_bytes + queue_bytes > self.max_total_queue_bytes:
            raise RuntimeError("aggregate queue memory limit reached")
        self._reserved_subscribers += 1
        self._reserved_queue_bytes += queue_bytes

    def _release_capacity_locked(self, queue_bytes: int) -> None:
        self._reserved_subscribers -= 1
        self._reserved_queue_bytes -= queue_bytes

    def _remove_subscription_locked(self, subscriber_id: int) -> None:
        sub = self._subscriptions.pop(subscriber_id, None)
        if sub is None:
            return
        sub.closed = True
        sub.queue.mark_discontinuity()
        self._release_demand((sub.feed_id, sub.profile))
        self._release_capacity_locked(sub.queue.max_bytes)

    def demand_count(self, feed_id: str, profile: QualityProfile) -> int:
        with self._condition:
            demand = self._demand.get((feed_id, profile))
            return demand.count if demand else 0

    def _release_demand(self, key: tuple[str, QualityProfile]) -> None:
        demand = self._demand.get(key)
        if demand is None:
            return
        demand.count -= 1
        if demand.count == 0:
            demand.stop_at = self._clock() + self.idle_seconds
