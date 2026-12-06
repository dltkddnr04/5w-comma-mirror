"""Read-only raw road-camera adapters for the pinned ZoomPilot VisionIPC API.

The supported source here is raw camera NV12 from ``camerad``. At pinned
ZoomPilot commit 62258a0d7ca1cbcf2267013bf2f77319fddb3ba0:

* ``openpilot/selfdrive/modeld/modeld.py:252-277`` enumerates
  ``VisionIpcClient.available_streams("camerad", block=False)`` and connects
  to wide and narrow streams through ``VisionIpcClient("camerad", stream,
  True)``. Its conflate flag is the upstream latest-frame behavior.
* ``openpilot/cereal/visionipc.py:4-6`` assigns stream IDs 0 to narrow road
  and 2 to wide road. Camera state topic names are
  ``narrowRoadCameraState`` and ``wideRoadCameraState``.
* ``msgq_repo/msgq/visionipc/visionipc_client.cc:31-107`` imports shared
  VisionBufs and returns a ring-buffer view from ``recv``. That view is reused
  by later frames, so this adapter copies bytes before returning a frame.
* ``msgq_repo/msgq/visionipc/visionbuf.h:19-39`` exposes width, height,
  stride, UV offset, and Y/UV planes. The NV12 layout is also used by
  ``openpilot/selfdrive/modeld/modeld.py`` via ``get_nv12_info``.
* ``msgq_repo/msgq/visionipc/visionipc.h:16-21`` defines frame ID and SOF/EOF
  timestamps in nanoseconds. ``openpilot/system/camerad/cameras/spectra.cc:1523-1528``
  computes processing time from ``nanos_since_boot() - timestamp_eof``;
  [`nanos_since_boot()`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/common/timing.h)
  uses ``clock_gettime(CLOCK_BOOTTIME)``. Freshness therefore uses
  CLOCK_BOOTTIME; Python ``time.monotonic_ns()`` uses CLOCK_MONOTONIC, which may
  diverge after suspend and must not be compared to these source timestamps.
  ``openpilot/selfdrive/modeld/dmonitoringmodeld.py:150-154`` reads
  frame ID and SOF time from the same client API.

The existing loggerd road encoders are not reused as H.264: at this commit
``loggerd.h:18`` selects FULL_HEVC on device for the standard road encoder,
while the separate ``livestream*EncodeData`` outputs are marked live at
``loggerd.h:122-151``. ``process_config.py:72-73`` gates the live-stream
process on ``IsLiveStreaming``; ``athenad.py:842-843`` toggles that Param to
start WebRTC streaming. This adapter does not toggle those processes, Params,
recording, camera capture, or existing streams.

Hardware source availability, actual AGNOS Python binding behavior, and
pixel-format orientation were not exercised on comma four. Frames retain the
VisionIPC buffer's native orientation and exact stride/UV offset; callers must
not infer rotation from this adapter.

Pinned [`video.py`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/webrtc/device/video.py#L33-L72)
also passively reads ``livestreamWideRoadEncodeData`` for ``wide`` and
``livestreamNarrowRoadEncodeData`` for ``narrow`` with conflated Cereal
subscriptions. The corresponding ``loggerd.h:122-151`` streams are H.264
``is_live`` outputs and may not exist unless an independent publisher is
already active. ``H264CerealSource`` only subscribes and polls; it never changes
Params, requests keyframes, starts an encoder/webrtcd, or opens its endpoint.
It drops startup/gapped streams until a codec header and IDR establish a
decodable boundary. Availability is conditional and unverified on hardware.

VisionIPC reader slots are retained for the lifetime of this source process:
the pinned Mici CameraView implementation warns that destroying a
VisionIpcClient does not reclaim its msgq reader slot. Idle demand therefore
sets a feed's reference count to zero but keeps its connected client for reuse.
"""

from __future__ import annotations

from dataclasses import dataclass
import importlib
import threading
import time
import uuid
from typing import Callable, Mapping, Protocol

