"""Bounded Python adapter for the native Qualcomm V4L2 encoder helper.

The helper owns all V4L2 ioctls and its USERPTR/shared-memory buffers. This
module only frames owned capture samples, supervises one persistent helper per
feed/profile and translates validated Annex-B output to the dispatcher API.
It is deliberately unavailable off Linux/aarch64 and does not fall back to
FFmpeg, software encoding, or JPEG.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import os
from pathlib import Path
import platform
import queue
import signal
import stat
import struct
import subprocess
import threading
import time
import uuid

from comma.media_contract import MAX_IPC_PAYLOAD, PRIMARY, SECONDARY
from zoompilot.h264_access_unit import (
    MAX_AU_BYTES, MAX_CONFIG_BYTES, AnnexBError, H264StreamError, parse_annex_b_units,
)
from zoompilot.h264_profile import matches_profile_level, profile_level_for_output


PRODUCT_DEVICE = "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1"
HELPER_NAME = "msm-v4l2-encoder-helper"
MAX_EPOCH_BYTES = 128
MAX_FRAME_BYTES = MAX_IPC_PAYLOAD
MAX_RECORD_BYTES = MAX_FRAME_BYTES + MAX_EPOCH_BYTES + 64
MAX_OUTPUT_STALL_SECONDS = 2.0
MIN_BITRATE_BPS = 96_000
MAX_BITRATE_BPS = 20_000_000

# CMRI v1 input record: magic, version, format, profile, reserved,
# input dimensions, row stride, UV offset, source sequence/PTS, epoch/payload.
_INPUT_HEADER = struct.Struct("!4sBBBBIIIIQQHI")
# CMRO v1 output record: 32-bit big-endian record length followed by magic,
# version, kind, two reserved bytes, dimensions, source sequence/PTS and sizes.
_OUTPUT_HEADER = struct.Struct("!4sBBBBIIQQHII")
# CMRC v1 is a fixed-size runtime SET_BITRATE command written on the same
# stdin stream as CMRI. The single writer thread serializes complete records.
_CONTROL_REQUEST = struct.Struct("!4sBBHQI")
# CMRA v1 is length-prefixed like CMRO: status, request id, requested rate,
# and exact driver readback. A rejected update reports the verified old rate.
_CONTROL_ACK = struct.Struct("!4sBBHQII")
_FORMAT = {"rgba": 1, "nv12": 2}
# The CMRI v1 wire assigns primary=0 and secondary=1; this is independent of
# the 1-based feed format tag (RGBA=1 / NV12=2).
_PROFILE = {PRIMARY: 0, SECONDARY: 1}
_KIND = {0: "config", 1: "idr", 2: "p"}
_CONTROL_TIMEOUT_SECONDS = 3.75


def _annex_b_units(data: bytes) -> list[tuple[int, bytes]]:
    """Map shared parser failures to the native-helper error contract."""
    try:
        return parse_annex_b_units(data)
    except AnnexBError as exc:
        raise NativeV4L2Error(str(exc)) from exc


@dataclass(frozen=True)
class _BitrateAck:
    request_id: int
    accepted: bool
    requested_bps: int
    actual_bps: int


def _encode_bitrate_request(request_id: int, bitrate_bps: int) -> bytes:
    if not 1 <= request_id <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("native bitrate request id is invalid")
    if not isinstance(bitrate_bps, int) or not MIN_BITRATE_BPS <= bitrate_bps <= MAX_BITRATE_BPS:
        raise ValueError("native bitrate is outside 96 kbps..20 Mbps")
    return _CONTROL_REQUEST.pack(b"CMRC", 1, 1, 0, request_id, bitrate_bps)


def _sps_profile_level(config: bytes) -> tuple[int, int, int]:
    sps = next((nal for kind, nal in _annex_b_units(config) if kind == 7), None)
    if sps is None:
        raise NativeV4L2Error("native SPS profile/level is unavailable")
    prefix = 4 if sps.startswith(b"\x00\x00\x00\x01") else 3
    if len(sps) < prefix + 4:
        raise NativeV4L2Error("native SPS profile/level is unavailable")
    return sps[prefix + 1], sps[prefix + 2], sps[prefix + 3]


def target_bitrate_bps(width: int, height: int, fps: int) -> int:
    """Return a deterministic, bounded starting rate for a requested profile.

    The 0.1 bits/pixel/frame estimate is a conservative configuration input,
    not a measured quality or bandwidth result. Hardware acceptance must
    verify the actual negotiated rate and image quality on the target.
    """
    if (not isinstance(width, int) or not isinstance(height, int)
            or not isinstance(fps, int) or width < 2 or height < 2
            or width > 3840 or height > 2160 or width % 2 or height % 2
            or fps not in (5, 20)):
        raise ValueError("native bitrate profile dimensions or FPS are invalid")
    return min(MAX_BITRATE_BPS, max(MIN_BITRATE_BPS, width * height * fps // 10))


class NativeV4L2Error(H264StreamError):
    """Native helper framing, capability, output, or lifecycle error."""


@dataclass(frozen=True)
class NativeEncodedOutput:
    sequence: int
    captured_at_ns: int
    epoch: str
    kind: str
    config: bytes
    payload: bytes
    completed_at_ns: int | None = None


@dataclass(frozen=True)
class _InputFrame:
    payload: bytes
    pixel_format: str
    width: int
    height: int
    stride: int
    uv_offset: int
    sequence: int
    captured_at_ns: int
    epoch: str


def _read_exact(stream, size: int) -> bytes:
    if not 0 <= size <= MAX_RECORD_BYTES:
        raise NativeV4L2Error("native helper field exceeds the record bound")
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise EOFError("native helper output ended mid-record")
        data.extend(chunk)
    return bytes(data)


def _encode_input(frame: _InputFrame, profile) -> bytes:
    epoch = frame.epoch.encode("utf-8")
    if not 1 <= len(epoch) <= MAX_EPOCH_BYTES:
        raise ValueError("native source epoch is invalid")
    if frame.pixel_format not in _FORMAT:
        raise ValueError("native helper supports only RGBA and NV12")
    if profile not in _PROFILE:
        raise ValueError("native helper profile is unsupported")
    if not (2 <= frame.width <= 3840 and 2 <= frame.height <= 2160
            and frame.width % 2 == 0 and frame.height % 2 == 0):
        raise ValueError("native input dimensions are invalid")
    if not 1 <= frame.sequence <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("native input sequence is invalid")
    if not 1 <= frame.captured_at_ns <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("native capture timestamp is invalid")
    if not isinstance(frame.payload, bytes) or not 1 <= len(frame.payload) <= MAX_FRAME_BYTES:
        raise ValueError("native raw input is empty or exceeds the bound")
    if frame.pixel_format == "rgba":
        if frame.stride != frame.width * 4 or frame.uv_offset != 0:
            raise ValueError("RGBA input must be tightly packed with no UV plane")
        minimum = frame.stride * frame.height
    else:
        if (frame.stride < frame.width or frame.uv_offset < frame.stride * frame.height
                or frame.uv_offset + frame.stride * (frame.height // 2) > len(frame.payload)):
            raise ValueError("NV12 planes exceed the owned input payload")
        minimum = frame.uv_offset + frame.stride * (frame.height // 2)
    if len(frame.payload) < minimum:
        raise ValueError("raw input is shorter than its declared planes")
    # Only transfer bytes covered by the declared planes; VisionIPC allocations
    # may carry unused tail capacity after the visible image storage.
    payload = frame.payload[:minimum]
    header = _INPUT_HEADER.pack(
        b"CMRI", 1, _FORMAT[frame.pixel_format], _PROFILE[profile], 0,
        frame.width, frame.height, frame.stride, frame.uv_offset,
        frame.sequence, frame.captured_at_ns, len(epoch), len(payload),
    )
    return header + epoch + payload


def _decode_output(stream, expected_size: tuple[int, int], completion_clock=None,
                   expected_profile_level=bytes((0x42, 0xE0, 0x1F))):
    record_size = int.from_bytes(_read_exact(stream, 4), "big")
    if record_size == _CONTROL_ACK.size:
        record = _CONTROL_ACK.unpack(_read_exact(stream, record_size))
        magic, version, status, reserved, request_id, requested, actual = record
        if (magic != b"CMRA" or version != 1 or status not in (0, 1) or reserved
                or not request_id or not MIN_BITRATE_BPS <= requested <= MAX_BITRATE_BPS
                or not MIN_BITRATE_BPS <= actual <= MAX_BITRATE_BPS):
            raise NativeV4L2Error("native bitrate acknowledgement is malformed")
        return _BitrateAck(request_id, status == 1, requested, actual)
    if not _OUTPUT_HEADER.size <= record_size <= MAX_RECORD_BYTES:
        raise NativeV4L2Error("native helper output record size is invalid")
    record = _read_exact(stream, record_size)
    header, raw = record[:_OUTPUT_HEADER.size], record[_OUTPUT_HEADER.size:]
    (magic, version, kind_id, reserved0, reserved1, width, height, sequence, captured_at_ns,
     epoch_len, config_len, payload_len) = _OUTPUT_HEADER.unpack(header)
    if magic != b"CMRO" or version != 1 or reserved0 or reserved1 or kind_id not in _KIND:
        raise NativeV4L2Error("native helper output header is invalid")
    kind = _KIND[kind_id]
    if (width, height) != expected_size:
        raise NativeV4L2Error("native output dimensions differ from negotiated profile")
    if epoch_len > MAX_EPOCH_BYTES or config_len > MAX_CONFIG_BYTES or payload_len > MAX_AU_BYTES:
        raise NativeV4L2Error("native output record exceeds bounds")
    if kind == "config":
        if not config_len or payload_len or sequence <= 0 or captured_at_ns <= 0:
            raise NativeV4L2Error("native codec config event metadata is invalid")
    elif not (sequence > 0 and captured_at_ns > 0 and 1 <= epoch_len <= MAX_EPOCH_BYTES
              and payload_len > 0):
        raise NativeV4L2Error("native access unit metadata is invalid")
    if len(raw) != epoch_len + config_len + payload_len:
        raise NativeV4L2Error("native output record lengths do not match framing")
    try:
        epoch = raw[:epoch_len].decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise NativeV4L2Error("native output epoch is malformed") from exc
    offset = epoch_len
    config = raw[offset:offset + config_len]
    offset += config_len
    payload = raw[offset:]
    if kind == "config":
        if not epoch or not matches_profile_level(config, expected_profile_level):
            raise NativeV4L2Error("native H.264 codec config is invalid or incompatible")
        nals = _annex_b_units(config)
        if {nal_type for nal_type, _ in nals} != {7, 8}:
            raise NativeV4L2Error("native config must contain exactly SPS and PPS")
        return NativeEncodedOutput(sequence, captured_at_ns, epoch, kind, config, b"",
                                   completion_clock() if completion_clock is not None else None)
    if not epoch or config:
        raise NativeV4L2Error("native access unit epoch/config event is invalid")
    nals = _annex_b_units(payload)
    nal_types = {nal_type for nal_type, _ in nals}
    if kind == "idr" and 5 not in nal_types:
        raise NativeV4L2Error("native keyframe event does not contain an IDR NAL")
    if kind == "p" and (1 not in nal_types or 5 in nal_types):
        raise NativeV4L2Error("native interframe event contains invalid picture NALs")
    completed = completion_clock() if completion_clock is not None else None
    return NativeEncodedOutput(sequence, captured_at_ns, epoch, kind, b"", payload, completed)


def validate_helper_runtime(binary: str | Path) -> Path:
    """Verify staged helper identity without opening the V4L2 device."""
    if platform.system() != "Linux" or platform.machine().lower() not in ("aarch64", "arm64"):
        raise NativeV4L2Error("native Qualcomm backend requires Linux/aarch64")
    path = Path(binary)
    if not path.is_absolute() or path.is_symlink():
        raise NativeV4L2Error("native helper must be an absolute non-symlink path")
    try:
        st = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise NativeV4L2Error("native helper is unavailable") from exc
    if (not stat.S_ISREG(st.st_mode) or not st.st_mode & 0o111
            or st.st_mode & 0o022 or st.st_uid != 0):
        raise NativeV4L2Error("native helper ownership or permissions are unsafe")
    # Refuse paths outside the package-owned, root-owned executable directory.
    if path.name != HELPER_NAME or path.parent.name != "bin" or path.parent.parent != Path("/data/5w-comma-mirror-webrtc"):
        raise NativeV4L2Error("native helper is outside the installed sender payload")
    return path


class NativeV4L2Session:
    """One demand-owned helper, with one-slot raw/output mailboxes.

    The native process serializes one input through Qualcomm V4L2 at a time.
    A dropped encoded access unit invalidates this process and its decoder
    chain; the caller must retire the session and wait for a new IDR/epoch.
    """

    MAX_IN_FLIGHT = 1

    def __init__(self, *, helper: str | Path, device: str = PRODUCT_DEVICE,
                 feed_id: str, profile, input_format: str, width: int, height: int,
                 stride: int, uv_offset: int, output_size: tuple[int, int] | None = None,
                 bitrate_bps: int | None = None,
                 completion_clock=None, popen_factory=subprocess.Popen):
        if feed_id not in ("ui", "wide", "narrow"):
            raise ValueError("native encoder feed is not public")
        if profile not in _PROFILE:
            raise ValueError("native encoder profile is unsupported")
        if input_format not in _FORMAT:
            raise ValueError("native encoder input format is unsupported")
        if not os.path.isabs(device) or device != PRODUCT_DEVICE:
            raise ValueError("native encoder device must be the verified Qualcomm by-path")
        if not (2 <= width <= 3840 and 2 <= height <= 2160 and width % 2 == height % 2 == 0):
            raise ValueError("native encoder input dimensions are invalid")
        target = output_size or (width, height)
        if (len(target) != 2 or not 2 <= target[0] <= width or not 2 <= target[1] <= height
                or target[0] % 2 or target[1] % 2):
            raise ValueError("native encoder output profile is invalid")
        if (not isinstance(bitrate_bps, int)
                or not MIN_BITRATE_BPS <= bitrate_bps <= MAX_BITRATE_BPS):
            raise ValueError("native encoder bitrate must be explicit and within 96 kbps..20 Mbps")
        self.helper = str(helper)
        self.device = device
        self.feed_id = feed_id
        self.profile = profile
        self.input_format = input_format
        self.width, self.height, self.stride, self.uv_offset = width, height, stride, uv_offset
        self.output_size = target
        self.expected_profile_level = profile_level_for_output(*target, profile.fps)
        self.bitrate_bps = bitrate_bps
        self._completion_clock = completion_clock
        self._popen = popen_factory
        self._process = None
        self._input: queue.Queue[_InputFrame] = queue.Queue(maxsize=1)
        self._input_lock = threading.Lock()
        self._control: queue.Queue[bytes] = queue.Queue(maxsize=1)
        self._control_lock = threading.Lock()
        self._pending_bitrate: tuple[int, int, queue.Queue[_BitrateAck]] | None = None
        self._next_control_id = 1
        self.output_profile_level: tuple[int, int, int] | None = None
        self._output: queue.Queue[NativeEncodedOutput] = queue.Queue(maxsize=1)
        self._output_lock = threading.Lock()
        self._expected: dict[int, tuple[int, str]] = {}
        self._expected_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._config = b""
        self._decoder_ready = False
        self._failure: str | None = None
        self._started = False
        self._closed = False
        self._stop = threading.Event()
        self._last_input_at: float | None = None
        self._last_output_at: float | None = None
        self._reaped = threading.Event()
        self._threads: list[threading.Thread] = []
        self.output_overflows = 0
        self._last_submitted_sequence = 0

    @property
    def pid(self):
        return self._process.pid if self._process is not None else None

    @property
    def reaped(self):
        return self._reaped.is_set() and (self._process is None or self._process.poll() is not None) \
            and not any(worker.is_alive() for worker in self._threads)

    def start(self):
        if self._started:
            return
        if self._closed:
            raise NativeV4L2Error("native encoder session is closed")
        helper = validate_helper_runtime(self.helper)
        command = [str(helper), "--device", self.device, "--feed", self.feed_id,
                   "--profile", self.profile.name, "--fps", str(self.profile.fps),
                   "--format", self.input_format, "--width", str(self.width),
                   "--height", str(self.height), "--stride", str(self.stride),
                   "--uv-offset", str(self.uv_offset), "--output-width", str(self.output_size[0]),
                   "--output-height", str(self.output_size[1]), "--bitrate", str(self.bitrate_bps)]
        try:
            self._process = self._popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, bufsize=0, close_fds=True)
        except OSError as exc:
            raise NativeV4L2Error("native Qualcomm encoder helper could not start") from exc
        self._started = True
        self._threads = [
            threading.Thread(target=self._write_loop, name=f"cm-{self.feed_id}-native-input", daemon=True),
            threading.Thread(target=self._read_loop, name=f"cm-{self.feed_id}-native-output", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def submit_frame(self, sample, *, epoch: str) -> bool:
        if not self._started or self._closed:
            raise NativeV4L2Error("native encoder session is not active")
        if self._failure:
            raise NativeV4L2Error(self._failure)
        layout = sample.layout
        if layout.pixel_format.value != self.input_format:
            raise NativeV4L2Error("native source pixel format changed")
        if layout.visible_crop not in (None, (0, 0, sample.width, sample.height)):
            raise NativeV4L2Error("native encoder does not support an unverified visible crop")
        stride = layout.stride if self.input_format == "nv12" else sample.width * 4
        uv = layout.uv_offset if self.input_format == "nv12" else 0
        if sample.sequence <= self._last_submitted_sequence:
            raise NativeV4L2Error("native source sequence did not increase")
        frame = _InputFrame(sample.payload, self.input_format, sample.width, sample.height,
                            stride, uv, sample.sequence, sample.captured_at_ns, epoch)
        with self._expected_lock:
            if len(self._expected) >= 2:
                raise NativeV4L2Error("native encoder in-flight metadata exceeded its bound")
            if sample.sequence in self._expected:
                raise NativeV4L2Error("duplicate source sequence submitted to native encoder")
            self._expected[sample.sequence] = (sample.captured_at_ns, epoch)
        with self._input_lock:
            try:
                self._input.put_nowait(frame)
            except queue.Full:
                # A raw latest-frame overwrite is safe only before the helper
                # has accepted the record. The same lock serializes the writer
                # dequeue, so stale expected metadata can be removed exactly.
                try:
                    replaced = self._input.get_nowait()
                except queue.Empty:
                    self._fail("native input mailbox state is inconsistent")
                    raise NativeV4L2Error(self._failure)
                with self._expected_lock:
                    self._expected.pop(replaced.sequence, None)
                self._input.put_nowait(frame)
        self._last_input_at = time.monotonic()
        self._last_submitted_sequence = sample.sequence
        return True

    def read_latest(self):
        self._check_progress()
        if self._failure:
            raise NativeV4L2Error(self._failure)
        if self._closed:
            return None
        with self._output_lock:
            if self._closed or self._stop.is_set():
                return None
            try:
                output = self._output.get_nowait()
            except queue.Empty:
                return None
        if not self._config:
            self._fail("native encoder emitted AU without SPS/PPS")
            raise NativeV4L2Error(self._failure)
        if not matches_profile_level(self._config, self.expected_profile_level):
            self._fail("native encoder SPS does not match this output mode's constrained-baseline level")
            raise NativeV4L2Error(self._failure)
        nals = _annex_b_units(output.payload)
        kinds = {kind for kind, _ in nals}
        if output.kind == "idr" and 5 not in kinds:
            self._fail("native encoder IDR event did not contain an IDR NAL")
            raise NativeV4L2Error(self._failure)
        if output.kind == "p" and (1 not in kinds or 5 in kinds):
            self._fail("native encoder P event has invalid NAL content")
            raise NativeV4L2Error(self._failure)
        return NativeEncodedOutput(output.sequence, output.captured_at_ns, output.epoch,
                                   output.kind, self._config, output.payload, output.completed_at_ns)

    def request_keyframe(self):
        # A downstream PLI means its reference chain may be invalid. Drop any
        # not-yet-delivered P frame and gate concurrent reader completions until
        # a new IDR arrives. Use the same output lock as the reader and dequeue
        # path so an in-flight P cannot cross the recovery boundary.
        signal_error = None
        with self._state_lock:
            if self._closed:
                raise NativeV4L2Error("native encoder is unavailable for a keyframe request")
            process = self._process
            if process is None or process.poll() is not None:
                raise NativeV4L2Error("native encoder is unavailable for a keyframe request")
            with self._output_lock:
                while True:
                    try:
                        self._output.get_nowait()
                    except queue.Empty:
                        break
                self._decoder_ready = False
            # Serialize the local signal syscall with close() so teardown
            # cannot mark the session closed and terminate the child between
            # the availability check and SIGUSR1 delivery.
            try:
                process.send_signal(signal.SIGUSR1)
            except (OSError, AttributeError) as exc:
                signal_error = exc
        if signal_error is not None:
            self._fail("native encoder keyframe request failed")
            raise NativeV4L2Error("native encoder keyframe request failed") from signal_error

    def set_bitrate(self, bitrate_bps: int, *, timeout: float = _CONTROL_TIMEOUT_SECONDS) -> int:
        """Change only this helper's hardware rate, requiring exact readback.

        Exactly one bounded control may be pending. It shares the existing
        writer with CMRI, so no control bytes can splice into a frame record.
        A timeout or malformed/mismatched acknowledgement retires this feed.
        """
        if (not isinstance(bitrate_bps, int)
                or not MIN_BITRATE_BPS <= bitrate_bps <= MAX_BITRATE_BPS):
            raise ValueError("native bitrate is outside 96 kbps..20 Mbps")
        if not isinstance(timeout, (int, float)) or not 0.05 <= timeout <= 5.0:
            raise ValueError("native bitrate control timeout is outside its bound")
        process = self._process
        if (not self._started or self._closed or self._failure or process is None
                or process.poll() is not None):
            raise NativeV4L2Error("native encoder is not active for bitrate control")
        with self._control_lock:
            if self._pending_bitrate is not None:
                raise NativeV4L2Error("a native bitrate control is already pending")
            request_id = self._next_control_id
            self._next_control_id += 1
            response: queue.Queue[_BitrateAck] = queue.Queue(maxsize=1)
            request = _encode_bitrate_request(request_id, bitrate_bps)
            self._pending_bitrate = (request_id, bitrate_bps, response)
            try:
                self._control.put_nowait(request)
            except queue.Full:
                self._pending_bitrate = None
                raise NativeV4L2Error("native bitrate control queue is full")
        deadline = time.monotonic() + float(timeout)
        while True:
            try:
                ack = response.get(timeout=min(0.05, max(0.0, deadline - time.monotonic())))
                break
            except queue.Empty as exc:
                if self._failure:
                    raise NativeV4L2Error(self._failure) from exc
                if time.monotonic() >= deadline:
                    with self._control_lock:
                        if self._pending_bitrate is not None and self._pending_bitrate[0] == request_id:
                            self._pending_bitrate = None
                    self._fail("native bitrate acknowledgement timed out")
                    raise NativeV4L2Error("native bitrate acknowledgement timed out") from exc
        with self._control_lock:
            pending = self._pending_bitrate
            pending_mismatch = pending is None or pending[0] != request_id
            if not pending_mismatch:
                self._pending_bitrate = None
        if pending_mismatch:
            self._fail("native bitrate acknowledgement did not match request")
            raise NativeV4L2Error("native bitrate acknowledgement did not match request")
        old_rate = self.bitrate_bps
        if ack.request_id != request_id or ack.requested_bps != bitrate_bps:
            self._fail("native bitrate acknowledgement did not match request")
            raise NativeV4L2Error("native bitrate acknowledgement did not match request")
        if ack.accepted:
            if ack.actual_bps != bitrate_bps:
                self._fail("native bitrate readback differs from requested rate")
                raise NativeV4L2Error("native bitrate readback differs from requested rate")
            self.bitrate_bps = bitrate_bps
            return self.bitrate_bps
        if ack.actual_bps != old_rate:
            self._fail("native bitrate rejection did not restore prior rate")
            raise NativeV4L2Error("native bitrate rejection did not restore prior rate")
        raise NativeV4L2Error("native bitrate update rejected; prior rate restored")

    def _queue_video_event(self, event: NativeEncodedOutput) -> bool:
        """Queue one AU under the same recovery gate used by downstream PLI."""
        with self._output_lock:
            if self._closed or self._stop.is_set():
                return False
            if event.kind == "p" and not self._decoder_ready:
                return False
            if self._output.full():
                self.output_overflows += 1
                raise NativeV4L2Error("native encoded queue overflow; decoder chain retired")
            if event.kind == "idr":
                self._decoder_ready = True
            self._output.put_nowait(event)
            return True

    def _read_loop(self):
        process = self._process
        try:
            while not self._stop.is_set():
                event = _decode_output(process.stdout, self.output_size, self._completion_clock,
                                       self.expected_profile_level)
                if isinstance(event, _BitrateAck):
                    with self._control_lock:
                        pending = self._pending_bitrate
                        if (pending is None or pending[0] != event.request_id
                                or pending[1] != event.requested_bps):
                            raise NativeV4L2Error("unsolicited native bitrate acknowledgement")
                        pending[2].put_nowait(event)
                    continue
                if event.kind == "config":
                    profile_level = _sps_profile_level(event.config)
                    with self._expected_lock:
                        expected = self._expected.get(event.sequence)
                        if expected != (event.captured_at_ns, event.epoch):
                            raise NativeV4L2Error("native codec config did not match a submitted frame")
                        self._config = event.config
                        self.output_profile_level = profile_level
                    with self._output_lock:
                        while True:
                            try:
                                self._output.get_nowait()
                            except queue.Empty:
                                break
                        self._decoder_ready = False
                    continue
                with self._expected_lock:
                    expected = self._expected.pop(event.sequence, None)
                if expected is None or expected != (event.captured_at_ns, event.epoch):
                    raise NativeV4L2Error("native output did not match a submitted source frame")
                if not self._config:
                    raise NativeV4L2Error("native access unit arrived before codec config")
                if not self._queue_video_event(event):
                    # A P frame after a lost decoder chain is never delivered.
                    continue
                self._last_output_at = time.monotonic()
        except (EOFError, OSError, H264StreamError, ValueError) as exc:
            if not self._stop.is_set():
                self._fail(str(exc)[:120] or "native encoder output failed")

    def _write_loop(self):
        stream = self._process.stdin
        try:
            while not self._stop.is_set():
                try:
                    control = self._control.get_nowait()
                except queue.Empty:
                    control = None
                if control is not None:
                    record = control
                else:
                    try:
                        with self._input_lock:
                            frame = self._input.get_nowait()
                    except queue.Empty:
                        self._stop.wait(0.02)
                        continue
                    record = _encode_input(frame, self.profile)
                if len(record) > MAX_RECORD_BYTES:
                    raise NativeV4L2Error("native helper input record exceeds bound")
                view = memoryview(record)
                while view and not self._stop.is_set():
                    written = stream.write(view)
                    if not written:
                        raise BrokenPipeError("native helper stdin made no progress")
                    view = view[written:]
        except (OSError, ValueError) as exc:
            if not self._stop.is_set():
                self._fail("native helper input pipe failed")

    def _check_progress(self):
        if self._closed or self._failure:
            return
        last = self._last_output_at if self._last_output_at is not None else self._last_input_at
        if last is not None and time.monotonic() - last > MAX_OUTPUT_STALL_SECONDS:
            self._fail("native V4L2 encoder output stalled")

    def _fail(self, message):
        with self._state_lock:
            if self._failure is not None or self._closed:
                return
            self._failure = message[:160]
        with self._control_lock:
            self._pending_bitrate = None
        with self._output_lock:
            self._decoder_ready = False
            while True:
                try:
                    self._output.get_nowait()
                except queue.Empty:
                    break
        process = self._process
        if process is not None and process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        self._stop.set()

    def close(self):
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            with self._control_lock:
                if self._pending_bitrate is not None:
                    self._pending_bitrate = None
                    self._failure = self._failure or "native encoder closed during bitrate update"
        self._stop.set()
        with self._input_lock:
            while True:
                try:
                    frame = self._input.get_nowait()
                except queue.Empty:
                    break
                with self._expected_lock:
                    self._expected.pop(frame.sequence, None)
        with self._output_lock:
            while True:
                try:
                    self._output.get_nowait()
                except queue.Empty:
                    break
            self._decoder_ready = False
        process = self._process
        if process is None:
            self._reaped.set()
            return
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
        threading.Thread(target=self._reap, name=f"cm-{self.feed_id}-native-reaper", daemon=True).start()

    def _reap(self):
        process = self._process
        try:
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=0.5)
            for worker in self._threads:
                worker.join(timeout=0.5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            self._reaped.set()
