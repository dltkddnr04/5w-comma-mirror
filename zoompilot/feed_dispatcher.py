"""Supervise the local WebRTC bridge and dispatch demanded ZoomPilot feeds.

The normal path reads the owned raw UI IPC and already-published Cereal road
H.264 topics. It never opens V4L2 camera input or starts a road encoder.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

from comma.media_contract import ClockDomain, PRIMARY, SECONDARY, CapturedFrame
from comma.media_ipc_v3 import EncodedEnvelope
from zoompilot.feed_coordinator import BackendUnavailable, FeedCoordinator, MediaInput, SourceFormat
from zoompilot.ffmpeg_backend import (
    FFmpegBackendError,
    PRODUCT_ENCODER,
    SYNTHETIC_ENCODER,
    encode_rgba_record,
    probe_backend,
)
from zoompilot.road_source import H264CerealSource
from zoompilot.ui_source import UnixFrameReceiver


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_UI_SOCKET = "/data/5w-comma-mirror/ui.sock"
MAX_CMIP_RECORD_BYTES = 8 * 1024 * 1024
POLL_INTERVAL_SECONDS = 0.05
DEMAND_POLL_SECONDS = 0.20
DEFAULT_HTTP_LISTEN = "127.0.0.1:8767"
DEFAULT_PUBLISHER_LISTEN = "127.0.0.1:8768"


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
        color = (self.sequence * 29) % 220
        rgba = bytes((color, 80, 160, 255)) * (self.width * self.height)
        return CapturedFrame(
            feed_id="ui",
            sequence=self.sequence,
            captured_at_ns=time.monotonic_ns(),
            clock_domain=ClockDomain.MONOTONIC_NS,
            width=self.width,
            height=self.height,
            payload=rgba,
        )


class CMIPPublisher:
    """A bounded loopback-only writer for self-framed CMIP v3 records."""

    def __init__(self, address: tuple[str, int], timeout_seconds: float = 0.5) -> None:
        host, port = address
        if not _loopback_ipv4(host) or not 1 <= port <= 65535:
            raise ValueError("CMIP publisher must be a numeric loopback IPv4 endpoint")
        self.address = address
        self.timeout_seconds = timeout_seconds
        self._socket: socket.socket | None = None

    @property
    def connected(self) -> bool:
        return self._socket is not None

    def connect(self) -> bool:
        if self._socket is not None:
            return True
        try:
            connection = socket.create_connection(self.address, timeout=self.timeout_seconds)
            connection.settimeout(self.timeout_seconds)
        except OSError:
            return False
        self._socket = connection
        return True

    def publish(self, record: bytes) -> bool:
        if not isinstance(record, bytes) or not 1 <= len(record) <= MAX_CMIP_RECORD_BYTES:
            raise ValueError("CMIP record is empty or exceeds the byte limit")
        envelope = EncodedEnvelope.decode(record)
        if envelope.feed_id == "driver":
            raise ValueError("Driver feed dispatch is disabled")
        if not self.connect():
            return False
        try:
            self._socket.sendall(record)
            return True
        except OSError:
            self.close()
            return False

    def close(self) -> None:
        connection, self._socket = self._socket, None
        if connection is not None:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()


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
        popen=subprocess.Popen,
    ) -> None:
        self.http_address = _split_loopback_address(http_listen)
        self.requested_publisher_address = _split_loopback_address(publisher_listen)
        self.go_binary = go_binary
        self.workdir = Path(workdir)
        self.ready_timeout_seconds = ready_timeout_seconds
        self.lan_config = lan_config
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
            *(["--lan-config", str(self.lan_config)] if self.lan_config is not None else []),
        ]

    def start(self) -> tuple[str, int]:
        if self.process is not None:
            raise DispatchError("integration server already started")
        try:
            self.process = self._popen(
                self.command(),
                cwd=self.workdir,
                stdin=subprocess.DEVNULL,
                stdout=sys.stderr,
                stderr=sys.stderr,
                start_new_session=True,
            )
        except OSError as exc:
            raise DispatchError("could not start Go integration server") from exc
        deadline = time.monotonic() + self.ready_timeout_seconds
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise DispatchError(f"Go integration server exited with status {self.process.returncode}")
            try:
                response = _http_json(self.http_address, "/local/v1/readiness", timeout=0.5)
                if response.get("ready") is True:
                    self.publisher_address = _split_loopback_address(response["publisher_address"])
                    return self.publisher_address
            except (OSError, ValueError, KeyError, json.JSONDecodeError):
                pass
            time.sleep(0.1)
        self.stop()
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
            process.wait(timeout=2.0)


@dataclass
class _ActiveFeed:
    lease: object
    lease_profile: object
    profiles: dict
    last_sent: dict
    ready_profiles: set
    ui_epoch: str
    last_ui_sequence: int | None = None
    last_source_epoch: str | None = None


class FeedDispatcher:
    """Demand-reconciled latest-only dispatch from FeedCoordinator to CMIP."""

    def __init__(self, coordinator: FeedCoordinator, publisher: CMIPPublisher, *, encoder: str,
                 ffmpeg: str = "ffmpeg", synthetic_test: bool = False) -> None:
        self.coordinator = coordinator
        self.publisher = publisher
        self.encoder = encoder
        self.ffmpeg = ffmpeg
        self.synthetic_test = synthetic_test
        self.active: dict[str, _ActiveFeed] = {}
        self.last_errors: dict[str, str] = {}

    def reconcile(self, demand: dict) -> None:
        desired = _parse_demand(demand)
        for feed_id in ("ui", "wide", "narrow"):
            profiles = desired.get(feed_id, {})
            if feed_id in ("wide", "narrow"):
                # Passive H.264 has reference frames. No separate 5 FPS
                # source is available, so do not synthesize one by dropping.
                profiles = {profile: count for profile, count in profiles.items()
                            if profile == PRIMARY}
            if not profiles:
                self._release(feed_id)
                continue
            lease_profile = PRIMARY if PRIMARY in profiles else SECONDARY
            current = self.active.get(feed_id)
            if current is not None and current.lease_profile != lease_profile:
                self._release(feed_id)
                current = None
            if current is not None:
                removed = set(current.profiles) - set(profiles)
                added = set(profiles) - set(current.profiles)
                for profile in removed:
                    current.ready_profiles.discard(profile)
                    current.last_sent.pop(profile, None)
                for profile in added:
                    current.ready_profiles.discard(profile)
                    current.last_sent.pop(profile, None)
                current.profiles = profiles
            else:
                try:
                    lease = self.coordinator.acquire(feed_id, lease_profile)
                except (BackendUnavailable, OSError, RuntimeError) as exc:
                    self.last_errors[feed_id] = _error_name(exc)
                    continue
                self.active[feed_id] = _ActiveFeed(
                    lease=lease,
                    lease_profile=lease_profile,
                    profiles=profiles,
                    last_sent={},
                    ready_profiles=set(),
                    ui_epoch=uuid.uuid4().hex,
                )
                self.last_errors.pop(feed_id, None)

    def dispatch_once(self) -> int:
        published = 0
        for feed_id, state in tuple(self.active.items()):
            try:
                sample = self.coordinator.read(state.lease)
            except (BackendUnavailable, OSError, RuntimeError) as exc:
                self.last_errors[feed_id] = _error_name(exc)
                self._release(feed_id)
                continue
            if sample is None:
                continue
            source_epoch = sample.source_epoch
            if feed_id == "ui":
                if state.last_ui_sequence is not None and sample.sequence <= state.last_ui_sequence:
                    state.ui_epoch = uuid.uuid4().hex
                    state.ready_profiles.clear()
                    state.last_sent.clear()
                state.last_ui_sequence = sample.sequence
                source_epoch = state.ui_epoch
            elif source_epoch != state.last_source_epoch:
                state.ready_profiles.clear()
                state.last_sent.clear()
                state.last_source_epoch = source_epoch
            for profile in tuple(state.profiles):
                now = time.monotonic()
                if (sample.layout.pixel_format == SourceFormat.RGBA and
                        now - state.last_sent.get(profile, 0.0) < 1.0 / profile.fps):
                    continue
                if sample.layout.pixel_format == SourceFormat.RGBA:
                    if feed_id != "ui" or self.encoder is None:
                        self.last_errors[feed_id] = "raw_source_encoder_unavailable"
                        continue
                    record = encode_rgba_record(
                        sample.payload,
                        width=sample.width,
                        height=sample.height,
                        sequence=sample.sequence,
                        captured_at_ns=sample.captured_at_ns,
                        epoch=source_epoch,
                        encoder=self.encoder,
                        ffmpeg=self.ffmpeg,
                        synthetic_test=self.synthetic_test,
                        profile=profile,
                    )
                    state.ready_profiles.add(profile)
                elif sample.layout.pixel_format == SourceFormat.H264:
                    if not source_epoch or sample.clock_domain not in (ClockDomain.MONOTONIC_NS, ClockDomain.BOOTTIME_NS):
                        self.last_errors[feed_id] = "encoded_source_metadata_invalid"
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
                if self.publisher.publish(record):
                    state.last_sent[profile] = now
                    self.last_errors.pop(feed_id, None)
                    published += 1
                else:
                    state.ready_profiles.clear()
                    self.last_errors[feed_id] = "publisher_disconnected"
                    self._release(feed_id)
                    break
        return published

    def _release(self, feed_id: str) -> None:
        state = self.active.pop(feed_id, None)
        if state is None:
            return
        state.ready_profiles.clear()
        try:
            self.coordinator.release(state.lease)
        except Exception as exc:
            self.last_errors[feed_id] = _error_name(exc)

    def close(self) -> None:
        for feed_id in tuple(self.active):
            self._release(feed_id)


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
    parser.add_argument("--encoder", default=PRODUCT_ENCODER)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--lan-config", type=Path, help="explicit private-LAN HTTPS configuration")
    parser.add_argument("--synthetic", action="store_true", help="explicit UI fixture mode; never reads source devices")
    parser.add_argument("--synthetic-width", type=int, default=320)
    parser.add_argument("--synthetic-height", type=int, default=240)
    parser.add_argument("--synthetic-fps", type=int, default=5)
    parser.add_argument("--probe-only", action="store_true", help="probe encoder and exit")
    parser.add_argument("--probe-encode", action="store_true", help="probe one synthetic encoded frame (no camera input)")
    parser.add_argument("--ready-timeout", type=float, default=30.0)
    parser.add_argument("--poll-interval", type=float, default=POLL_INTERVAL_SECONDS)
    parser.add_argument("--demand-poll-interval", type=float, default=DEMAND_POLL_SECONDS)
    args = parser.parse_args(argv)
    if args.synthetic and args.encoder != SYNTHETIC_ENCODER:
        parser.error("--synthetic requires explicit --encoder libx264")
    if args.lan_config is not None and args.synthetic:
        parser.error("synthetic dispatcher cannot open LAN signaling")
    if not args.synthetic and args.encoder != PRODUCT_ENCODER:
        parser.error("real-source mode requires --encoder h264_v4l2m2m")
    if args.ready_timeout <= 0 or args.poll_interval <= 0 or args.demand_poll_interval <= 0:
        parser.error("timeouts and poll intervals must be positive")
    try:
        _split_loopback_address(args.http_listen)
        _split_loopback_address(args.publisher_listen)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    synthetic_test = bool(args.synthetic)
    try:
        probe_backend(
            ffmpeg=args.ffmpeg,
            encoder=args.encoder,
            synthetic_test=synthetic_test,
            run_synthetic_frame=synthetic_test or args.probe_encode or not args.probe_only,
        )
    except FFmpegBackendError as exc:
        print(f"feed dispatcher unavailable: {exc}", file=sys.stderr)
        return 2
    if args.probe_only:
        print(f"FFmpeg backend ready: {args.encoder}")
        return 0

    integration = MirrorIntegrationProcess(
        go_binary=args.go_binary,
        workdir=args.go_workdir,
        http_listen=args.http_listen,
        publisher_listen=args.publisher_listen,
        ready_timeout_seconds=args.ready_timeout,
        lan_config=args.lan_config.resolve() if args.lan_config is not None else None,
    )
    try:
        publisher_address = integration.start()
    except DispatchError as exc:
        print(f"feed dispatcher unavailable: {exc}", file=sys.stderr)
        return 2

    ui_reader = (
        SyntheticUiReader(args.synthetic_width, args.synthetic_height, args.synthetic_fps)
        if args.synthetic else UnixFrameReceiver(args.ui_socket)
    )
    road_reader = None if args.synthetic else H264CerealSource()
    coordinator = FeedCoordinator(ui_reader=ui_reader, road_h264=road_reader, road_source_kind="h264")
    publisher = CMIPPublisher(publisher_address)
    if not publisher.connect():
        integration.stop()
        print("feed dispatcher unavailable: Go CMIP listener refused loopback connection", file=sys.stderr)
        return 2
    dispatcher = FeedDispatcher(
        coordinator, publisher, encoder=args.encoder,
        ffmpeg=args.ffmpeg, synthetic_test=synthetic_test,
    )
    stop = threading.Event()
    previous_term = signal.signal(signal.SIGTERM, lambda *_: stop.set())
    print("feed dispatcher ready; awaiting local viewer demand", file=sys.stderr)
    next_demand_poll = 0.0
    try:
        while not stop.is_set():
            now = time.monotonic()
            if now >= next_demand_poll:
                try:
                    dispatcher.reconcile(integration.demand())
                except (OSError, ValueError, DispatchError) as exc:
                    dispatcher.close()
                    dispatcher.last_errors["bridge"] = _error_name(exc)
                next_demand_poll = now + args.demand_poll_interval
            dispatcher.dispatch_once()
            if integration.process is not None and integration.process.poll() is not None:
                return integration.process.returncode or 1
            stop.wait(args.poll_interval)
    except KeyboardInterrupt:
        return 0
    finally:
        dispatcher.close()
        publisher.close()
        integration.stop()
        signal.signal(signal.SIGTERM, previous_term)


if __name__ == "__main__":
    raise SystemExit(main())