from comma.media_contract import ClockDomain


PINNED_ZOOMPILOT_COMMIT = "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0"
MAX_FRAME_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_FRAME_AGE_NS = 250_000_000
BOOTTIME_CLOCK_DOMAIN = ClockDomain.BOOTTIME_NS

ROAD_FEEDS = {
    "wide": {
        "stream_name": "VISION_STREAM_WIDE_ROAD",
        "camera_state_topic": "wideRoadCameraState",
    },
    "narrow": {
        "stream_name": "VISION_STREAM_NARROW_ROAD",
        "camera_state_topic": "narrowRoadCameraState",
    },
}


class RoadSourceUnavailable(RuntimeError):
    """The requested pinned upstream camera stream cannot be read."""


class _VisionBuf(Protocol):
    data: object
    width: int
    height: int
    stride: int
    uv_offset: int


class _VisionClient(Protocol):
    @staticmethod
    def available_streams(name: str, block: bool = True) -> set[object]: ...

    def connect(self, blocking: bool = True) -> bool: ...
    def is_connected(self) -> bool: ...
    def recv(self, timeout_ms: int = 100) -> _VisionBuf | None: ...


@dataclass(frozen=True)
class RoadFrame:
    """Owned raw NV12 frame; capture and arrival timestamps use BOOTTIME."""

    feed_id: str
    epoch: str
    sequence: int
    timestamp_sof_ns: int
    timestamp_eof_ns: int
    received_at_boottime_ns: int
    clock_domain: ClockDomain
    width: int
    height: int
    stride: int
    uv_offset: int
    pixel_format: str
    orientation: str
    payload: bytes

    @property
    def capture_age_ns(self) -> int:
        return self.received_at_boottime_ns - self.timestamp_eof_ns


@dataclass
class _FeedConnection:
    client: _VisionClient
    stream_id: object
    epoch: str
    references: int = 1
    last_source_eof_ns: int | None = None
    connected: bool = True


def _default_boottime_ns() -> Callable[[], int]:
    clock_id = getattr(time, "CLOCK_BOOTTIME", None)
    clock_gettime_ns = getattr(time, "clock_gettime_ns", None)
    if clock_id is None or not callable(clock_gettime_ns):
        raise RoadSourceUnavailable("CLOCK_BOOTTIME is unavailable; refusing incomparable freshness checks")
    return lambda: clock_gettime_ns(clock_id)


H264_FEEDS = {
    "wide": "livestreamWideRoadEncodeData",
    "narrow": "livestreamNarrowRoadEncodeData",
}
V4L2_BUF_FLAG_KEYFRAME = 0x0008
MAX_H264_UNIT_BYTES = 8 * 1024 * 1024


def _annex_b_nal_types(data: bytes) -> tuple[int, ...] | None:
    """Return Annex-B NAL types; reject empty/malformed start-code streams."""
    starts: list[tuple[int, int]] = []
    i = 0
    while i + 3 <= len(data):
        if data[i:i + 4] == b"\x00\x00\x00\x01":
            starts.append((i, 4))
            i += 4
        elif data[i:i + 3] == b"\x00\x00\x01":
            starts.append((i, 3))
            i += 3
        else:
            i += 1
    if not starts:
        return None
    if any(data[:starts[0][0]]):
        raise ValueError("unexpected bytes before Annex-B start code")
    types = []
    for index, (start, prefix) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(data)
        nal = data[start + prefix:end].rstrip(b"\x00")
        if not nal or nal[0] & 0x80:
            raise ValueError("empty or invalid H.264 NAL header")
        types.append(nal[0] & 0x1F)
    if not types:
        raise ValueError("Annex-B access unit contains no NAL units")
    return tuple(types)


