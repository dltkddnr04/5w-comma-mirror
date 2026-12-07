"""Consent-gated, read-only adapter for ZoomPilot's cabin camera and DM model.

Pinned source evidence (ZoomPilot commit 62258a0d7ca1cbcf2267013bf2f77319fddb3ba0):

* [`CameraView`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/ui/onroad/cameraview.py#L31-L39)
  constructs `VisionIpcClient("camerad", stream, conflate=True)`, calls
  `recv(timeout_ms=0)` without waiting in render ([lines 113-123](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/ui/onroad/cameraview.py#L113-L123)),
  and flips the cabin image horizontally at NV12 draw time
  ([lines 134-157](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/ui/onroad/cameraview.py#L134-L157)).
  That presentation flip does not modify the shared VisionIPC bytes copied by
  this adapter; the owned payload therefore remains unmirrored.
* [`VISION_STREAM_CABIN`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/visionipc.py#L4-L8)
  is stream id 1. The actual DM model process subscribes to that same
  `camerad` stream and passes the received buffer's frame id into
  `DriverStateV2` ([`dmonitoringmodeld.py`, lines 116-155](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/modeld/dmonitoringmodeld.py#L116-L155)).
  This proves frame-id alignment for the model observation; it does not prove
  a pixel-coordinate transform for a new renderer.
* [`log.capnp`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/log.capnp#L212-L220)
  defines `FrameData.frameId/timestampEof`; [`DriverStateV2`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/log.capnp#L2134-L2155)
  carries the corresponding frame id and face, eye, and sunglasses model
  fields. Only the shared frame id is used to join these data. A publication
  timestamp is never substituted for the camera capture timestamp.
* [`services.py`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/services.py#L67-L71)
  lists `cabinCameraState` and `driverStateV2` at 20 Hz.
* The bound [`visionipc_py.cc`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/visionipc/visionipc_py.cc#L25-L40)
  exports `VisionBuf.data/width/height/stride/uv_offset` and
  [`VisionIpcClient`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/visionipc/visionipc_py.cc#L70-L112)
  exports `available_streams`, `connect`, `is_connected`, nonblocking-capable
  `recv(timeout_ms=...)`, `frame_id`, `timestamp_sof`, and `valid`.
* [`cereal.messaging`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/messaging/__init__.py#L45-L55)
  creates service-sized conflated SubSockets and decodes nonblocking reads in
  [`recv_one_or_none`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/messaging/__init__.py#L77-L80).
  The reader subscribes only to `driverStateV2`; event `logMonoTime` is
  nanoseconds per [`log.capnp`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/log.capnp#L3300-L3305),
  and `new_message()` fills it using Python `time.monotonic()`
  ([lines 62-71](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/messaging/__init__.py#L62-L71)).
  Frame SOF is BOOTTIME while model publication time is MONOTONIC; freshness
  uses the respective clocks and timestamp values are never compared.
  The Python binding exposes no explicit SubSocket close method
  ([`ipc_py.cc`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/ipc_py.cc#L75-L99));
  dropping its last reference invokes the C++ destructor and closes the queue
  ([`ipc.cc`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/ipc.cc#L135-L145)).
* [`common/timing.h`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/common/timing.h#L10-L17)
  defines `nanos_since_boot()` with `CLOCK_BOOTTIME`, the clock used for
  camera SOF/EOF timestamps.
* Mici [`CabinCameraView`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/ui/mici/onroad/cabin_camera_dialog.py#L14-L20)
  scales its camera transform by 1.5. The dialog also mutates Params, alert
  state, and the interactive timeout
  ([lines 42-56](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/ui/mici/onroad/cabin_camera_dialog.py#L42-L56)).
  This adapter does not import or execute that dialog. `DriverStateRenderer`
  reads both `driverMonitoringState` policy values and `driverStateV2` model
  values ([`driver_state.py`, lines 175-188](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/selfdrive/ui/mici/onroad/driver_state.py#L175-L188));
  no policy state or alert output is read here.

The existing preview's crop and model-to-display coordinate transform are not
proven to match an independent renderer. Samples therefore expose aligned raw
model values for diagnostics but always report `overlay_supported=False`.
Concrete target VisionIPC/Cereal readers remain injected so this module can be
tested without importing AGNOS bindings; target buffer lifetime and clock
domain still require parked-device verification. Optional concrete readers
below bind to the APIs exported by pinned `visionipc_py.cc` (commit
`d82c94052650503123021d5b7b42d7db8f534cd4`) and
[`cereal.messaging`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/messaging/__init__.py#L45-L55).
They import those target modules only during consent-gated `acquire()`.
VisionIpcClient destruction does not reclaim the underlying msgq reader slot;
its source stays allocated but stops reads and purges data after consent revoke.
The Cereal SubSocket has a destructor that closes its queue and is discarded
on consent revoke.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import threading
import time
from typing import Protocol

from comma.media_contract import ClockDomain


DRIVER_FEED_ID = "driver"
MONOTONIC_NS = ClockDomain.MONOTONIC_NS
BOOTTIME_NS = ClockDomain.BOOTTIME_NS
DEFAULT_FRAME_MAX_AGE_NS = 250_000_000
MAX_DRIVER_FRAME_BYTES = 8 * 1024 * 1024


def clock_boottime_ns() -> int:
    """Read CLOCK_BOOTTIME, failing closed when the platform lacks it."""
    clock_id = getattr(time, "CLOCK_BOOTTIME", None)
    if clock_id is None or not hasattr(time, "clock_gettime_ns"):
        raise RuntimeError("CLOCK_BOOTTIME is unavailable")
    return time.clock_gettime_ns(clock_id)


@dataclass(frozen=True)
class DriverConsent:
    """Opaque in-process grant; this is not a network credential."""

    grant_id: str


@dataclass(frozen=True)
class OwnedCabinFrame:
    """An owned NV12 cabin frame, copied away from reusable VisionIPC memory."""

    frame_id: int
    captured_at_ns: int
    width: int
    height: int
    stride: int
    uv_offset: int
    payload: bytes
    # Describes the owned source pixels, not ZoomPilot's later display transform.
    mirrored_horizontally: bool = False
    clock_domain: ClockDomain = BOOTTIME_NS

    def __post_init__(self) -> None:
        if not 0 <= self.frame_id <= 0xFFFFFFFF:
            raise ValueError("invalid cabin frame id")
        if self.captured_at_ns <= 0 or self.clock_domain != BOOTTIME_NS:
            raise ValueError("cabin frame requires a BOOTTIME capture timestamp")
        if self.width < 1 or self.height < 1 or self.stride < self.width:
            raise ValueError("invalid NV12 dimensions or stride")
        if self.uv_offset < self.stride * self.height:
            raise ValueError("NV12 chroma plane overlaps luma plane")
        required = self.uv_offset + self.stride * ((self.height + 1) // 2)
        if (required > MAX_DRIVER_FRAME_BYTES or not isinstance(self.payload, bytes)
                or len(self.payload) != required):
            raise ValueError("NV12 payload must be owned bytes with the exact plane size")


def own_nv12_frame(*, frame_id: int, captured_at_ns: int,
                   width: int, height: int, stride: int, uv_offset: int,
                   buffer: bytes | bytearray | memoryview) -> OwnedCabinFrame:
    """Copy the active NV12 planes before the VisionIPC ring buffer can be reused."""
    if width < 1 or height < 1 or stride < width or uv_offset < stride * height:
        raise ValueError("invalid NV12 layout")
    required = uv_offset + stride * ((height + 1) // 2)
    if required > MAX_DRIVER_FRAME_BYTES:
        raise ValueError("NV12 payload exceeds the driver frame size bound")
    view = memoryview(buffer).cast("B")
    if view.nbytes < required:
        raise ValueError("truncated NV12 buffer")
    return OwnedCabinFrame(
        frame_id=frame_id,
        captured_at_ns=captured_at_ns,
        width=width,
        height=height,
        stride=stride,
        uv_offset=uv_offset,
        payload=bytes(view[:required]),
    )


@dataclass(frozen=True)
class DriverModelData:
    face_position: tuple[float, ...]
    face_position_std: tuple[float, ...]
    face_orientation: tuple[float, ...]
    face_orientation_std: tuple[float, ...]
    face_probability: float
    left_eye_probability: float
    right_eye_probability: float
    sunglasses_probability: float

    @classmethod
    def from_cereal(cls, value) -> "DriverModelData":
        """Copy model fields from one DriverStateV2 DriverData struct."""
        def vector(name: str, minimum: int) -> tuple[float, ...]:
            result = tuple(float(item) for item in getattr(value, name))
            if not minimum <= len(result) <= 8 or not all(math.isfinite(item) for item in result):
                raise ValueError(f"invalid DriverStateV2 {name}")
            return result

        def probability(name: str) -> float:
            result = float(getattr(value, name))
            if not math.isfinite(result) or not 0.0 <= result <= 1.0:
                raise ValueError(f"invalid DriverStateV2 {name}")
            return result

        return cls(
            face_position=vector("facePosition", 2),
            face_position_std=vector("facePositionStd", 2),
            face_orientation=vector("faceOrientation", 3),
            face_orientation_std=vector("faceOrientationStd", 2),
            face_probability=probability("faceProb"),
            left_eye_probability=probability("leftEyeProb"),
            right_eye_probability=probability("rightEyeProb"),
            sunglasses_probability=probability("sunglassesProb"),
        )


@dataclass(frozen=True)
class DriverModelObservation:
    frame_id: int
    published_at_ns: int
    wheel_on_right_probability: float
    left_driver: DriverModelData
    right_driver: DriverModelData
    valid: bool
    clock_domain: ClockDomain = MONOTONIC_NS

    def __post_init__(self) -> None:
        if not 0 <= self.frame_id <= 0xFFFFFFFF:
            raise ValueError("invalid DriverStateV2 frame id")
        if self.published_at_ns <= 0 or self.clock_domain != MONOTONIC_NS:
            raise ValueError("DriverStateV2 requires a MONOTONIC publication timestamp")
        if (not math.isfinite(self.wheel_on_right_probability)
                or not 0.0 <= self.wheel_on_right_probability <= 1.0):
            raise ValueError("invalid wheelOnRightProb")

    @classmethod
    def from_cereal(cls, message, *, published_at_ns: int,
                    valid: bool) -> "DriverModelObservation":
        """Copy a Cereal `driverStateV2` message without policy-state side effects."""
        value = message.driverStateV2 if hasattr(message, "driverStateV2") else message
        return cls(
            frame_id=int(value.frameId),
            published_at_ns=published_at_ns,
            wheel_on_right_probability=float(value.wheelOnRightProb),
            left_driver=DriverModelData.from_cereal(value.leftDriverData),
            right_driver=DriverModelData.from_cereal(value.rightDriverData),
            valid=bool(valid),
        )


class CabinFrameReader(Protocol):
    def acquire(self) -> None: ...
    def release(self) -> None: ...
    def read_latest(self) -> OwnedCabinFrame | None: ...


class DriverModelReader(Protocol):
    def acquire(self) -> None: ...
    def release(self) -> None: ...
    def read_latest(self) -> DriverModelObservation | None: ...


class VisionIpcCabinReader:
    """Optional binding to the pinned AGNOS VisionIPC Python extension.

    The pinned camera path timestamps SOF with `CLOCK_BOOTTIME`, so the reader
    preserves `timestamp_sof` directly as BOOTTIME nanoseconds. The reader is
    intentionally retained after logical release because the pinned C++
    client destructor does not reclaim its msgq reader slot (source:
    `msgq_repo/msgq/visionipc/visionipc_client.cc`, destructor).
    """

    logical_only_stop = True
    process_restart_required_to_unsubscribe = True

    def __init__(self, *, module_loader=None) -> None:
        self._module_loader = module_loader or self._load_visionipc
        self._module = None
        self._client = None
        self._consent: DriverConsent | None = None
        self._active = False
        self._lock = threading.RLock()

    def grant_consent(self, consent: DriverConsent) -> None:
        if not consent.grant_id:
            raise ValueError("explicit driver consent grant is required")
        with self._lock:
            self._consent = consent

    def revoke_consent(self, consent: DriverConsent) -> None:
        with self._lock:
            if self._consent == consent:
                self._consent = None
                self._active = False

    @staticmethod
    def _load_visionipc():
        from openpilot.cereal.visionipc import VisionStreamType
        from msgq.visionipc import VisionIpcClient
        return VisionIpcClient, VisionStreamType

    def acquire(self) -> None:
        with self._lock:
            if self._active:
                return
            if self._consent is None:
                raise PermissionError("driver camera requires explicit consent")
            if self._module is None:
                self._module = self._module_loader()
            client_type, stream_type = self._module
            cabin_stream = stream_type.VISION_STREAM_CABIN
            if self._client is None:
                streams = client_type.available_streams("camerad", False)
                if cabin_stream not in streams:
                    raise OSError("camerad cabin VisionIPC stream is unavailable")
                self._client = client_type("camerad", cabin_stream, True)
            if not self._client.is_connected() and not self._client.connect(False):
                raise OSError("could not connect to camerad cabin VisionIPC stream")
            self._active = True

    def release(self) -> None:
        with self._lock:
            self._active = False

    def read_latest(self) -> OwnedCabinFrame | None:
        with self._lock:
            if not self._active or self._client is None:
                return None
            buf = self._client.recv(timeout_ms=0)
            if buf is None or not self._client.valid:
                return None
            # The binding returns unmirrored ring-buffer memory. Copy before
            # returning; CameraView applies its cabin mirror only at draw time.
            timestamp = int(self._client.timestamp_sof)
            return own_nv12_frame(
                frame_id=int(self._client.frame_id),
                captured_at_ns=timestamp,
                width=int(buf.width),
                height=int(buf.height),
                stride=int(buf.stride),
                uv_offset=int(buf.uv_offset),
                buffer=buf.data,
            )


class CerealDriverStateReader:
    """Lazy, conflated subscription to only the pinned `driverStateV2` event."""

    logical_only_stop = False
    process_restart_required_to_unsubscribe = False

    def __init__(self, *, module_loader=None) -> None:
        self._module_loader = module_loader or self._load_messaging
        self._messaging = None
        self._socket = None
        self._consent: DriverConsent | None = None
        self._active = False
        self._lock = threading.RLock()

    def grant_consent(self, consent: DriverConsent) -> None:
        if not consent.grant_id:
            raise ValueError("explicit driver consent grant is required")
        with self._lock:
            self._consent = consent

    def revoke_consent(self, consent: DriverConsent) -> None:
        with self._lock:
            if self._consent == consent:
                self._consent = None
                self._active = False
                # The pinned SubSocket destructor closes msgq resources; the
                # nanobind API exposes no explicit close()/unsubscribe method.
                self._socket = None

    @staticmethod
    def _load_messaging():
        from openpilot.cereal import messaging
        return messaging

    def acquire(self) -> None:
        with self._lock:
            if self._active:
                return
            if self._consent is None:
                raise PermissionError("driver model subscription requires explicit consent")
            if self._messaging is None:
                self._messaging = self._module_loader()
            if self._socket is None:
                self._socket = self._messaging.sub_sock("driverStateV2", conflate=True)
            self._active = True

    def release(self) -> None:
        with self._lock:
            self._active = False
            # Demand ended; dropping the last SubSocket reference invokes its
            # destructor and closes the msgq queue while consent remains valid.
            self._socket = None

    def read_latest(self) -> DriverModelObservation | None:
        with self._lock:
            if not self._active or self._socket is None:
                return None
            event = self._messaging.recv_one_or_none(self._socket)
            if event is None or event.which() != "driverStateV2":
                return None
            return DriverModelObservation.from_cereal(
                event,
                published_at_ns=int(event.logMonoTime),
                valid=bool(event.valid),
            )


@dataclass(frozen=True)
class DriverFeedSample:
    frame: OwnedCabinFrame
    model: DriverModelObservation | None
    model_alignment: str
    overlay_supported: bool = False


class DriverFeedSource:
    """Demand-driven, consent-gated source adapter; never renders or changes policy."""

    def __init__(self, cabin: CabinFrameReader, model: DriverModelReader, *,
                 max_frame_age_ns: int = DEFAULT_FRAME_MAX_AGE_NS,
                 frame_clock_ns=clock_boottime_ns,
                 model_clock_ns=time.monotonic_ns) -> None:
        if max_frame_age_ns <= 0:
            raise ValueError("frame age bound must be positive")
        self._cabin = cabin
        self._model = model
        self._max_frame_age_ns = max_frame_age_ns
        self._frame_clock_ns = frame_clock_ns
        self._model_clock_ns = model_clock_ns
        self._lock = threading.RLock()
        self._consent: DriverConsent | None = None
        self._active = False
        self._pending: DriverFeedSample | None = None
        self._fault: BaseException | None = None

    def grant_consent(self, consent: DriverConsent) -> None:
        if not consent.grant_id:
            raise ValueError("explicit driver consent grant is required")
        with self._lock:
            if self._consent is not None and self._consent != consent:
                self._consent = None
                self._pending = None
                if self._active:
                    self._active = False
                    self._release_inputs()
            for reader in (self._cabin, self._model):
                grant = getattr(reader, "grant_consent", None)
                if grant is not None:
                    grant(consent)
            self._consent = consent

    def revoke_consent(self, consent: DriverConsent) -> None:
        with self._lock:
            if self._consent != consent:
                return
            self._consent = None
            self._pending = None
            if self._active:
                self._active = False
                self._release_inputs()
            for reader in (self._cabin, self._model):
                revoke = getattr(reader, "revoke_consent", None)
                if revoke is not None:
                    revoke(consent)

    def acquire(self, feed_id: str) -> None:
        if feed_id != DRIVER_FEED_ID:
            raise ValueError("driver source only serves the canonical driver feed")
        with self._lock:
            if self._consent is None:
                raise PermissionError("driver camera requires explicit consent")
            if self._fault is not None:
                raise RuntimeError("driver source resource state is unresolved") from self._fault
            if self._active:
                return
            try:
                self._cabin.acquire()
                self._model.acquire()
            except BaseException as exc:
                rollback_errors = []
                for reader in (self._model, self._cabin):
                    try:
                        reader.release()
                    except Exception as rollback_exc:
                        rollback_errors.append(rollback_exc)
                if rollback_errors:
                    self._fault = rollback_errors[0]
                    raise RuntimeError("driver source acquisition rollback failed") from exc
                raise
            self._active = True
            self._pending = None

    def release(self, feed_id: str) -> None:
        if feed_id != DRIVER_FEED_ID:
            return
        with self._lock:
            self._pending = None
            if self._active:
                self._active = False
                self._release_inputs()

    def poll(self) -> bool:
        """Read one newest camera sample; return whether a fresh sample was staged."""
        with self._lock:
            if self._consent is None or not self._active:
                self._pending = None
                return False
            frame = self._cabin.read_latest()
            if frame is None:
                self._pending = None
                return False
            frame_now_ns = self._frame_clock_ns()
            frame_age_ns = frame_now_ns - frame.captured_at_ns
            if (frame.clock_domain != BOOTTIME_NS or frame_age_ns < 0
                    or frame_age_ns > self._max_frame_age_ns):
                self._pending = None
                return False
            model = self._model.read_latest()
            if model is None or not model.valid or model.frame_id != frame.frame_id:
                aligned_model = None
                alignment = "model_unavailable_or_frame_mismatch"
            elif model.clock_domain != MONOTONIC_NS:
                aligned_model = None
                alignment = "model_stale_or_clock_mismatch"
            else:
                model_age_ns = self._model_clock_ns() - model.published_at_ns
                if model_age_ns < 0 or model_age_ns > self._max_frame_age_ns:
                    aligned_model = None
                    alignment = "model_stale_or_clock_mismatch"
                else:
                    aligned_model = model
                    alignment = "frame_id_aligned_coordinates_unverified"
            self._pending = DriverFeedSample(frame, aligned_model, alignment)
            return True

    def get_latest(self) -> DriverFeedSample | None:
        with self._lock:
            if self._consent is None or not self._active:
                self._pending = None
                return None
            sample = self._pending
            if sample is None:
                return None
            age_ns = self._frame_clock_ns() - sample.frame.captured_at_ns
            if age_ns < 0 or age_ns > self._max_frame_age_ns:
                self._pending = None
                return None
            self._pending = None
            if sample.model is not None:
                model_age_ns = self._model_clock_ns() - sample.model.published_at_ns
                if (sample.model.clock_domain != MONOTONIC_NS
                        or model_age_ns < 0 or model_age_ns > self._max_frame_age_ns):
                    return DriverFeedSample(sample.frame, None, "model_stale_or_clock_mismatch")
            return sample

    def _release_inputs(self) -> None:
        errors = []
        try:
            self._model.release()
        except Exception as exc:
            errors.append(exc)
        try:
            self._cabin.release()
        except Exception as exc:
            errors.append(exc)
        if errors:
            self._fault = errors[0]
            raise RuntimeError("driver source teardown failed") from errors[0]
