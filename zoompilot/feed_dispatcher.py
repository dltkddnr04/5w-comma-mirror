"""Supervise the local WebRTC bridge and dispatch demanded ZoomPilot feeds.

The normal path reads owned raw UI IPC and read-only VisionIPC road frames.
Explicit passive mode uses already-published Cereal H.264 instead.
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import dataclass, replace
import http.client
import json
import math
import os
from pathlib import Path
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

from comma.media_contract import ClockDomain, PRIMARY, SECONDARY, CapturedFrame
from comma.media_ipc_v3 import EncodedEnvelope
from zoompilot.h264_access_unit import H264StreamError, MAX_HEIGHT, MAX_RAW_BYTES, MAX_WIDTH
from zoompilot.feed_coordinator import BackendUnavailable, FeedCoordinator, MediaInput, SourceFormat
from zoompilot.h264_profile import matches_negotiated_profile, matches_profile_level, profile_level_for_output
from zoompilot.native_v4l2_backend import (
    NativeV4L2Error,
    NativeV4L2Session,
    MIN_BITRATE_BPS,
    PRODUCT_DEVICE,
    target_bitrate_bps,
    validate_helper_runtime,
)
from zoompilot.lan_supervisor import (
    ADDRESS_POLL_SECONDS, APPROVAL_MARKER_PATH, LANAddressLost, LANConfigurationError, LANEnrollment,
    owns_lan_listener, supervise_lan, validate_approval_marker,
)
from zoompilot.road_source import DEFAULT_MAX_FRAME_AGE_NS, H264CerealSource, VisionIpcRoadSource
from zoompilot.ui_source import UnixFrameReceiver


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_UI_SOCKET = "/data/5w-comma-mirror/ui.sock"
MAX_ENCODER_PROCESSES = 3
MAX_NATIVE_ENCODER_PROCESSES = 1
RECEIVER_FEEDBACK_SOURCE = "dtls-srtp-rtcp-rr"
MAX_RECEIVER_FEEDBACK_AGE_MS = 3000
HIGH_RECEIVER_LOSS_PPM = 50_000
SEVERE_RECEIVER_LOSS_PPM = 200_000
LOW_RECEIVER_LOSS_PPM = 10_000
BITRATE_MIN_CADENCE_SECONDS = 5.0
BITRATE_RECOVERY_HOLD_SECONDS = 15.0
BITRATE_DECREASE_NUMERATOR = 3
BITRATE_DECREASE_DENOMINATOR = 4
BITRATE_RECOVERY_NUMERATOR = 11
BITRATE_RECOVERY_DENOMINATOR = 10
BITRATE_MIN_BASE_FRACTION = 4
MAX_CMIP_RECORD_BYTES = 8 * 1024 * 1024
POLL_INTERVAL_SECONDS = 0.01
DEMAND_POLL_SECONDS = 0.20
DEFAULT_HTTP_LISTEN = "127.0.0.1:8767"
DEFAULT_PUBLISHER_LISTEN = "127.0.0.1:8768"
PUBLIC_FEEDS = ("ui", "wide", "narrow")
PROFILE_PRIORITY = (PRIMARY, SECONDARY)


def _synthetic_ffmpeg_backend():
    """Load the host fixture backend only for an explicit synthetic run."""
    try:
        from zoompilot import ffmpeg_backend
    except ImportError as exc:
        raise H264StreamError("synthetic FFmpeg backend is not included in this sender bundle") from exc
    return ffmpeg_backend


class DispatchError(RuntimeError):
    """Local supervisor or CMIP dispatch failed."""


class SyntheticUiReader:
    """Explicit deterministic UI fixture; it never reads a device or socket."""

    def __init__(self, width: int = 320, height: int = 240, fps: int = 5) -> None:
        if width < 2 or height < 2 or width % 2 or height % 2 or not 1 <= fps <= 20:
            raise ValueError("synthetic frame size must be even and FPS must be 1..20")
        self.width = width
        self.height = height
        self.period = 1.0 / fps
        self.sequence = 0
        self._active = False
        self._next_at = 0.0

    def start(self) -> None:
        self._active = True
        self._next_at = 0.0

    def close(self) -> None:
        self._active = False

    def get_latest(self) -> CapturedFrame | None:
        now = time.monotonic()
        if not self._active or now < self._next_at:
            return None
        self._next_at = now + self.period
        self.sequence += 1
        color = 180 + (self.sequence * 29) % 60
        rgba = bytes((color, 24, 32, 255)) * (self.width * self.height)
        return CapturedFrame(
            feed_id="ui",
            sequence=self.sequence,
            captured_at_ns=time.monotonic_ns(),
            clock_domain=ClockDomain.MONOTONIC_NS,
            width=self.width,
            height=self.height,
            payload=rgba,
        )


class SyntheticRoadClient:
    """VisionIPC-shaped input with padded rows and a genuine gap before UV."""

    @staticmethod
    def available_streams(name, block=False):
        return {"wide", "narrow"}

    def __init__(self, name, stream, conflate):
        from types import SimpleNamespace
        width, height, stride = 320, 240, 336
        y, u, v = (145, 54, 34) if stream == "wide" else (41, 240, 110)
        luma = (bytes([y]) * width + bytes(stride - width)) * height
        uv_offset = len(luma) + 32
        chroma = (bytes([u, v]) * (width // 2) + bytes(stride - width)) * (height // 2)
        self.buffer = SimpleNamespace(width=width, height=height, stride=stride,
                                      uv_offset=uv_offset, data=luma + bytes(32) + chroma)
        self.frame_id = 0
        self.valid = True
        self.next_ns = 0

    def connect(self, blocking=False):
        return True

    def recv(self, timeout_ms=0):
        now = time.monotonic_ns()
        if now < self.next_ns:
            return None
        self.next_ns = now + 50_000_000
        self.frame_id += 1
        self.timestamp_eof = now
        self.timestamp_sof = now - 1
        return self.buffer


def pack_nv12(sample: MediaInput) -> tuple[bytes, int, int]:
    """Copy only the visible luma and interleaved chroma rows."""
    width, height = sample.width, sample.height
    stride, uv = sample.layout.stride, sample.layout.uv_offset
    if (not 2 <= width <= MAX_WIDTH or not 2 <= height <= MAX_HEIGHT
            or width % 2 or height % 2 or stride is None or uv is None
            or not width <= stride or not stride * height <= uv
            or not uv + stride * (height // 2) <= len(sample.payload) <= MAX_RAW_BYTES
            or sample.layout.orientation != "upstream_native"):
        raise ValueError("invalid raw NV12 plane layout")
    x, y, w, h = sample.layout.visible_crop or (0, 0, width, height)
    if (any(type(n) is not int or n % 2 for n in (x, y, w, h))
            or min(x, y) < 0 or min(w, h) < 2 or x + w > width or y + h > height):
        raise ValueError("invalid NV12 visible crop")
    if (x, y, w, h) == (0, 0, width, height) and stride == width and uv == width * height:
        return sample.payload[:width * height * 3 // 2], w, h
    source = memoryview(sample.payload)
    return b"".join(
        source[base + row * stride + x:base + row * stride + x + w]
        for base, start, count in ((0, y, h), (uv, y // 2, h // 2))
        for row in range(start, start + count)
    ), w, h


def secondary_size(width: int, height: int) -> tuple[int, int]:
    """Return an even, approximately one-third linear-resolution profile."""
    if width < 2 or height < 2 or width % 2 or height % 2:
        raise ValueError("secondary source dimensions must be even")
    if width < 64 or height < 64:
        # Tiny synthetic/diagnostic frames cannot represent a useful 1/3
        # profile while preserving an even 4:2:0 coded size and aspect ratio.
        return width, height
    out_width = max(2, 2 * round(width / 6))
    out_height = max(2, 2 * round(out_width * height / width / 2))
    return out_width, out_height


class CMIPPublisher:
    """Bounded per-feed/profile socket writers with one pending AU per stream.

    Dispatch never performs socket I/O. A stalled socket can only stall its
    own lane. A replaced/dropped P frame invalidates that stream's pending
    reference chain until a fresh IDR arrives.
    """

    MAX_STREAMS = len(PUBLIC_FEEDS) * len(PROFILE_PRIORITY)

    @dataclass
    class _Stream:
        epoch: str | None = None
        pending: tuple[int, bytes, str, str, str, int] | None = None
        # order, record, kind, epoch, source clock, capture time
        awaiting_idr: bool = True
        decoder_ready: bool = False
        request_pending: bool = False
        active: bool = True
        connection: socket.socket | None = None
        writer: threading.Thread | None = None
        failure: str | None = None

    def __init__(self, address: tuple[str, int], timeout_seconds: float = 0.5,
                 *, synthetic_test: bool = False) -> None:
        host, port = address
        if not _loopback_ipv4(host) or not 1 <= port <= 65535:
            raise ValueError("CMIP publisher must be a numeric loopback IPv4 endpoint")
        self.address = address
        if not math.isfinite(timeout_seconds) or not 0.05 <= timeout_seconds <= 5.0:
            raise ValueError("CMIP socket timeout must be between 0.05 and 5 seconds")
        self.timeout_seconds = timeout_seconds
        self.synthetic_test = synthetic_test
        self._condition = threading.Condition()
        self._streams: dict[tuple[str, object], CMIPPublisher._Stream] = {}
        self._connected = False
        self._order = 0
        self._closing = False
        self._failure: str | None = None
        self._keyframe_requests: set[tuple[str, object]] = set()

    @property
    def connected(self) -> bool:
        with self._condition:
            return self._connected and self._failure is None and not self._closing

    @property
    def failure(self) -> str | None:
        with self._condition:
            return self._failure

    def connect(self) -> bool:
        with self._condition:
            if self._connected:
                return True
            if self._closing or self._failure is not None:
                return False
        try:
            # Probe that the supervised loopback listener is accepting. Actual
            # streams open their own socket in their own bounded writer thread.
            probe = socket.create_connection(self.address, timeout=self.timeout_seconds)
            probe.close()
        except OSError as exc:
            with self._condition:
                self._failure = type(exc).__name__
            return False
        with self._condition:
            if self._closing:
                return False
            self._connected = True
        return True

    def publish(self, record: bytes) -> bool:
        if not isinstance(record, bytes) or not 1 <= len(record) <= MAX_CMIP_RECORD_BYTES:
            raise ValueError("CMIP record is empty or exceeds the byte limit")
        envelope = EncodedEnvelope.decode(record)
        if envelope.feed_id == "driver":
            raise ValueError("Driver feed dispatch is disabled")
        key = (envelope.feed_id, envelope.profile)
        with self._condition:
            if not self._connected or self._failure is not None or self._closing:
                return False
            stream = self._streams.get(key)
            if stream is None:
                if len(self._streams) >= self.MAX_STREAMS:
                    raise ValueError("CMIP stream limit exceeded")
                stream = self._Stream()
                self._streams[key] = stream
            elif not stream.active:
                stream.active = True
                stream.epoch = None
                stream.pending = None
                stream.awaiting_idr = True
                stream.decoder_ready = False
                stream.request_pending = False
                stream.failure = None
            if stream.epoch != envelope.epoch:
                stream.epoch = envelope.epoch
                stream.pending = None
                stream.awaiting_idr = True
                stream.decoder_ready = False
                stream.request_pending = False
            if envelope.kind == "idr":
                stream.pending = None
                self._order += 1
                stream.pending = (self._order, record, "idr", envelope.epoch,
                                  envelope.clock_domain, envelope.captured_at_ns)
                stream.awaiting_idr = False
                stream.decoder_ready = False
                stream.request_pending = False
                self._keyframe_requests.discard(key)
                if stream.writer is None:
                    stream.writer = threading.Thread(
                        target=self._write_loop, args=(key, stream),
                        name="cmip-{}-{}".format(key[0], key[1].name), daemon=True)
                    stream.writer.start()
            elif envelope.kind == "p":
                if stream.awaiting_idr:
                    self._request_keyframe_locked(key, stream)
                    return True
                if stream.pending is not None:
                    pending_kind = stream.pending[2]
                    if pending_kind == "idr":
                        # Preserve the random access point. Since this P was
                        # omitted, do not accept later P frames after it.
                        stream.awaiting_idr = True
                        stream.decoder_ready = False
                        self._request_keyframe_locked(key, stream)
                        return True
                    # Replacing a P AU can invalidate every later reference.
                    stream.pending = None
                    stream.awaiting_idr = True
                    stream.decoder_ready = False
                    self._request_keyframe_locked(key, stream)
                    return True
                if not stream.decoder_ready and stream.awaiting_idr:
                    self._request_keyframe_locked(key, stream)
                    return True
                self._order += 1
                stream.pending = (self._order, record, "p", envelope.epoch,
                                  envelope.clock_domain, envelope.captured_at_ns)
            else:
                raise ValueError("unknown CMIP access unit kind")
            # Every stream has its own worker, but they share this Condition.
            # A single notify may wake an unrelated idle lane and leave the
            # lane whose record was queued asleep indefinitely.
            self._condition.notify_all()
            return True

    def _request_keyframe_locked(self, key, stream) -> None:
        if not stream.request_pending:
            stream.request_pending = True
            self._keyframe_requests.add(key)

    def take_keyframe_requests(self) -> set[tuple[str, object]]:
        with self._condition:
            requests, self._keyframe_requests = self._keyframe_requests, set()
            return requests

    def sync_streams(self, active: set[tuple[str, object]]) -> None:
        """Close idle lane sockets and purge data while retaining bounded workers."""
        closing = []
        with self._condition:
            for key, stream in self._streams.items():
                if key in active:
                    continue
                stream.active = False
                stream.pending = None
                stream.epoch = None
                stream.awaiting_idr = True
                stream.decoder_ready = False
                stream.request_pending = False
                stream.failure = None
                if stream.connection is not None:
                    closing.append(stream.connection)
                    stream.connection = None
                self._keyframe_requests.discard(key)
            self._condition.notify_all()
        for connection in closing:
            self._close_socket(connection)

    def reset_stream(self, feed_id: str, profile) -> None:
        connection = None
        with self._condition:
            stream = self._streams.get((feed_id, profile))
            if stream is not None:
                stream.pending = None
                stream.epoch = None
                stream.awaiting_idr = True
                stream.decoder_ready = False
                stream.request_pending = False
                if stream.connection is not None:
                    connection = stream.connection
                    stream.connection = None
            self._keyframe_requests.discard((feed_id, profile))
            self._condition.notify_all()
        if connection is not None:
            self._close_socket(connection)

    @staticmethod
    def _close_socket(connection) -> None:
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except (OSError, AttributeError):
            pass
        try:
            connection.close()
        except OSError:
            pass

    def _fail_stream(self, key, stream, epoch, connection, exc) -> None:
        close_connection = connection
        with self._condition:
            if stream.connection is connection and connection is not None:
                stream.connection = None
            if stream.active and stream.epoch == epoch and not self._closing:
                stream.pending = None
                stream.awaiting_idr = True
                stream.decoder_ready = False
                stream.failure = type(exc).__name__
                self._request_keyframe_locked(key, stream)
            self._condition.notify_all()
        if close_connection is not None:
            self._close_socket(close_connection)

    def _write_loop(self, key, stream) -> None:
        while True:
            with self._condition:
                while not self._closing and (not stream.active or stream.pending is None):
                    self._condition.wait()
                if self._closing:
                    return
                _order, record, kind, epoch, clock, captured_at_ns = stream.pending
                stream.pending = None
            if not self._is_fresh(captured_at_ns, clock):
                with self._condition:
                    if self._streams.get(key) is stream and stream.active and stream.epoch == epoch:
                        # A stale AU cannot be sent as fresh by the bridge.
                        # Since it may reference omitted frames, wait for a new
                        # IDR and request one only for this stream.
                        stream.awaiting_idr = True
                        stream.decoder_ready = False
                        if stream.pending is None or stream.pending[2] != "idr":
                            stream.pending = None
                            self._request_keyframe_locked(key, stream)
                continue
            with self._condition:
                if (self._streams.get(key) is not stream or not stream.active
                        or stream.epoch != epoch or self._closing):
                    continue
                connection = stream.connection
            try:
                if connection is None:
                    connection = socket.create_connection(self.address, timeout=self.timeout_seconds)
                    connection.settimeout(self.timeout_seconds)
                    with self._condition:
                        if (self._closing or not stream.active or stream.epoch != epoch
                                or self._streams.get(key) is not stream or stream.connection is not None):
                            reject = True
                        else:
                            stream.connection = connection
                            stream.failure = None
                            reject = False
                    if reject:
                        self._close_socket(connection)
                        continue
                connection.sendall(record)
            except OSError as exc:
                self._fail_stream(key, stream, epoch, connection, exc)
                continue
            with self._condition:
                if (self._streams.get(key) is stream and stream.active and stream.epoch == epoch
                        and stream.connection is connection):
                    if kind == "idr":
                        stream.decoder_ready = not stream.awaiting_idr
                    elif kind == "p":
                        stream.decoder_ready = True

    def _is_fresh(self, captured_at_ns: int, clock_domain: str) -> bool:
        if clock_domain == ClockDomain.MONOTONIC_NS.value:
            now = time.monotonic_ns()
        elif (clock_domain == ClockDomain.BOOTTIME_NS.value
              and getattr(time, "CLOCK_BOOTTIME", None) is not None):
            now = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        elif clock_domain == ClockDomain.BOOTTIME_NS.value and self.synthetic_test:
            # The synthetic VisionIPC fixture uses monotonic_ns on hosts that
            # lack CLOCK_BOOTTIME, while retaining the target-domain label.
            # This mapping is never enabled for real-source operation.
            now = time.monotonic_ns()
        else:
            return False
        age = now - captured_at_ns
        return 0 <= age <= DEFAULT_MAX_FRAME_AGE_NS

    def close(self) -> None:
        with self._condition:
            self._closing = True
            self._connected = False
            connections = []
            workers = []
            for stream in self._streams.values():
                stream.active = False
                stream.pending = None
                if stream.connection is not None:
                    connections.append(stream.connection)
                    stream.connection = None
                if stream.writer is not None:
                    workers.append(stream.writer)
            self._keyframe_requests.clear()
            self._condition.notify_all()
        for connection in connections:
            self._close_socket(connection)
        for writer in workers:
            if writer is not threading.current_thread():
                writer.join(timeout=self.timeout_seconds + 0.1)


class LocalFrameTrace:
    """Bounded metadata for one explicit local experiment. Flush after teardown."""

    MAX_EVENTS = 4096

    def __init__(self, directory: Path, synthetic: bool):
        self.directory = directory
        self.synthetic = synthetic
        self.events = []
        self.dropped = 0

    def source_clock(self, clock):
        if self.synthetic or clock == ClockDomain.MONOTONIC_NS:
            return time.monotonic_ns
        return lambda: time.clock_gettime_ns(time.CLOCK_BOOTTIME)

    def record(self, stage, feed, profile, epoch, sequence, captured_at_ns, clock, observed_ns):
        if len(self.events) >= self.MAX_EVENTS:
            self.dropped += 1
            return
        observed_clock = ("fixture.sender.monotonic_ns" if self.synthetic else "sender." + clock.value)
        self.events.append({
            "stage": stage, "feed": feed, "profile": profile.name, "epoch": epoch,
            "sequence": sequence, "captured_ns": captured_at_ns, "source_clock": clock.value,
            "observed_ns": observed_ns, "observed_clock": observed_clock,
        })

    def flush(self, exit_code):
        path = self.directory / "dispatcher.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            header = {"kind": "local-frame-trace", "schema": 1, "participant": "dispatcher",
                      "synthetic": self.synthetic, "event_count": len(self.events),
                      "dropped": self.dropped, "exit_code": exit_code}
            for row in (header, *self.events):
                stream.write(json.dumps(row, separators=(",", ":")) + "\n")


class MirrorIntegrationProcess:
    """Own the Go WebRTC process and its loopback publisher."""

    def __init__(
        self,
        *,
        go_binary: str = "go",
        workdir: str | os.PathLike[str] = ROOT / "webrtc",
        http_listen: str = DEFAULT_HTTP_LISTEN,
        publisher_listen: str = DEFAULT_PUBLISHER_LISTEN,
        ready_timeout_seconds: float = 30.0,
        lan_config: Path | None = None,
        mici_socket: Path | None = None,
        performance_log: Path | None = None,
        popen=subprocess.Popen,
    ) -> None:
        self.http_address = _split_loopback_address(http_listen)
        self.requested_publisher_address = _split_loopback_address(publisher_listen)
        self.go_binary = go_binary
        self.workdir = Path(workdir)
        self.ready_timeout_seconds = ready_timeout_seconds
        self.lan_config = lan_config
        self.mici_socket = mici_socket
        self.performance_log = performance_log
        self._popen = popen
        self.process: subprocess.Popen | None = None
        self.publisher_address: tuple[str, int] | None = None

    def command(self) -> list[str]:
        prefix = [self.go_binary]
        if Path(self.go_binary).name == "go":
            prefix += ["run", "./cmd/mirror-integration"]
        return [
            *prefix,
            "--http-listen",
            _format_address(self.http_address),
            "--publisher-listen",
            _format_address(self.requested_publisher_address),
            *( ["--mici-socket", str(self.mici_socket)] if self.mici_socket is not None else []),
            *(["--local-performance-log", str(self.performance_log)] if self.performance_log is not None else []),
            *(["--lan-config", str(self.lan_config)] if self.lan_config is not None else []),
        ]

    def start(self, stop=None, lan_health=None, enrollment=None, lan_bind_address=None) -> tuple[str, int]:
        if self.process is not None:
            raise DispatchError("integration server already started")
        if stop is not None and stop.is_set():
            raise DispatchError("sender start cancelled")
        try:
            config = (enrollment.startup_config(lan_bind_address) if enrollment is not None
                      else nullcontext(None))
            with config as fd:
                command = self.command()
                launch = {}
                if fd is not None:
                    command[-1] = f"/proc/self/fd/{fd}"
                    launch["pass_fds"] = (fd,)
                self.process = self._popen(
                    command,
                    cwd=self.workdir,
                    stdin=subprocess.DEVNULL,
                    # The bridge's stdout readiness describes loopback
                    # only. Publish our LAN readiness after checking its socket.
                    stdout=subprocess.DEVNULL if enrollment is not None else sys.stderr,
                    stderr=sys.stderr,
                    start_new_session=True,
                    **launch,
                )
        except OSError as exc:
            raise DispatchError("could not start Go integration server") from exc
        deadline = time.monotonic() + self.ready_timeout_seconds
        next_network_check = 0.0
        while time.monotonic() < deadline:
            if stop is not None and stop.is_set():
                raise DispatchError("sender start cancelled")
            now = time.monotonic()
            if lan_health is not None and now >= next_network_check:
                issue = lan_health()
                if issue is not None:
                    raise LANAddressLost(issue)
                next_network_check = now + ADDRESS_POLL_SECONDS
            if self.process.poll() is not None:
                # Configuration, certificate and binary errors are permanent
                # unless the exact enrolled address actually disappeared.
                if lan_health is not None and (issue := lan_health()) is not None:
                    raise LANAddressLost(issue)
                raise DispatchError(f"Go integration server exited with status {self.process.returncode}")
            try:
                response = _http_json(self.http_address, "/local/v1/readiness", timeout=0.5)
                address = (_split_loopback_address(response["publisher_address"])
                           if response.get("ready") is True else None)
            except (OSError, ValueError, KeyError):
                address = None
            if address is not None and (enrollment is None or owns_lan_listener(
                    self.process.pid, enrollment, bind_address=lan_bind_address)):
                self.publisher_address = address
                return self.publisher_address
            if stop is None:
                time.sleep(0.1)
            else:
                stop.wait(0.1)
        if lan_health is not None and (issue := lan_health()) is not None:
            raise LANAddressLost(issue)
        if enrollment is not None:
            raise DispatchError("enrolled LAN listener did not become ready; check TLS enrollment and bind availability")
        raise DispatchError("timed out waiting for the Go integration listeners")

    def demand(self) -> dict:
        if self.process is not None and self.process.poll() is not None:
            raise DispatchError(f"Go integration server exited with status {self.process.returncode}")
        return _http_json(self.http_address, "/local/v1/demand", timeout=0.5)

    def stop(self) -> None:
        process, self.process = self.process, None
        if process is None or process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                raise DispatchError("Go integration process did not exit after forced shutdown") from None


@dataclass
class _ActiveFeed:
    lease: object
    profiles: dict
    last_sent: dict
    last_submitted: dict
    ready_profiles: set
    encoders: dict
    epochs: dict
    profile_retry: dict
    raw_signature: tuple | None = None
    last_raw_sequence: int | None = None
    last_source_epoch: str | None = None


@dataclass
class _ReceiverRateState:
    session: object
    base_bps: int
    current_bps: int
    minimum_bps: int
    last_revision: int = 0
    high_loss_reports: int = 0
    low_loss_since: float | None = None
    last_adjustment_at: float = -1e30
    pending_bps: int | None = None
    control_failed: bool = False


class FeedDispatcher:
    """Demand-reconciled latest-only dispatch from FeedCoordinator to CMIP."""

    def __init__(self, coordinator: FeedCoordinator, publisher: CMIPPublisher, *, encoder: str,
                 ffmpeg: str = "ffmpeg", synthetic_test: bool = False, road_encoded: bool = False,
                 performance: LocalFrameTrace | None = None, encoder_backend: str | None = None,
                 encoder_binary: str | Path | None = None, v4l2_device: str = PRODUCT_DEVICE) -> None:
        self.coordinator = coordinator
        self.publisher = publisher
        self.encoder = encoder
        self.ffmpeg = ffmpeg
        self.synthetic_test = synthetic_test
        self.encoder_backend = encoder_backend or ("ffmpeg-synthetic" if synthetic_test else "native-v4l2")
        self.encoder_binary = encoder_binary
        self.v4l2_device = v4l2_device
        self.road_encoded = road_encoded
        self.performance = performance
        self.active: dict[str, _ActiveFeed] = {}
        self.last_errors: dict[str, str] = {}
        self._retry_after: dict[str, float] = {}
        self._retry_count: dict[str, int] = {}
        # Preserve per-profile cooldowns if admission temporarily defers a
        # failed encoder in favor of another eligible feed.
        self._profile_retry_after: dict[tuple[str, object], float] = {}
        self._retiring_encoders: dict[tuple[str, object], object] = {}
        self._profile_decisions: dict[tuple[str, object], str] = {}
        self._profile_subscribers: dict[tuple[str, object], int] = {}
        self._pending_keyframes: set[tuple[str, object]] = set()
        self._receiver_feedback: dict[tuple[str, object], dict] = {}
        self._receiver_rate: dict[tuple[str, object], _ReceiverRateState] = {}
        self._bitrate_work: queue.Queue = queue.Queue(maxsize=1)
        self._bitrate_lock = threading.Lock()
        self._bitrate_job: tuple | None = None
        self._bitrate_result: tuple | None = None
        self._bitrate_worker: threading.Thread | None = None
        self._closed = False

    def reconcile(self, demand: dict) -> None:
        self._consume_bitrate_result()
        self._receiver_feedback = _parse_receiver_feedback(demand)
        requested = _parse_demand(demand)
        requested_keys = {
            (feed_id, profile)
            for feed_id, profiles in requested.items()
            for profile, count in profiles.items()
            if count > 0
        }
        now = time.monotonic()
        for key, retry_at in tuple(self._profile_retry_after.items()):
            if key not in requested_keys or retry_at <= now:
                self._profile_retry_after.pop(key, None)
        keyframe_requests = _parse_keyframe_requests(demand)
        admitted, decisions = self._plan_admission(requested)
        self._profile_decisions = decisions
        self._profile_subscribers = {
            (feed_id, profile): count
            for feed_id, profiles in requested.items()
            for profile, count in profiles.items()
        }
        active_demands = set(admitted)
        sync_streams = getattr(self.publisher, "sync_streams", None)
        if callable(sync_streams):
            sync_streams(active_demands)
        self._pending_keyframes.intersection_update(active_demands)
        self._pending_keyframes.update(keyframe_requests & active_demands)
        self._deliver_pending_keyframes()
        for feed_id in PUBLIC_FEEDS:
            profiles = {
                profile: count for profile, count in requested.get(feed_id, {}).items()
                if (feed_id, profile) in admitted
            }
            if not profiles:
                self._release(feed_id)
                # Source cooldowns survive temporary admission deferral, but
                # disappear when viewers stop requesting this feed.
                if not requested.get(feed_id):
                    self._retry_after.pop(feed_id, None)
                    self._retry_count.pop(feed_id, None)
                continue
            lease_profile = PRIMARY if PRIMARY in profiles else SECONDARY
            current = self.active.get(feed_id)
            if current is not None:
                removed = set(current.profiles) - set(profiles)
                added = set(profiles) - set(current.profiles)
                for profile in removed:
                    self._pending_keyframes.discard((feed_id, profile))
                    self._close_encoder(feed_id, current, profile)
                    current.ready_profiles.discard(profile)
                    current.last_sent.pop(profile, None)
                    current.last_submitted.pop(profile, None)
                    current.profile_retry.pop(profile, None)
                for profile in added:
                    current.ready_profiles.discard(profile)
                    current.last_sent.pop(profile, None)
                    current.last_submitted.pop(profile, None)
                    current.profile_retry.pop(profile, None)
                current.profiles = profiles
            else:
                if time.monotonic() < self._retry_after.get(feed_id, 0.0):
                    continue
                try:
                    lease = self.coordinator.acquire(feed_id, lease_profile)
                except (BackendUnavailable, OSError, RuntimeError) as exc:
                    self.last_errors[feed_id] = _error_name(exc)
                    self._schedule_retry(feed_id)
                    continue
                self.active[feed_id] = _ActiveFeed(
                    lease=lease,
                    profiles=profiles,
                    last_sent={},
                    last_submitted={},
                    ready_profiles=set(),
                    epochs={},
                    profile_retry={},
                    encoders={},
                )
                self.last_errors.pop(feed_id, None)
                self._retry_after.pop(feed_id, None)
        self._deliver_pending_keyframes()
        self._update_receiver_bitrate()

    def _consume_bitrate_result(self) -> None:
        with self._bitrate_lock:
            result = self._bitrate_result
            self._bitrate_result = None
        if result is None:
            return
        key, session, target_bps, actual_bps, _error = result
        state = self._receiver_rate.get(key)
        if state is None or state.session is not session:
            return
        state.pending_bps = None
        if actual_bps == target_bps:
            state.current_bps = actual_bps
        else:
            state.current_bps = getattr(session, "bitrate_bps", state.current_bps)
            state.control_failed = True
            self.last_errors[key[0]] = "native_bitrate_update_failed"

    def _bitrate_worker_main(self) -> None:
        while True:
            try:
                job = self._bitrate_work.get(timeout=0.25)
            except queue.Empty:
                if self._closed:
                    return
                continue
            if job is None:
                self._bitrate_work.task_done()
                return
            key, session, target_bps = job
            actual_bps = None
            error = None
            try:
                if self._closed:
                    raise NativeV4L2Error("dispatcher closed during bitrate update")
                actual_bps = session.set_bitrate(target_bps)
                if actual_bps != target_bps:
                    raise NativeV4L2Error("native bitrate readback did not match request")
            except Exception as exc:
                error = _error_name(exc)
            with self._bitrate_lock:
                self._bitrate_result = (key, session, target_bps, actual_bps, error)
                self._bitrate_job = None
            self._bitrate_work.task_done()
            if self._closed:
                return

    def _queue_bitrate_update(self, key, state: _ReceiverRateState, target_bps: int, now: float) -> bool:
        if self._closed or target_bps == state.current_bps:
            return False
        with self._bitrate_lock:
            if self._bitrate_job is not None or self._bitrate_result is not None:
                return False
            job = (key, state.session, target_bps)
            try:
                self._bitrate_work.put_nowait(job)
            except queue.Full:
                return False
            self._bitrate_job = job
            worker = self._bitrate_worker
            if worker is None or not worker.is_alive():
                worker = threading.Thread(
                    target=self._bitrate_worker_main,
                    name="cm-bitrate-control",
                    daemon=True,
                )
                self._bitrate_worker = worker
                worker.start()
        state.pending_bps = target_bps
        state.last_adjustment_at = now
        return True

    def _update_receiver_bitrate(self) -> None:
        """Adapt one shared native feed only from fresh authenticated RTCP RR data."""
        live_sessions = {
            (feed_id, profile): session
            for feed_id, active in self.active.items()
            for profile, session in active.encoders.items()
        }
        for key, state in list(self._receiver_rate.items()):
            if live_sessions.get(key) is not state.session:
                del self._receiver_rate[key]

        if self.encoder_backend != "native-v4l2":
            return
        now = time.monotonic()
        for key, session in live_sessions.items():
            if key[0] not in PUBLIC_FEEDS or not callable(getattr(session, "set_bitrate", None)):
                continue
            initial_bps = getattr(session, "bitrate_bps", None)
            if type(initial_bps) is not int or initial_bps < MIN_BITRATE_BPS:
                continue
            rate = self._receiver_rate.get(key)
            if rate is None or rate.session is not session:
                rate = _ReceiverRateState(
                    session=session,
                    base_bps=initial_bps,
                    current_bps=initial_bps,
                    minimum_bps=min(initial_bps, max(MIN_BITRATE_BPS, initial_bps // BITRATE_MIN_BASE_FRACTION)),
                )
                self._receiver_rate[key] = rate
            if rate.control_failed:
                continue

            subscribers = self._profile_subscribers.get(key, 0)
            feedback = self._receiver_feedback.get(key)
            if (feedback is None or subscribers <= 0 or
                    feedback["subscribers"] != subscribers or
                    feedback["age_ms"] > MAX_RECEIVER_FEEDBACK_AGE_MS):
                rate.high_loss_reports = 0
                rate.low_loss_since = None
                continue

            active = self.active.get(key[0])
            if active is None or key[1] not in active.ready_profiles:
                # Receiver reports can outlive the encoder generation that
                # produced them. Drain those revisions until this session's
                # first validated IDR is published; only newer feedback may
                # tune the ready generation.
                rate.last_revision = max(rate.last_revision, feedback["revision"])
                rate.high_loss_reports = 0
                rate.low_loss_since = None
                continue

            revision = feedback["revision"]
            if revision <= rate.last_revision:
                continue
            rate.last_revision = revision
            loss = feedback["worst_loss_ppm"]
            if loss >= HIGH_RECEIVER_LOSS_PPM:
                rate.high_loss_reports += 1
                rate.low_loss_since = None
            elif loss <= LOW_RECEIVER_LOSS_PPM and feedback["reporters"] == subscribers:
                rate.high_loss_reports = 0
                if rate.low_loss_since is None:
                    rate.low_loss_since = now
            else:
                rate.high_loss_reports = 0
                rate.low_loss_since = None

            if rate.pending_bps is not None or now - rate.last_adjustment_at < BITRATE_MIN_CADENCE_SECONDS:
                continue
            if (loss >= SEVERE_RECEIVER_LOSS_PPM or rate.high_loss_reports >= 2):
                target = max(rate.minimum_bps,
                             rate.current_bps * BITRATE_DECREASE_NUMERATOR // BITRATE_DECREASE_DENOMINATOR)
                if target < rate.current_bps and self._queue_bitrate_update(key, rate, target, now):
                    rate.high_loss_reports = 0
            elif (rate.low_loss_since is not None and
                  now - rate.low_loss_since >= BITRATE_RECOVERY_HOLD_SECONDS):
                target = min(rate.base_bps,
                             rate.current_bps * BITRATE_RECOVERY_NUMERATOR // BITRATE_RECOVERY_DENOMINATOR)
                if target > rate.current_bps and self._queue_bitrate_update(key, rate, target, now):
                    rate.low_loss_since = now

    def _deliver_pending_keyframes(self) -> None:
        """Pass coalesced PLI/FIR requests only to live, matching encoders."""
        for feed_id, profile in tuple(self._pending_keyframes):
            state = self.active.get(feed_id)
            if state is None or profile not in state.profiles:
                continue
            session = state.encoders.get(profile)
            if session is None:
                continue
            if (self.encoder_backend == "native-v4l2"
                    and profile not in state.ready_profiles):
                # The Qualcomm helper forces and validates its first IDR
                # during startup. Until that IDR has crossed this dispatcher,
                # a pending initial PLI is already satisfied by startup and
                # must not race the helper's SIGUSR1 handler installation.
                continue
            request = getattr(session, "request_keyframe", None)
            if not callable(request):
                self.last_errors[feed_id] = "encoder_keyframe_request_unsupported"
                self._pending_keyframes.discard((feed_id, profile))
                continue
            try:
                request()
            except (H264StreamError, OSError, RuntimeError) as exc:
                self.last_errors[feed_id] = _error_name(exc)
                continue
            self._pending_keyframes.discard((feed_id, profile))

    def _publish_record(self, record: bytes) -> None:
        """Enqueue without socket I/O; transport errors fail the generation."""
        if not self.publisher.publish(record):
            failure = getattr(self.publisher, "failure", None)
            if isinstance(failure, str) and failure:
                raise DispatchError(f"CMIP publisher generation failed: {failure}")
            raise DispatchError("CMIP publisher is unavailable")
        self._consume_publisher_keyframe_requests()

    def _consume_publisher_keyframe_requests(self) -> None:
        take_requests = getattr(self.publisher, "take_keyframe_requests", None)
        if callable(take_requests):
            requests = take_requests()
            if not isinstance(requests, (set, frozenset)):
                return
            for key in requests:
                feed_id, profile = key
                state = self.active.get(feed_id)
                if state is None or profile not in state.profiles:
                    continue
                if state.encoders.get(profile) is None:
                    # Passive Cereal H.264 has no safe per-stream PLI source;
                    # remain blank until its natural random access point.
                    if self.road_encoded and feed_id in ("wide", "narrow"):
                        continue
                self._pending_keyframes.add(key)
            self._deliver_pending_keyframes()

    def _plan_admission(
        self, requested: dict[str, dict]
    ) -> tuple[set[tuple[str, object]], dict[tuple[str, object], str]]:
        """Select demand before sources are acquired or encoder processes start.

        Every requested primary has priority over every secondary. When
        secondaries exceed the remaining process slots, the profile with the
        largest shared subscriber group wins; canonical feed order breaks ties.
        Rejected profiles are explicit and create neither capture demand nor a
        retry loop.
        """
        decisions: dict[tuple[str, object], str] = {}
        primary: list[tuple[str, object, int]] = []
        secondary: list[tuple[str, object, int]] = []
        admitted: set[tuple[str, object]] = set()
        now = time.monotonic()

        for feed_id in PUBLIC_FEEDS:
            for profile in PROFILE_PRIORITY:
                count = requested.get(feed_id, {}).get(profile, 0)
                if count <= 0:
                    continue
                key = (feed_id, profile)
                if self.road_encoded and feed_id in ("wide", "narrow"):
                    # Passive H.264 has reference frames. No separate 5 FPS
                    # source is available, so do not synthesize one by dropping.
                    if profile == PRIMARY:
                        decisions[key] = "passive_h264"
                        admitted.add(key)
                    else:
                        decisions[key] = "source_profile_unavailable"
                    continue
                backend_available = (
                    self.encoder_backend == "native-v4l2" and self.encoder_binary is not None
                ) or (
                    self.encoder_backend == "ffmpeg-synthetic" and self.synthetic_test
                    and self.encoder is not None
                )
                if not backend_available:
                    decisions[key] = "encoder_unavailable"
                    continue
                if (self._retry_after.get(feed_id, 0.0) > now
                        or self._profile_retry_after.get(key, 0.0) > now):
                    # A cooling candidate cannot consume scarce admission
                    # capacity while its source/encoder is deliberately idle.
                    decisions[key] = "retry_backoff"
                    continue
                candidate = (feed_id, profile, count)
                (primary if profile == PRIMARY else secondary).append(candidate)

        if self.encoder_backend == "native-v4l2":
            # Until the target encoder has been measured, one hardware
            # session is the admission ceiling. Keep an already-running
            # demanded primary stable; otherwise use shared demand, then the
            # fixed canonical order as a deterministic tie break.
            running = {
                (feed_id, profile)
                for feed_id, state in self.active.items()
                for profile, session in state.encoders.items()
                if not session.reaped
            }
            primary.sort(key=lambda row: (
                0 if (row[0], row[1]) in running else 1,
                -row[2], PUBLIC_FEEDS.index(row[0]),
            ))
        else:
            primary.sort(key=lambda row: PUBLIC_FEEDS.index(row[0]))
        secondary.sort(key=lambda row: (-row[2], PUBLIC_FEEDS.index(row[0])))
        budgeted = primary + secondary
        selected = budgeted[:self._encoder_capacity()]
        admitted.update((feed_id, profile) for feed_id, profile, _ in selected)
        for feed_id, profile, _ in budgeted:
            decisions[(feed_id, profile)] = (
                "selected" if (feed_id, profile) in admitted else "capacity_exhausted"
            )
        return admitted, decisions

    def admission_snapshot(self) -> dict:
        """Return bounded admission state; target FPS is not an achieved rate."""
        self._prune_retiring_encoders()
        capacity = self._encoder_capacity()
        process_count = self._encoder_process_count(prune=False)
        pending_primaries = self._pending_primary_slots()
        profiles = []
        for feed_id in PUBLIC_FEEDS:
            for profile in PROFILE_PRIORITY:
                key = (feed_id, profile)
                decision = self._profile_decisions.get(key)
                if decision is None:
                    continue
                state = self.active.get(feed_id)
                session = state.encoders.get(profile) if state is not None else None
                if decision == "passive_h264":
                    encoder_state = "not_required"
                elif decision in ("capacity_exhausted", "source_profile_unavailable", "encoder_unavailable",
                                  "retry_backoff"):
                    encoder_state = "not_admitted"
                elif session is not None:
                    encoder_state = "running" if not session.reaped else "reaped"
                elif key in self._retiring_encoders:
                    encoder_state = "retiring"
                elif (profile == SECONDARY and pending_primaries
                      and process_count + 1 + pending_primaries > capacity):
                    encoder_state = "waiting_for_primary"
                elif process_count >= capacity:
                    encoder_state = "waiting_for_reap"
                else:
                    encoder_state = "pending"
                profiles.append({
                    "feed": feed_id,
                    "profile": profile.name,
                    "subscribers": self._profile_subscribers.get(key, 0),
                    "decision": decision,
                    "admission_status": {
                        "selected": "admitted",
                        "capacity_exhausted": "capacity_deferred",
                        "source_profile_unavailable": "source_profile_unavailable",
                        "encoder_unavailable": "encoder_unavailable",
                        "retry_backoff": "retry_backoff",
                        "passive_h264": "admitted_without_encoder",
                    }.get(decision, "unknown"),
                    "target_fps": profile.fps,
                    "fps_status": "target_not_measured",
                    "encoder_state": encoder_state,
                })
        return {
            "max_encoder_processes": capacity,
            "encoder_processes": process_count,
            "profiles": profiles,
        }

    def _encoder_capacity(self) -> int:
        # Three concurrent FFmpeg processes are synthetic host coverage only;
        # Qualcomm target concurrency remains one until parked evidence says
        # otherwise.
        return MAX_NATIVE_ENCODER_PROCESSES if self.encoder_backend == "native-v4l2" else MAX_ENCODER_PROCESSES

    def _prune_retiring_encoders(self) -> None:
        for key, session in tuple(self._retiring_encoders.items()):
            if session.reaped:
                del self._retiring_encoders[key]

    def _encoder_process_count(self, *, prune: bool = True) -> int:
        if prune:
            self._prune_retiring_encoders()
        return len(self._retiring_encoders) + sum(
            len(state.encoders) for state in self.active.values()
        )

    def _pending_primary_slots(self) -> int:
        """Count admitted raw primaries that still need a process slot."""
        pending = 0
        for (feed_id, profile), decision in self._profile_decisions.items():
            if profile != PRIMARY or decision != "selected":
                continue
            state = self.active.get(feed_id)
            if state is not None and PRIMARY in state.profiles and PRIMARY in state.encoders:
                continue
            pending += 1
        return pending

    def dispatch_once(self) -> int:
        failure = getattr(self.publisher, "failure", None)
        if isinstance(failure, str) and failure:
            raise DispatchError(f"CMIP publisher generation failed: {failure}")
        self._consume_publisher_keyframe_requests()
        self._prune_retiring_encoders()
        published = 0
        # Admission priority must also govern actual slot reuse. Otherwise a
        # secondary on the first feed could claim a slot released by a retired
        # encoder before a selected primary on a later feed is considered.
        ordered_states = sorted(
            tuple(self.active.items()),
            key=lambda item: (0 if PRIMARY in item[1].profiles else 1,
                              PUBLIC_FEEDS.index(item[0])),
        )
        for feed_id, state in ordered_states:
            feed_failed = False
            try:
                sample = self.coordinator.read(state.lease)
            except (BackendUnavailable, OSError, RuntimeError) as exc:
                self.last_errors[feed_id] = _error_name(exc)
                self._retire_after_fault(feed_id)
                continue
            source_epoch = sample.source_epoch if sample is not None else None
            pixels = None
            if sample is not None:
                if sample.layout.pixel_format in (SourceFormat.RGBA, SourceFormat.NV12):
                    if not self._fresh(sample.captured_at_ns, sample.clock_domain):
                        sample = None
                    else:
                        raw_format = sample.layout.pixel_format
                        signature = (raw_format, sample.width, sample.height, sample.layout,
                                     source_epoch, sample.clock_domain)
                        reset = (signature != state.raw_signature or
                                 (state.last_raw_sequence is not None and
                                  sample.sequence < state.last_raw_sequence))
                        if reset:
                            reset_stream = getattr(self.publisher, "reset_stream", None)
                            for profile in tuple(state.profiles):
                                self._close_encoder(feed_id, state, profile)
                                if callable(reset_stream):
                                    reset_stream(feed_id, profile)
                            state.last_submitted.clear()
                            state.raw_signature = signature
                            state.last_raw_sequence = None
                        if sample.sequence == state.last_raw_sequence:
                            sample = None
                        else:
                            state.last_raw_sequence = sample.sequence
                elif source_epoch != state.last_source_epoch:
                    state.ready_profiles.clear()
                    state.last_sent.clear()
                    reset_stream = getattr(self.publisher, "reset_stream", None)
                    if callable(reset_stream):
                        for profile in state.profiles:
                            reset_stream(feed_id, profile)
                    state.last_source_epoch = source_epoch
            for profile, session in tuple(state.encoders.items()):
                try:
                    output = session.read_latest()
                except H264StreamError as exc:
                    self.last_errors[feed_id] = _error_name(exc)
                    self._close_encoder(feed_id, state, profile)
                    self._schedule_profile_retry(feed_id, state, profile, time.monotonic() + 0.5)
                    continue
                if output is None:
                    continue
                if (self.encoder_backend == "native-v4l2"
                        and not matches_profile_level(
                            output.config,
                            profile_level_for_output(*session.output_size, profile.fps))):
                    self._close_encoder(feed_id, state, profile)
                    self._schedule_profile_retry(feed_id, state, profile, time.monotonic() + 0.5)
                    self.last_errors[feed_id] = "encoder_profile_incompatible"
                    continue
                if (self.encoder_backend != "native-v4l2"
                        and not matches_negotiated_profile(output.config)):
                    self._close_encoder(feed_id, state, profile)
                    self._schedule_profile_retry(feed_id, state, profile, time.monotonic() + 0.5)
                    self.last_errors[feed_id] = "encoder_profile_incompatible"
                    continue
                clock = state.raw_signature[-1]
                if output.epoch != state.epochs[profile] or not self._fresh(output.captured_at_ns, clock):
                    self._close_encoder(feed_id, state, profile)
                    self._schedule_profile_retry(feed_id, state, profile, time.monotonic() + 0.5)
                    self.last_errors[feed_id] = "stale_encoder_output"
                    continue
                record = EncodedEnvelope(
                    feed_id=feed_id, profile=profile, kind=output.kind,
                    clock_domain=clock.value, epoch=output.epoch,
                    sequence=output.sequence, captured_at_ns=output.captured_at_ns,
                    config=output.config, payload=output.payload,
                ).encode()
                if self.performance is not None and output.completed_at_ns is not None:
                    self.performance.record("encoded_for_dispatch", feed_id, profile, output.epoch,
                                            output.sequence, output.captured_at_ns, clock, output.completed_at_ns)
                if output.kind == "idr" and profile not in state.ready_profiles:
                    state.ready_profiles.add(profile)
                    if self.encoder_backend == "native-v4l2":
                        # Startup's IDR satisfies only the requests already
                        # pending; publishing can surface newer CMIP feedback.
                        self._pending_keyframes.discard((feed_id, profile))
                self._publish_record(record)
                self._profile_retry_after.pop((feed_id, profile), None)
                state.last_sent[profile] = time.monotonic()
                self.last_errors.pop(feed_id, None)
                self._retry_count.pop(feed_id, None)
                published += 1
            if feed_failed:
                continue
            if sample is None:
                continue
            for profile in PROFILE_PRIORITY:
                if profile not in state.profiles:
                    continue
                now = time.monotonic()
                if sample.layout.pixel_format in (SourceFormat.RGBA, SourceFormat.NV12):
                    if now - state.last_submitted.get(profile, -math.inf) < 1.0 / profile.fps:
                        continue
                    if now < state.profile_retry.get(profile, 0.0):
                        continue
                    if self.encoder_backend == "ffmpeg-synthetic" and self.encoder is None:
                        self.last_errors[feed_id] = "raw_source_encoder_unavailable"
                        continue
                    if self.encoder_backend == "native-v4l2" and not self.encoder_binary:
                        self.last_errors[feed_id] = "native_encoder_binary_unavailable"
                        continue
                    session = state.encoders.get(profile)
                    try:
                        if session is None:
                            retire_key = (feed_id, profile)
                            if retire_key in self._retiring_encoders:
                                continue
                            count = self._encoder_process_count()
                            reserved = self._pending_primary_slots() if profile == SECONDARY else 0
                            if count + 1 + reserved > self._encoder_capacity():
                                # Reserve slots against secondaries, not against
                                # another primary ready to use a free slot.
                                # Retiring processes count until actually reaped.
                                continue
                        if self.encoder_backend == "native-v4l2":
                            if sample.layout.visible_crop not in (None, (0, 0, sample.width, sample.height)):
                                raise NativeV4L2Error("native encoder cannot honor the source visible crop")
                            if pixels is None:
                                if raw_format == SourceFormat.NV12 and feed_id in ("wide", "narrow"):
                                    pixels, width, height = sample.payload, sample.width, sample.height
                                elif raw_format == SourceFormat.RGBA and feed_id == "ui":
                                    pixels, width, height = sample.payload, sample.width, sample.height
                                else:
                                    raise ValueError("raw format does not belong to this feed")
                        elif pixels is None:
                            if raw_format == SourceFormat.NV12 and feed_id in ("wide", "narrow"):
                                pixels, width, height = pack_nv12(sample)
                            elif raw_format == SourceFormat.RGBA and feed_id == "ui":
                                pixels, width, height = sample.payload, sample.width, sample.height
                            else:
                                raise ValueError("raw format does not belong to this feed")
                        output_size = None
                        if raw_format == SourceFormat.NV12 and profile == SECONDARY:
                            profile_input_size = ((sample.width, sample.height)
                                                  if self.encoder_backend == "native-v4l2"
                                                  else (width, height))
                            output_size = secondary_size(*profile_input_size)
                        if session is None:
                            timing = ({"completion_clock": self.performance.source_clock(sample.clock_domain)}
                                      if self.performance is not None else {})
                            if self.encoder_backend == "native-v4l2":
                                raw_stride = (sample.layout.stride if raw_format == SourceFormat.NV12
                                              else sample.width * 4)
                                raw_uv = sample.layout.uv_offset if raw_format == SourceFormat.NV12 else 0
                                coded_size = output_size or (sample.width, sample.height)
                                session = NativeV4L2Session(
                                    helper=self.encoder_binary, device=self.v4l2_device,
                                    feed_id=feed_id, profile=profile, input_format=raw_format.value,
                                    width=sample.width, height=sample.height,
                                    stride=raw_stride, uv_offset=raw_uv,
                                    output_size=output_size,
                                    bitrate_bps=target_bitrate_bps(
                                        coded_size[0], coded_size[1], profile.fps),
                                    **timing,
                                )
                            elif self.encoder_backend == "ffmpeg-synthetic" and self.synthetic_test:
                                synthetic_backend = _synthetic_ffmpeg_backend()
                                session = synthetic_backend.PersistentH264Session(
                                    width=width, height=height, fps=profile.fps,
                                    pixel_format=raw_format.value, output_size=output_size,
                                    encoder=self.encoder, ffmpeg=self.ffmpeg,
                                    synthetic_test=True, **timing,
                                )
                            else:
                                raise NativeV4L2Error("software encoding is restricted to synthetic fixtures")
                            state.encoders[profile] = session
                            state.epochs[profile] = uuid.uuid4().hex
                            session.start()
                            self._deliver_pending_keyframes()
                        if self.encoder_backend == "native-v4l2":
                            admitted = session.submit_frame(sample, epoch=state.epochs[profile])
                        else:
                            admitted = session.submit(
                                pixels, sequence=sample.sequence,
                                captured_at_ns=sample.captured_at_ns, epoch=state.epochs[profile],
                            )
                        if self.performance is not None and admitted:
                            self.performance.record("capture_admitted", feed_id, profile, state.epochs[profile],
                                                    sample.sequence, sample.captured_at_ns,
                                                    sample.clock_domain, sample.captured_at_ns)
                    except (H264StreamError, OSError, ValueError) as exc:
                        self.last_errors[feed_id] = _error_name(exc)
                        self._close_encoder(feed_id, state, profile)
                        self._schedule_profile_retry(feed_id, state, profile, now + 0.5)
                        continue
                    state.last_submitted[profile] = now
                    continue
                elif sample.layout.pixel_format == SourceFormat.H264:
                    if not source_epoch or sample.clock_domain not in (ClockDomain.MONOTONIC_NS, ClockDomain.BOOTTIME_NS):
                        self.last_errors[feed_id] = "encoded_source_metadata_invalid"
                        continue
                    if not matches_negotiated_profile(sample.codec_config):
                        self.last_errors[feed_id] = "encoded_source_profile_incompatible"
                        continue
                    if not sample.keyframe and profile not in state.ready_profiles:
                        continue
                    if sample.keyframe:
                        state.ready_profiles.add(profile)
                    record = EncodedEnvelope(
                        feed_id=feed_id,
                        profile=profile,
                        kind="idr" if sample.keyframe else "p",
                        clock_domain=sample.clock_domain.value,
                        epoch=source_epoch,
                        sequence=sample.sequence,
                        captured_at_ns=sample.captured_at_ns,
                        config=sample.codec_config,
                        payload=sample.payload,
                    ).encode()
                else:
                    self.last_errors[feed_id] = "unsupported_raw_source"
                    continue
                self._publish_record(record)
                state.last_sent[profile] = now
                self.last_errors.pop(feed_id, None)
                self._retry_count.pop(feed_id, None)
                published += 1
        return published

    def _fresh(self, captured_ns: int, clock: ClockDomain,
               max_age_ns: int = DEFAULT_MAX_FRAME_AGE_NS) -> bool:
        if clock == ClockDomain.MONOTONIC_NS or self.synthetic_test:
            now = time.monotonic_ns()
        elif clock == ClockDomain.BOOTTIME_NS and hasattr(time, "CLOCK_BOOTTIME"):
            now = time.clock_gettime_ns(time.CLOCK_BOOTTIME)
        else:
            return False
        return 0 <= now - captured_ns <= max_age_ns

    def _release(self, feed_id: str) -> None:
        state = self.active.pop(feed_id, None)
        self._pending_keyframes = {
            key for key in self._pending_keyframes if key[0] != feed_id
        }
        if state is None:
            return
        state.ready_profiles.clear()
        for profile in tuple(state.encoders):
            self._close_encoder(feed_id, state, profile)
        try:
            self.coordinator.release(state.lease)
        except Exception as exc:
            self.last_errors[feed_id] = _error_name(exc)

    def _close_encoder(self, feed_id: str, state: _ActiveFeed, profile) -> None:
        state.epochs.pop(profile, None)
        state.ready_profiles.discard(profile)
        session = state.encoders.pop(profile, None)
        self._receiver_rate.pop((feed_id, profile), None)
        if session is not None:
            session.close()
            if not session.reaped:
                self._retiring_encoders[(feed_id, profile)] = session

    def _schedule_retry(self, feed_id: str) -> None:
        count = min(4, self._retry_count.get(feed_id, 0) + 1)
        self._retry_count[feed_id] = count
        self._retry_after[feed_id] = time.monotonic() + min(8.0, 0.5 * (2 ** (count - 1)))

    def _schedule_profile_retry(self, feed_id: str, state: _ActiveFeed, profile, retry_at: float) -> None:
        state.profile_retry[profile] = retry_at
        self._profile_retry_after[(feed_id, profile)] = retry_at

    def _retire_after_fault(self, feed_id: str) -> None:
        self._release(feed_id)
        self._schedule_retry(feed_id)

    def close(self) -> None:
        self._closed = True
        sync_streams = getattr(self.publisher, "sync_streams", None)
        if callable(sync_streams):
            sync_streams(set())
        for feed_id in tuple(self.active):
            self._release(feed_id)

    def wait_for_encoder_shutdown(self, timeout_seconds: float = 1.6) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while any(not session.reaped for session in self._retiring_encoders.values()):
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)
        return True


def _parse_demand(value: dict) -> dict[str, dict]:
    if not isinstance(value, dict) or not isinstance(value.get("feeds"), list):
        raise ValueError("Go demand response has invalid shape")
    parsed: dict[str, dict] = {}
    profiles = {"primary": PRIMARY, "secondary": SECONDARY}
    for row in value["feeds"]:
        if not isinstance(row, dict):
            continue
        feed_id = row.get("id")
        profile_name = row.get("profile")
        count = row.get("subscribers")
        if feed_id == "driver" or feed_id not in ("ui", "wide", "narrow"):
            continue
        if profile_name not in profiles or type(count) is not int or not 0 <= count <= 1024:
            continue
        if count > 0:
            parsed.setdefault(feed_id, {})[profiles[profile_name]] = count
    return parsed


def _parse_receiver_feedback(value: dict) -> dict[tuple[str, object], dict]:
    """Accept only bounded, fresh aggregates derived by the authenticated Go peer."""
    rows = value.get("receiver_feedback") if isinstance(value, dict) else None
    if not isinstance(rows, list) or len(rows) > len(PUBLIC_FEEDS) * 2:
        return {}
    profile_map = {"primary": PRIMARY, "secondary": SECONDARY}
    result = {}
    rejected = set()
    for row in rows:
        if not isinstance(row, dict) or row.get("source") != RECEIVER_FEEDBACK_SOURCE:
            continue
        feed = row.get("feed")
        profile_name = row.get("profile")
        if not isinstance(feed, str) or feed not in PUBLIC_FEEDS or not isinstance(profile_name, str):
            continue
        profile = profile_map.get(profile_name)
        if profile is None:
            continue
        key = (feed, profile)
        if key in result or key in rejected:
            result.pop(key, None)
            rejected.add(key)
            continue
        # Treat a malformed first row and a later valid duplicate as ambiguous
        # too. Local bridge corruption must never choose a winner by order.
        rejected.add(key)
        loss = row.get("worst_loss_ppm")
        reporters = row.get("reporters")
        subscribers = row.get("subscribers")
        revision = row.get("revision")
        age_ms = row.get("age_ms")
        if (type(loss) is not int or not 0 <= loss <= 1_000_000 or
                type(reporters) is not int or not 1 <= reporters <= 128 or
                type(subscribers) is not int or not 1 <= subscribers <= 1024 or
                reporters > subscribers or
                type(revision) is not int or not 1 <= revision <= 0x7FFFFFFFFFFFFFFF or
                type(age_ms) is not int or not 0 <= age_ms <= MAX_RECEIVER_FEEDBACK_AGE_MS):
            continue
        result[key] = {
            "worst_loss_ppm": loss,
            "reporters": reporters,
            "subscribers": subscribers,
            "revision": revision,
            "age_ms": age_ms,
        }
        rejected.discard(key)
    return result


def _parse_keyframe_requests(value: dict) -> set[tuple[str, object]]:
    """Read only the bounded public feed/profile set from the loopback bridge."""
    if not isinstance(value, dict):
        return set()
    rows = value.get("keyframe_requests", [])
    if not isinstance(rows, list):
        return set()
    profiles = {"primary": PRIMARY, "secondary": SECONDARY}
    result = set()
    for row in rows[:6]:
        if not isinstance(row, dict):
            continue
        feed_id = row.get("feed")
        profile = profiles.get(row.get("profile"))
        if feed_id in ("ui", "wide", "narrow") and profile is not None:
            result.add((feed_id, profile))
    return result


def _http_json(address: tuple[str, int], path: str, timeout: float) -> dict:
    connection = http.client.HTTPConnection(*address, timeout=timeout)
    try:
        connection.request("GET", path, headers={"Cache-Control": "no-store"})
        response = connection.getresponse()
        if response.status != 200:
            raise OSError(f"local integration endpoint returned HTTP {response.status}")
        payload = response.read(64 * 1024)
        if len(payload) >= 64 * 1024:
            raise ValueError("local integration response exceeds byte limit")
        value = json.loads(payload.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("local integration response must be a JSON object")
        return value
    finally:
        connection.close()


def _split_loopback_address(value: str) -> tuple[str, int]:
    if not isinstance(value, str) or ":" not in value:
        raise ValueError("listener address must be host:port")
    host, port_text = value.rsplit(":", 1)
    port = int(port_text)
    if not _loopback_ipv4(host) or not 1 <= port <= 65535:
        raise ValueError("listener address must be numeric loopback IPv4 with port 1..65535")
    return host, port


def _loopback_ipv4(host: str) -> bool:
    try:
        return socket.inet_aton(host) == socket.inet_aton("127.0.0.1") or host.startswith("127.")
    except OSError:
        return False


def _format_address(address: tuple[str, int]) -> str:
    return f"{address[0]}:{address[1]}"


def _error_name(exc: BaseException) -> str:
    return type(exc).__name__[:64]


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Supervise real-source CMIP feed dispatch to the local WebRTC bridge")
    parser.add_argument("--go-binary", default="go", help="Go executable, or a prebuilt mirror-integration binary")
    parser.add_argument("--go-workdir", default=str(ROOT / "webrtc"))
    parser.add_argument("--http-listen", default=DEFAULT_HTTP_LISTEN)
    parser.add_argument("--publisher-listen", default=DEFAULT_PUBLISHER_LISTEN)
    parser.add_argument("--ui-socket", default=os.environ.get("ZOOMPILOT_RAW_UI_IPC_SOCKET", DEFAULT_UI_SOCKET))
    parser.add_argument("--mici-socket", type=Path, default=None,
                        help="private same-user control socket for an already approved Sender")
    parser.add_argument("--encoder-backend", choices=("native-v4l2", "ffmpeg-synthetic"),
                        default=None)
    parser.add_argument("--encoder-binary", type=Path,
                        help="installed Linux/ARM64 Qualcomm V4L2 helper; required for real sources")
    parser.add_argument("--v4l2-device", default=PRODUCT_DEVICE)
    parser.add_argument("--encoder", default=None,
                        help="FFmpeg codec name; only explicit synthetic mode accepts libx264")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--approval-marker", type=Path, help="require this local approval marker for LAN operation")
    parser.add_argument("--lan-config", type=Path, help="explicit private-LAN HTTPS configuration")
    parser.add_argument("--road-source", choices=("nv12", "passive-h264"), default="nv12")
    parser.add_argument("--synthetic", action="store_true", help="explicit raw three-feed fixture mode; never reads source devices")
    parser.add_argument("--synthetic-width", type=int, default=320)
    parser.add_argument("--synthetic-height", type=int, default=240)
    parser.add_argument("--synthetic-fps", type=int, default=20)
    parser.add_argument("--probe-only", action="store_true", help="probe encoder and exit")
    parser.add_argument("--probe-encode", action="store_true", help="probe one synthetic encoded frame (no camera input)")
    parser.add_argument("--ready-timeout", type=float, default=30.0)
    parser.add_argument("--poll-interval", type=float, default=POLL_INTERVAL_SECONDS)
    parser.add_argument("--demand-poll-interval", type=float, default=DEMAND_POLL_SECONDS)
    parser.add_argument("--local-performance-dir", type=Path,
                        help="new private directory for bounded loopback RAW timing traces")
    args = parser.parse_args(argv)
    if args.probe_encode:
        parser.error("--probe-encode is not implemented; refusing to start the feed dispatcher")
    if args.encoder_backend is None:
        args.encoder_backend = "ffmpeg-synthetic" if args.synthetic and args.encoder == "libx264" else "native-v4l2"
    if args.local_performance_dir is not None and (
            args.lan_config is not None or args.road_source != "nv12" or args.probe_only or args.probe_encode
            or Path(args.go_binary).name == "go"):
        parser.error("performance traces require the prebuilt bridge and a local RAW sender without LAN signaling")
    if args.synthetic and (args.encoder_backend != "ffmpeg-synthetic"
                           or args.encoder != "libx264" or args.encoder_binary is not None):
        parser.error("--synthetic requires explicit --encoder libx264")
    if args.synthetic and args.road_source != "nv12":
        parser.error("--synthetic requires the raw NV12 road source")
    if args.synthetic and args.approval_marker is not None:
        parser.error("synthetic fixtures cannot consume a production approval marker")
    if args.lan_config is not None and args.synthetic:
        parser.error("synthetic dispatcher cannot open LAN signaling")
    if not args.synthetic and (args.encoder_backend != "native-v4l2" or args.encoder is not None
                               or args.encoder_binary is None):
        parser.error("real-source mode requires --encoder-backend native-v4l2 and --encoder-binary")
    if not args.synthetic and args.approval_marker is None:
        parser.error("real-source native encoding requires explicit local operator admission")
    if args.encoder_backend == "native-v4l2" and args.v4l2_device != PRODUCT_DEVICE:
        parser.error("native backend accepts only the verified Qualcomm V4L2 by-path")
    if args.encoder_backend == "ffmpeg-synthetic" and not args.synthetic:
        parser.error("FFmpeg encoder is restricted to explicit synthetic fixtures")
    if not all(math.isfinite(value) and value > 0
               for value in (args.ready_timeout, args.poll_interval, args.demand_poll_interval)):
        parser.error("timeouts and poll intervals must be finite and positive")
    if args.lan_config is not None and (args.ready_timeout > 30 or args.poll_interval > ADDRESS_POLL_SECONDS):
        parser.error("LAN readiness timeout is capped at 30 seconds and polling at one second")
    try:
        _split_loopback_address(args.http_listen)
        _split_loopback_address(args.publisher_listen)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def _run_generation(args, stop, enrollment, performance=None):
    if stop.is_set():
        return 0
    approval_digest = None
    if not args.synthetic:
        if args.approval_marker != APPROVAL_MARKER_PATH:
            raise LANConfigurationError("native sender approval must use the installed private marker")
        approval_digest = validate_approval_marker(args.approval_marker)
    integration = MirrorIntegrationProcess(
        go_binary=args.go_binary,
        workdir=args.go_workdir,
        http_listen=args.http_listen,
        publisher_listen=args.publisher_listen,
        ready_timeout_seconds=args.ready_timeout,
        lan_config=enrollment.config if enrollment is not None else None,
        mici_socket=args.mici_socket,
        performance_log=performance.directory / "bridge.jsonl" if performance is not None else None,
    )
    publisher = None
    dispatcher = None
    bind_address = enrollment.current_address() if enrollment is not None else None
    if enrollment is not None and bind_address is None:
        raise LANAddressLost(enrollment.address_status() or
                             "approved interface address disappeared before sender generation start")
    lan_health = (lambda: enrollment.address_status(expected_address=bind_address)) \
        if enrollment is not None else None
    try:
        publisher_address = integration.start(stop, lan_health, enrollment, bind_address)
        ui_reader = (SyntheticUiReader(args.synthetic_width, args.synthetic_height, args.synthetic_fps)
                     if args.synthetic else UnixFrameReceiver(args.ui_socket))
        road_encoded = args.road_source == "passive-h264"
        if road_encoded:
            road_raw = None
        elif args.synthetic:
            road_raw = VisionIpcRoadSource(client_factory=SyntheticRoadClient,
                                          stream_types={"wide": "wide", "narrow": "narrow"},
                                          boottime_ns=time.monotonic_ns)
        else:
            road_raw = VisionIpcRoadSource()
        coordinator = FeedCoordinator(ui_reader=ui_reader,
                                      road_h264=H264CerealSource() if road_encoded else None,
                                      road_nv12=road_raw,
                                      road_source_kind="h264" if road_encoded else "nv12")
        publisher = CMIPPublisher(publisher_address, synthetic_test=args.synthetic)
        if not publisher.connect():
            raise DispatchError("Go CMIP listener refused loopback connection")
        dispatcher = FeedDispatcher(coordinator, publisher, encoder=args.encoder, ffmpeg=args.ffmpeg,
                                    encoder_backend=args.encoder_backend,
                                    encoder_binary=args.encoder_binary,
                                    v4l2_device=args.v4l2_device,
                                    synthetic_test=args.synthetic, road_encoded=road_encoded,
                                    performance=performance)
        print("feed dispatcher ready; awaiting local viewer demand", file=sys.stderr)
        next_demand_poll = next_network_check = 0.0
        last_admission_report = None
        while not stop.is_set():
            now = time.monotonic()
            if (approval_digest is not None
                    and validate_approval_marker(args.approval_marker) != approval_digest):
                raise LANConfigurationError("local sender approval changed; native encoding stopped")
            if lan_health is not None and now >= next_network_check:
                issue = lan_health()
                if issue is not None:
                    raise LANAddressLost(issue)
                if not owns_lan_listener(integration.process.pid, enrollment, bind_address=bind_address):
                    raise DispatchError("enrolled LAN listener stopped; check sender logs before restarting")
                next_network_check = now + ADDRESS_POLL_SECONDS
            if now >= next_demand_poll:
                try:
                    dispatcher.reconcile(integration.demand())
                except (OSError, ValueError, DispatchError) as exc:
                    dispatcher.close()
                    dispatcher.last_errors["bridge"] = _error_name(exc)
                next_demand_poll = now + args.demand_poll_interval
            dispatcher.dispatch_once()
            snapshot = dispatcher.admission_snapshot()
            reportable = {
                "max_encoder_processes": snapshot["max_encoder_processes"],
                "encoder_processes": snapshot["encoder_processes"],
                "profiles": [
                    {key: row[key] for key in (
                        "feed", "profile", "decision", "admission_status",
                        "target_fps", "fps_status", "encoder_state",
                    )}
                    for row in snapshot["profiles"]
                ],
            }
            if reportable != last_admission_report:
                print("feed dispatcher admission: " + json.dumps(reportable, sort_keys=True, separators=(",", ":")),
                      file=sys.stderr)
                last_admission_report = reportable
            if integration.process is not None and integration.process.poll() is not None:
                raise DispatchError(f"Go integration server exited with status {integration.process.returncode}")
            stop.wait(args.poll_interval)
        return 0
    except LANAddressLost:
        raise
    except LANConfigurationError:
        raise
    except DispatchError as exc:
        if stop.is_set():
            return 0
        print(f"feed dispatcher unavailable: {exc}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError) as exc:
        print(f"feed dispatcher unavailable: {_error_name(exc)}", file=sys.stderr)
        return 2
    finally:
        # Close signaling/peers before releasing source leases on loss.
        try:
            integration.stop()
        finally:
            if dispatcher is not None:
                dispatcher.close()
            if publisher is not None:
                publisher.close()
            if dispatcher is not None and not dispatcher.wait_for_encoder_shutdown():
                # Do not hand hardware ownership to a new generation when
                # teardown of the previous one could not be verified.
                if enrollment is not None:
                    raise LANConfigurationError("encoder shutdown could not be verified; LAN recovery stopped")
                print("encoder shutdown exceeded its reap deadline", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    stop = threading.Event()
    previous_term = signal.signal(signal.SIGTERM, lambda *_: stop.set())
    report = lambda message: print(f"feed dispatcher: {message}", file=sys.stderr)
    try:
        enrollment = None
        approval_digest = None
        if not args.synthetic:
            if args.approval_marker != APPROVAL_MARKER_PATH:
                raise LANConfigurationError("native sender approval must use the installed private marker")
            approval_digest = validate_approval_marker(args.approval_marker)
        if args.lan_config is not None:
            if Path(args.go_binary).name == "go":
                raise LANConfigurationError("LAN startup requires the staged mirror-integration executable")
            enrollment = LANEnrollment.load(args.lan_config.resolve(), Path(args.go_workdir),
                                            args.approval_marker)
        if args.synthetic:
            synthetic_backend = _synthetic_ffmpeg_backend()
            synthetic_backend.probe_backend(
                ffmpeg=args.ffmpeg,
                encoder=args.encoder,
                synthetic_test=True,
                run_synthetic_frame=True,
                persistent=True,
            )
            if args.probe_only:
                print(f"synthetic FFmpeg backend ready: {args.encoder}")
                return 0
        else:
            helper = validate_helper_runtime(args.encoder_binary)
            if args.probe_only:
                print(f"native helper staged: {helper}; V4L2 capability not opened")
                return 0
        if args.local_performance_dir is not None:
            try:
                directory = args.local_performance_dir.resolve()
                directory.mkdir(mode=0o700)
            except OSError:
                report("cannot create a new private performance directory")
                return 2
            performance = LocalFrameTrace(directory, args.synthetic)
            status = 2
            try:
                status = _run_generation(args, stop, None, performance)
            finally:
                try:
                    performance.flush(status)
                except OSError:
                    report("local performance trace could not be written")
                    status = 2
            return status
        if enrollment is None:
            return _run_generation(args, stop, None)
        return supervise_lan(enrollment.address_status, lambda: _run_generation(args, stop, enrollment),
                             stop, report)
    except (DispatchError, H264StreamError, LANConfigurationError) as exc:
        report(str(exc))
        return 2
    except KeyboardInterrupt:
        return 0
    finally:
        signal.signal(signal.SIGTERM, previous_term)


if __name__ == "__main__":
    raise SystemExit(main())