def _length_prefixed_nal_types(data: bytes) -> tuple[int, ...]:
    """Parse four-byte big-endian NAL lengths; fail closed on partial units."""
    types = []
    offset = 0
    while offset < len(data):
        if len(data) - offset < 4:
            raise ValueError("truncated H.264 NAL length")
        size = int.from_bytes(data[offset:offset + 4], "big")
        offset += 4
        if size < 1 or size > len(data) - offset:
            raise ValueError("invalid H.264 NAL length")
        nal = data[offset:offset + size]
        if nal[0] & 0x80:
            raise ValueError("invalid H.264 NAL header")
        types.append(nal[0] & 0x1F)
        offset += size
    if not types:
        raise ValueError("H.264 access unit contains no NAL units")
    return tuple(types)


def _h264_nal_types(data: bytes) -> tuple[int, ...]:
    """Recognize Annex-B or four-byte length framing without decoding pixels."""
    annex_b = _annex_b_nal_types(data)
    if annex_b is not None:
        return annex_b
    return _length_prefixed_nal_types(data)


class _CerealMessaging(Protocol):
    def sub_sock(self, service: str, *, conflate: bool): ...
    def recv_one_or_none(self, socket: object): ...


@dataclass(frozen=True)
class H264AccessUnit:
    """One owned H.264 AU plus its SPS/PPS header and source BOOTTIME PTS."""

    feed_id: str
    epoch: str
    sequence: int
    timestamp_eof_ns: int
    received_at_boottime_ns: int
    clock_domain: ClockDomain
    width: int
    height: int
    codec_config: bytes
    payload: bytes
    keyframe: bool


@dataclass
class _H264Connection:
    socket: object
    epoch: str
    references: int = 1
    sequence: int | None = None
    timestamp_eof_ns: int | None = None
    codec_config: bytes | None = None
    awaiting_random_access: bool = True


def _load_cereal_messaging() -> _CerealMessaging:
    try:
        return importlib.import_module("openpilot.cereal.messaging")
    except ImportError as exc:
        raise RoadSourceUnavailable("pinned Cereal messaging bindings are unavailable") from exc


class H264CerealSource:
    """Passive latest-only reader for already-published road H.264 topics.

    Conflation can skip P-frame dependencies. The reader therefore rejects
    unknown startup state and, after any gap or malformed AU, waits until a
    codec header and keyframe have been observed before forwarding again.
    Socket creation and polling are caller-owned worker operations.
    """

    def __init__(
        self,
        *,
        messaging: _CerealMessaging | None = None,
        messaging_loader: Callable[[], _CerealMessaging] = _load_cereal_messaging,
        boottime_ns: Callable[[], int] | None = None,
        max_frame_age_ns: int = DEFAULT_MAX_FRAME_AGE_NS,
        max_unit_bytes: int = MAX_H264_UNIT_BYTES,
    ) -> None:
        if max_frame_age_ns < 1 or max_unit_bytes < 1:
            raise ValueError("frame freshness and byte limits must be positive")
        self._messaging = messaging
        self._messaging_loader = messaging_loader
        self._boottime_ns = boottime_ns if boottime_ns is not None else _default_boottime_ns()
        self._max_frame_age_ns = max_frame_age_ns
        self._max_unit_bytes = max_unit_bytes
        self._lock = threading.RLock()
        self._feed_locks = {feed_id: threading.RLock() for feed_id in H264_FEEDS}
        self._connections: dict[str, _H264Connection] = {}
        self._last_error: dict[str, str] = {}

    @property
    def last_error(self) -> dict[str, str]:
        with self._lock:
            return dict(self._last_error)

    def acquire(self, feed_id: str) -> None:
        topic = self._topic(feed_id)
        with self._feed_locks[feed_id]:
            with self._lock:
                connection = self._connections.get(feed_id)
                if connection is not None:
                    if connection.references == 0:
                        connection.epoch = uuid.uuid4().hex
                        connection.sequence = None
                        connection.timestamp_eof_ns = None
                        connection.codec_config = None
                        connection.awaiting_random_access = True
                    connection.references += 1
                    return
            try:
                if self._messaging is None:
                    self._messaging = self._messaging_loader()
                socket = self._messaging.sub_sock(topic, conflate=True)
            except Exception as exc:
                with self._lock:
                    self._last_error[feed_id] = "cereal_subscription_failed"
                raise RoadSourceUnavailable(f"could not subscribe to {topic}") from exc
            with self._lock:
                self._connections[feed_id] = _H264Connection(socket=socket, epoch=uuid.uuid4().hex)
                self._last_error.pop(feed_id, None)

    def release(self, feed_id: str) -> None:
        self._topic(feed_id)
        with self._feed_locks[feed_id]:
            with self._lock:
                connection = self._connections.get(feed_id)
                if connection is None or connection.references <= 0:
                    return
                connection.references -= 1
                if connection.references == 0:
                    connection.sequence = None
                    connection.timestamp_eof_ns = None
                    connection.codec_config = None
                    connection.awaiting_random_access = True
                    # Keep the conflated socket to avoid duplicate subscriptions
                    # and resource churn across normal demand cycles.

    def read_access_unit(self, feed_id: str) -> H264AccessUnit | None:
        topic = self._topic(feed_id)
        with self._feed_locks[feed_id]:
            with self._lock:
                connection = self._connections.get(feed_id)
                if connection is None or connection.references == 0:
                    raise RoadSourceUnavailable(f"{feed_id} H.264 source is not acquired")
                messaging, socket = self._messaging, connection.socket
            try:
                event = messaging.recv_one_or_none(socket)
                if event is None:
                    self._error(feed_id, "publisher_or_frame_unavailable")
                    return None
                if not callable(getattr(event, "which", None)) or event.which() != topic:
                    self._reset_for_random_access(connection)
                    self._error(feed_id, "unexpected_cereal_topic")
                    return None
                message = getattr(event, topic)
                idx = message.idx
                sequence = self._uint32(idx.frameId, "frameId")
                timestamp_eof_ns = self._positive_u64(idx.timestampEof, "timestampEof")
                width = self._positive_int(message.width, "width")
                height = self._positive_int(message.height, "height")
                flags = self._uint32(idx.flags, "flags")
                header_view = self._byte_view(message.header, "codec header")
                payload_view = self._byte_view(message.data, "access unit")
                if header_view.nbytes > self._max_unit_bytes or payload_view.nbytes > self._max_unit_bytes:
                    raise ValueError("H.264 unit exceeds configured byte limit")
                if (header_view.nbytes + payload_view.nbytes > self._max_unit_bytes
                        or (payload_view.nbytes == 0 and header_view.nbytes == 0)):
                    raise ValueError("H.264 access unit/config is empty or oversized")
                header = header_view.tobytes()
                payload = payload_view.tobytes()

                # Upstream video.py concatenates EncodeData.header and .data
                # as a single H.264 byte stream. Validate NAL boundaries here;
                # do not infer an IDR from the V4L2 metadata flag alone.
                header_types = _h264_nal_types(header) if header else ()
                if header and not ({7, 8} <= set(header_types)):
                    raise ValueError("codec header must contain SPS and PPS NAL units")
                payload_types = _h264_nal_types(payload) if payload else ()
                contains_idr = 5 in payload_types
                keyframe_flag = bool(flags & V4L2_BUF_FLAG_KEYFRAME)
                if keyframe_flag != contains_idr:
                    self._reset_for_random_access(connection)
                    self._error(feed_id, "h264_keyframe_flag_nal_mismatch")
                    return None

                received_ns = self._boottime_ns()
                age_ns = received_ns - timestamp_eof_ns
                if age_ns < 0 or age_ns > self._max_frame_age_ns:
                    self._reset_for_random_access(connection)
                    self._error(feed_id, "h264_timestamp_stale_or_clock_mismatch")
                    return None
                if (connection.timestamp_eof_ns is not None
                        and timestamp_eof_ns < connection.timestamp_eof_ns):
                    self._reset_for_random_access(connection)
                    self._error(feed_id, "h264_source_clock_moved_backwards")
                    return None

                gap = (connection.sequence is not None
                       and sequence != ((connection.sequence + 1) & 0xFFFFFFFF))
                if gap:
                    self._reset_for_random_access(connection)
                connection.sequence = sequence
                connection.timestamp_eof_ns = timestamp_eof_ns
                if header and header != connection.codec_config:
                    connection.codec_config = header
                    connection.awaiting_random_access = True
                if not payload:
                    if connection.codec_config:
                        connection.sequence = sequence
                        connection.timestamp_eof_ns = timestamp_eof_ns
                        self._error(feed_id, "waiting_for_codec_config_and_idr")
                        return None
                    raise ValueError("H.264 frame has no codec config or access unit")
                is_keyframe = contains_idr
                if connection.awaiting_random_access:
                    if not (connection.codec_config and is_keyframe):
                        self._error(feed_id, "waiting_for_codec_config_and_idr")
                        return None
                    connection.awaiting_random_access = False

                with self._lock:
                    self._last_error.pop(feed_id, None)
                return H264AccessUnit(
                    feed_id=feed_id,
                    epoch=connection.epoch,
                    sequence=sequence,
                    timestamp_eof_ns=timestamp_eof_ns,
                    received_at_boottime_ns=received_ns,
                    clock_domain=ClockDomain.BOOTTIME_NS,
                    width=width,
                    height=height,
                    codec_config=connection.codec_config or b"",
                    payload=payload,
                    keyframe=is_keyframe,
                )
            except (AttributeError, TypeError, ValueError, BufferError):
                self._reset_for_random_access(connection)
                self._error(feed_id, "h264_metadata_invalid")
                return None
            except Exception:
                self._reset_for_random_access(connection)
                self._error(feed_id, "cereal_receive_failed")
                return None

    def _topic(self, feed_id: str) -> str:
        if feed_id not in H264_FEEDS:
            raise ValueError("H.264 source only supports canonical wide and narrow feeds")
        return H264_FEEDS[feed_id]

    def _error(self, feed_id: str, error: str) -> None:
        with self._lock:
            self._last_error[feed_id] = error

    @staticmethod
    def _reset_for_random_access(connection: _H264Connection) -> None:
        connection.codec_config = None
        connection.awaiting_random_access = True

    @staticmethod
    def _byte_view(value: object, label: str) -> memoryview:
        exported = memoryview(value)
        if exported.ndim != 1 or exported.itemsize != 1 or not exported.contiguous:
            raise ValueError(f"H.264 {label} must export contiguous bytes")
        return exported

    @classmethod
    def _uint32(cls, value: object, name: str) -> int:
        if (not isinstance(value, int) or isinstance(value, bool)
                or not 0 <= value <= 0xFFFFFFFF):
            raise ValueError(f"invalid H.264 {name}")
        return value

    @staticmethod
    def _positive_int(value: object, name: str) -> int:
        if (not isinstance(value, int) or isinstance(value, bool)
                or not 0 < value <= 0xFFFFFFFF):
            raise ValueError(f"invalid H.264 {name}")
        return value

    @staticmethod
    def _positive_u64(value: object, name: str) -> int:
        if (not isinstance(value, int) or isinstance(value, bool)
                or not 0 < value <= 0xFFFFFFFFFFFFFFFF):
            raise ValueError(f"invalid H.264 {name}")
        return value


def _load_upstream_bindings():
    try:
        visionipc = importlib.import_module("openpilot.cereal.visionipc")
        client_module = importlib.import_module("msgq.visionipc")
        return visionipc.VisionStreamType, client_module.VisionIpcClient
    except (ImportError, AttributeError) as exc:
        raise RoadSourceUnavailable(
            "pinned ZoomPilot VisionIPC Python bindings are unavailable"
        ) from exc


class VisionIpcRoadSource:
    """Demand-driven VisionIPC reader for only the wide and narrow road feeds.

    Calls to ``recv`` run in the source worker, never in the ZoomPilot render
    callback. The upstream VisionIpcClient uses a conflated subscription so a
    slow reader sees recent frames instead of accumulating a frame queue.
    """

    def __init__(
        self,
        *,
        client_factory: Callable[[str, object, bool], _VisionClient] | None = None,
        stream_types: Mapping[str, object] | None = None,
        boottime_ns: Callable[[], int] | None = None,
        max_frame_age_ns: int = DEFAULT_MAX_FRAME_AGE_NS,
        max_frame_bytes: int = MAX_FRAME_BYTES,
    ) -> None:
        if max_frame_age_ns < 1 or max_frame_bytes < 1:
            raise ValueError("frame freshness and byte limits must be positive")
        self._client_factory = client_factory
        self._stream_types = dict(stream_types) if stream_types is not None else None
        self._boottime_ns = boottime_ns if boottime_ns is not None else _default_boottime_ns()
        self._max_frame_age_ns = max_frame_age_ns
        self._max_frame_bytes = max_frame_bytes
        self._lock = threading.RLock()
        self._feed_locks = {feed_id: threading.RLock() for feed_id in ROAD_FEEDS}
        self._connections: dict[str, _FeedConnection] = {}
        self._last_error: dict[str, str] = {}

    @property
    def last_error(self) -> dict[str, str]:
        with self._lock:
            return dict(self._last_error)

    def acquire(self, feed_id: str) -> None:
        stream_id = self._stream_id(feed_id)
        with self._feed_locks[feed_id]:
            with self._lock:
                connection = self._connections.get(feed_id)
                reconnect = connection is not None and connection.references == 0 and not connection.connected
                if connection is not None and connection.references == 0:
                    connection.epoch = uuid.uuid4().hex
                    connection.last_source_eof_ns = None

            if connection is not None:
                if reconnect:
                    # connect() remaps only this feed's retained buffers. Keep
                    # its feed lock, but never hold the shared source lock
                    # while a VisionIPC reconnect is in progress.
                    try:
                        connected = bool(connection.client.connect(False))
                    except Exception:
                        connected = False
                    with self._lock:
                        if self._connections.get(feed_id) is not connection:
                            raise RoadSourceUnavailable(
                                f"camerad {feed_id} road connection changed during reconnect"
                            )
                        connection.connected = connected
                        if connected:
                            self._last_error.pop(feed_id, None)
                        else:
                            self._last_error[feed_id] = "camera_stream_connect_failed"
                    if not connected:
                        raise RoadSourceUnavailable(
                            f"camerad {feed_id} road stream connect failed"
                        )
                with self._lock:
                    if self._connections.get(feed_id) is not connection:
                        raise RoadSourceUnavailable(
                            f"camerad {feed_id} road connection changed during acquire"
                        )
                    connection.references += 1
                    self._last_error.pop(feed_id, None)
                return

            client_factory = self._bindings()
            try:
                available = client_factory.available_streams("camerad", block=False)
            except Exception as exc:
                with self._lock:
                    self._last_error[feed_id] = "visionipc_discovery_failed"
                raise RoadSourceUnavailable("camerad stream discovery failed") from exc
            if stream_id not in available:
                with self._lock:
                    self._last_error[feed_id] = "camera_stream_unavailable"
                raise RoadSourceUnavailable(f"camerad {feed_id} road stream is unavailable")

            client = client_factory("camerad", stream_id, True)
            try:
                connected = bool(client.connect(False))
                connection = _FeedConnection(
                    client=client,
                    stream_id=stream_id,
                    epoch=uuid.uuid4().hex,
                    references=1 if connected else 0,
                    connected=connected,
                )
                with self._lock:
                    self._connections[feed_id] = connection
                if not connected:
                    with self._lock:
                        self._last_error[feed_id] = "camera_stream_connect_failed"
                    raise RoadSourceUnavailable(f"camerad {feed_id} road stream connect failed")
            except RoadSourceUnavailable:
                raise
            except Exception as exc:
                with self._lock:
                    self._connections[feed_id] = _FeedConnection(
                        client=client,
                        stream_id=stream_id,
                        epoch=uuid.uuid4().hex,
                        references=0,
                        connected=False,
                    )
                    self._last_error[feed_id] = "camera_stream_connect_failed"
                raise RoadSourceUnavailable(f"camerad {feed_id} road stream connect failed") from exc
            with self._lock:
                self._last_error.pop(feed_id, None)

    def release(self, feed_id: str) -> None:
        self._stream_id(feed_id)
        with self._feed_locks[feed_id]:
            with self._lock:
                connection = self._connections.get(feed_id)
                if connection is None:
                    return
                if connection.references <= 0:
                    return
                connection.references -= 1
                # Do not destroy or close the VisionIpcClient here. Mici's
                # CameraView notes that its msgq reader slot is not reclaimed
                # when a client is destroyed, so retain one slot per feed.

    def read_frame(self, feed_id: str) -> RoadFrame | None:
        """Return one fresh owned frame, or None when no fresh frame is ready."""
        self._stream_id(feed_id)
        with self._feed_locks[feed_id]:
            with self._lock:
                connection = self._connections.get(feed_id)
                if connection is None or connection.references == 0:
                    raise RoadSourceUnavailable(f"camerad {feed_id} road stream is not acquired")
                client = connection.client
                epoch = connection.epoch
            try:
                # The pinned binding defaults to a 100ms poll. Explicitly use
                # zero timeout so latest-frame reads never wait on this worker.
                buffer = client.recv(timeout_ms=0)
            except Exception as exc:
                # A receive exception means this VisionIPC connection cannot
                # be trusted to produce another frame. Mark only this feed
                # disconnected and let the dispatcher retire its lease; the
                # next demand acquisition reconnects the retained reader slot.
                self._mark_disconnected(feed_id, connection, "visionipc_receive_failed")
                raise RoadSourceUnavailable(
                    f"camerad {feed_id} VisionIPC receive failed"
                ) from exc
            if buffer is None:
                # Pinned recv() uses None both for an ordinary empty poll and
                # for server restart (bad index/server_id). Its separate
                # is_connected() API distinguishes those cases.
                is_connected = getattr(client, "is_connected", None)
                if callable(is_connected):
                    try:
                        connected = bool(is_connected())
                    except Exception as exc:
                        self._mark_disconnected(feed_id, connection, "visionipc_state_failed")
                        raise RoadSourceUnavailable(
                            f"camerad {feed_id} VisionIPC state check failed"
                        ) from exc
                    if not connected:
                        self._mark_disconnected(feed_id, connection, "visionipc_server_restarted")
                        raise RoadSourceUnavailable(
                            f"camerad {feed_id} VisionIPC server restarted"
                        )
                return None
            try:
                received_ns = self._boottime_ns()
                sequence = self._nonnegative_int(getattr(client, "frame_id", None), "frame_id")
                timestamp_sof_ns = self._positive_int(
                    getattr(client, "timestamp_sof", None), "timestamp_sof"
                )
                timestamp_eof_ns = self._positive_int(
                    getattr(client, "timestamp_eof", None), "timestamp_eof"
                )
                if timestamp_eof_ns < timestamp_sof_ns:
                    raise ValueError("camera EOF timestamp precedes SOF")
                if connection.last_source_eof_ns is not None and timestamp_eof_ns < connection.last_source_eof_ns:
                    with self._lock:
                        self._last_error[feed_id] = "camera_source_clock_moved_backwards"
                    return None
                age_ns = received_ns - timestamp_eof_ns
                if age_ns < 0 or age_ns > self._max_frame_age_ns:
                    with self._lock:
                        self._last_error[feed_id] = "camera_frame_stale_or_clock_mismatch"
                    return None

                width = self._positive_int(getattr(buffer, "width", None), "width")
                height = self._positive_int(getattr(buffer, "height", None), "height")
                stride = self._positive_int(getattr(buffer, "stride", None), "stride")
                uv_offset = self._positive_int(getattr(buffer, "uv_offset", None), "uv_offset")
                if stride < width or uv_offset < stride * height:
                    raise ValueError("invalid VisionIPC Y/UV plane layout")
                exported = memoryview(buffer.data)
                # The pinned Cython VisionBuf exposes data as a memoryview and
                # has no `len` attribute. Use nbytes (not len, which counts
                # elements) and validate the exact exported byte layout before
                # copying from the shared ring buffer.
                if exported.ndim != 1 or exported.itemsize != 1 or not exported.contiguous:
                    raise ValueError("VisionIPC data must export a contiguous byte vector")
                exported_size = exported.nbytes
                if exported_size <= 0:
                    raise ValueError("VisionIPC frame buffer is empty")
                if exported_size > self._max_frame_bytes:
                    raise ValueError("VisionIPC frame exceeds configured byte limit")
                payload = exported.tobytes()
                if len(payload) != exported_size:
                    raise ValueError("VisionIPC exported byte count changed during copy")
                # The UV plane must contain at least ceil(height / 2) rows.
                if uv_offset > exported_size or exported_size - uv_offset < stride * ((height + 1) // 2):
                    raise ValueError("VisionIPC UV plane is truncated")
                with self._lock:
                    self._last_error.pop(feed_id, None)
                    connection.last_source_eof_ns = timestamp_eof_ns
                return RoadFrame(
                    feed_id=feed_id,
                    epoch=epoch,
                    sequence=sequence,
                    timestamp_sof_ns=timestamp_sof_ns,
                    timestamp_eof_ns=timestamp_eof_ns,
                    received_at_boottime_ns=received_ns,
                    clock_domain=BOOTTIME_CLOCK_DOMAIN,
                    width=width,
                    height=height,
                    stride=stride,
                    uv_offset=uv_offset,
                    pixel_format="NV12",
                    orientation="upstream_native",
                    payload=payload,
                )
            except (AttributeError, TypeError, ValueError, BufferError) as exc:
                with self._lock:
                    self._last_error[feed_id] = "camera_frame_metadata_invalid"
                return None
            except Exception as exc:
                with self._lock:
                    self._last_error[feed_id] = "visionipc_receive_failed"
                return None

    def _mark_disconnected(self, feed_id: str, connection: _FeedConnection, reason: str) -> None:
        with self._lock:
            if self._connections.get(feed_id) is connection:
                connection.connected = False
                self._last_error[feed_id] = reason

    def _stream_id(self, feed_id: str) -> object:
        if feed_id not in ROAD_FEEDS:
            raise ValueError("road source only supports canonical wide and narrow feeds")
        if self._stream_types is not None:
            if feed_id not in self._stream_types:
                raise RoadSourceUnavailable(f"no VisionIPC stream mapping for {feed_id}")
            return self._stream_types[feed_id]
        vision_stream_type, _ = _load_upstream_bindings()
        name = ROAD_FEEDS[feed_id]["stream_name"]
        try:
            return getattr(vision_stream_type, name)
        except AttributeError as exc:
            raise RoadSourceUnavailable(f"upstream stream enum {name} is unavailable") from exc

    def _bindings(self):
        client_factory = self._client_factory
        if client_factory is None:
            _, client_factory = _load_upstream_bindings()
        return client_factory

    @staticmethod
    def _positive_int(value: object, name: str) -> int:
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"invalid VisionIPC {name}")
        return value

    @staticmethod
    def _nonnegative_int(value: object, name: str) -> int:
        if (not isinstance(value, int) or isinstance(value, bool)
                or not 0 <= value <= 0xFFFFFFFF):
            raise ValueError(f"invalid VisionIPC {name}")
        return value
