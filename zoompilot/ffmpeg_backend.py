"""Explicit, bounded FFmpeg H.264 encoder helpers for the real-source runner.

Importing this module never launches FFmpeg. The production path supports only
``h264_v4l2m2m``; ``libx264`` is accepted only when the caller explicitly opts
into a synthetic test path.
"""

from __future__ import annotations

from dataclasses import dataclass
from collections import deque
from io import BufferedReader
import os
import queue
import re
import subprocess
import threading
import time
import zlib
from typing import Callable, Iterable

from comma.media_contract import MAX_IPC_PAYLOAD, PRIMARY, QualityProfile
from comma.media_ipc_v3 import EncodedEnvelope


PRODUCT_ENCODER = "h264_v4l2m2m"
SYNTHETIC_ENCODER = "libx264"
MAX_WIDTH = 3840
MAX_HEIGHT = 2160
MAX_RAW_BYTES = MAX_IPC_PAYLOAD
MAX_AU_BYTES = 1024 * 1024
MAX_CONFIG_BYTES = 64 * 1024
MAX_COMMAND_TIMEOUT_SECONDS = 5.0
MAX_PROBE_OUTPUT_BYTES = 1024 * 1024


class FFmpegBackendError(RuntimeError):
    """FFmpeg is missing, unsupported, timed out, or returned invalid media."""


@dataclass(frozen=True)
class BackendProbe:
    ffmpeg: str
    encoder: str
    available: bool
    encoder_list: frozenset[str]
    synthetic_frame_ok: bool = False


def _validate_timeout(timeout_seconds: float) -> None:
    if not 0 < timeout_seconds <= MAX_COMMAND_TIMEOUT_SECONDS:
        raise ValueError(f"timeout must be in (0, {MAX_COMMAND_TIMEOUT_SECONDS}] seconds")


def _validate_encoder(encoder: str, synthetic_test: bool) -> None:
    if encoder == PRODUCT_ENCODER:
        return
    if encoder == SYNTHETIC_ENCODER and synthetic_test:
        return
    if encoder == SYNTHETIC_ENCODER:
        raise FFmpegBackendError("libx264 is allowed only for an explicit synthetic test")
    raise FFmpegBackendError("production encoding requires the explicit h264_v4l2m2m backend")


def parse_encoder_listing(output: bytes | str) -> frozenset[str]:
    """Extract encoder names from FFmpeg's `-encoders` output."""
    if isinstance(output, bytes):
        text = output.decode("utf-8", errors="replace")
    else:
        text = output
    if len(text) > MAX_PROBE_OUTPUT_BYTES:
        raise FFmpegBackendError("FFmpeg encoder listing exceeds output bound")
    encoders = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 2 and len(fields[0]) == 6 and fields[0][0] in "VAS.":
            encoders.add(fields[1])
    return frozenset(encoders)


def list_encoders(ffmpeg: str = "ffmpeg", timeout_seconds: float = 2.0) -> frozenset[str]:
    """Run only the bounded encoder-list probe; no camera/device is opened."""
    _validate_timeout(timeout_seconds)
    try:
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegBackendError("FFmpeg encoder-list probe timed out") from exc
    except OSError as exc:
        raise FFmpegBackendError("FFmpeg executable is unavailable") from exc
    output = result.stdout or b""
    if len(output) > MAX_PROBE_OUTPUT_BYTES:
        raise FFmpegBackendError("FFmpeg encoder listing exceeds output bound")
    if result.returncode != 0:
        raise FFmpegBackendError("FFmpeg encoder-list probe failed")
    return parse_encoder_listing(output)


def list_bitstream_filters(ffmpeg: str = "ffmpeg", timeout_seconds: float = 2.0) -> frozenset[str]:
    """Probe bounded FFmpeg bitstream-filter capabilities without opening inputs."""
    _validate_timeout(timeout_seconds)
    try:
        result = subprocess.run(
            [ffmpeg, "-hide_banner", "-bsfs"], stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegBackendError("FFmpeg bitstream-filter probe timed out") from exc
    except OSError as exc:
        raise FFmpegBackendError("FFmpeg executable is unavailable") from exc
    output = result.stdout or b""
    if len(output) > MAX_PROBE_OUTPUT_BYTES:
        raise FFmpegBackendError("FFmpeg bitstream-filter listing exceeds output bound")
    if result.returncode != 0:
        raise FFmpegBackendError("FFmpeg bitstream-filter probe failed")
    text = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else output
    return frozenset(line.strip() for line in text.splitlines() if line.strip() and not line.startswith("Bitstream filters:"))


def probe_backend(
    *,
    ffmpeg: str = "ffmpeg",
    encoder: str = PRODUCT_ENCODER,
    synthetic_test: bool = False,
    run_synthetic_frame: bool = False,
    persistent: bool = False,
    timeout_seconds: float = 2.0,
) -> BackendProbe:
    """Check the requested encoder and optionally encode one synthetic frame.

    ``run_synthetic_frame`` is an explicit opt-in: the routine feeds one
    synthetic RGBA frame to the encoder but never accesses V4L2 input devices.
    """
    _validate_encoder(encoder, synthetic_test)
    names = list_encoders(ffmpeg, timeout_seconds)
    available = encoder in names
    if not available:
        raise FFmpegBackendError(f"requested FFmpeg encoder is unavailable: {encoder}")
    if persistent and not {"h264_metadata", "h264_mp4toannexb"}.issubset(
            list_bitstream_filters(ffmpeg, timeout_seconds)):
        raise FFmpegBackendError("persistent H.264 output requires FFmpeg Annex-B and AUD filters")
    result = BackendProbe(ffmpeg, encoder, True, names)
    if run_synthetic_frame:
        frame = bytes((0, 0, 0, 255)) * (64 * 64)
        if persistent:
            session = PersistentH264Session(width=64, height=64, fps=5, encoder=encoder,
                                            ffmpeg=ffmpeg, synthetic_test=synthetic_test)
            try:
                session.start()
                session.submit(frame, sequence=1, captured_at_ns=time.monotonic_ns(), epoch="ffmpeg-probe")
                deadline = time.monotonic() + timeout_seconds
                while time.monotonic() < deadline:
                    output = session.read_latest()
                    if output is not None and output.kind == "idr":
                        break
                    time.sleep(0.01)
                else:
                    raise FFmpegBackendError("persistent FFmpeg single-frame probe timed out")
            finally:
                session.close()
                if not session._reaped.wait(1.6) or not session.reaped:
                    raise FFmpegBackendError("persistent FFmpeg probe did not release its process")
        else:
            encode_rgba_record(
                frame,
                width=64,
                height=64,
                sequence=1,
                captured_at_ns=1,
                epoch="ffmpeg-probe",
                encoder=encoder,
                ffmpeg=ffmpeg,
                synthetic_test=synthetic_test,
                timeout_seconds=min(timeout_seconds, 3.0),
            )
        result = BackendProbe(ffmpeg, encoder, True, names, synthetic_frame_ok=True)
    return result


def _annex_b_units(data: bytes) -> list[tuple[int, bytes]]:
    """Return NAL type and canonical start-code-prefixed Annex-B bytes."""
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
    if not starts or any(data[:starts[0][0]]):
        raise FFmpegBackendError("encoder output is not Annex-B H.264")
    units = []
    for index, (start, prefix) in enumerate(starts):
        end = starts[index + 1][0] if index + 1 < len(starts) else len(data)
        nal = data[start + prefix:end].rstrip(b"\x00")
        if not nal or nal[0] & 0x80:
            raise FFmpegBackendError("encoder output contains an invalid NAL unit")
        units.append((nal[0] & 0x1F, b"\x00\x00\x00\x01" + nal))
    return units


def make_ffmpeg_command(
    *,
    width: int,
    height: int,
    encoder: str,
    ffmpeg: str = "ffmpeg",
    synthetic_test: bool = False,
    fps: int = 20,
    persistent: bool = False,
    pixel_format: str = "rgba",
    output_size: tuple[int, int] | None = None,
) -> list[str]:
    """Build a bounded raw-video to Annex-B command without shell parsing."""
    _validate_encoder(encoder, synthetic_test)
    if not (1 <= width <= MAX_WIDTH and 1 <= height <= MAX_HEIGHT):
        raise ValueError("frame dimensions exceed supported bounds")
    if width % 2 or height % 2:
        raise ValueError("H.264 yuv420p dimensions must be even")
    if not 1 <= fps <= 60:
        raise ValueError("FPS must be between 1 and 60")
    if pixel_format not in ("rgba", "nv12"):
        raise ValueError("unsupported encoder input format")
    filters = []
    if output_size is not None:
        out_width, out_height = output_size
        if not (2 <= out_width <= width and 2 <= out_height <= height
                and out_width % 2 == out_height % 2 == 0):
            raise ValueError("invalid H.264 output dimensions")
        filters.append(f"scale={out_width}:{out_height}:flags=fast_bilinear")
    filters.append("format=nv12" if encoder == PRODUCT_ENCODER else "format=yuv420p")
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-filter_threads", "1", "-f", "rawvideo",
               "-pixel_format", pixel_format, "-video_size", f"{width}x{height}",
               "-framerate", str(fps), "-i", "pipe:0", "-an", "-vf", ",".join(filters),
               "-c:v", encoder]
    if persistent:
        command += ["-bf", "0", "-g", str(fps), "-keyint_min", str(fps)]
    else:
        command += ["-frames:v", "1", "-g", "1", "-keyint_min", "1"]
    if encoder == SYNTHETIC_ENCODER:
        command += ["-profile:v", "baseline", "-level:v", "3.1"]
        if persistent:
            command += ["-tune", "zerolatency", "-preset", "ultrafast",
                        "-x264-params", f"aud=0:repeat-headers=1:keyint={fps}:min-keyint={fps}:scenecut=0"]
        else:
            command += ["-x264-params", "repeat-headers=1:keyint=1:min-keyint=1:scenecut=0"]
    elif persistent:
        # Generic encoder options request periodic random-access frames. Device
        # support and actual keyframe/config behavior remain a target gate.
        command += ["-force_key_frames", f"expr:gte(n,n_forced*{fps})"]
    if persistent:
        # Global BSFs run before tee. Both slaves receive the same Annex-B
        # packet. Write its length and checksum first to avoid pipe deadlock.
        command += ["-bsf:v", "h264_mp4toannexb,h264_metadata=aud=insert",
                    "-map", "0:v:0", "-f", "tee",
                    "[f=framecrc:flush_packets=1]pipe:{metadata_fd}|[f=h264:flush_packets=1]pipe:1"]
    else:
        command += ["-f", "h264", "pipe:1"]
    return command


def encode_rgba_record(
    rgba: bytes,
    *,
    width: int,
    height: int,
    sequence: int,
    captured_at_ns: int,
    epoch: str,
    encoder: str = PRODUCT_ENCODER,
    ffmpeg: str = "ffmpeg",
    synthetic_test: bool = False,
    profile: QualityProfile = PRIMARY,
    timeout_seconds: float = 2.0,
) -> bytes:
    """Encode exactly one owned RGBA frame and return one CMIP v3 IDR record."""
    _validate_timeout(timeout_seconds)
    command = make_ffmpeg_command(
        width=width, height=height, encoder=encoder, ffmpeg=ffmpeg,
        synthetic_test=synthetic_test,
    )
    expected = width * height * 4
    if not isinstance(rgba, bytes) or len(rgba) != expected:
        raise ValueError("RGBA input size does not match dimensions")
    if expected > MAX_RAW_BYTES:
        raise ValueError("RGBA input exceeds bounded frame size")
    if not 0 <= sequence <= 0xFFFFFFFFFFFFFFFF or not 0 < captured_at_ns <= 0xFFFFFFFFFFFFFFFF:
        raise ValueError("invalid capture sequence or timestamp")
    try:
        result = subprocess.run(
            command,
            input=rgba,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise FFmpegBackendError("FFmpeg frame encode timed out") from exc
    except OSError as exc:
        raise FFmpegBackendError("FFmpeg frame encode could not start") from exc
    output = result.stdout or b""
    if len(output) > MAX_CONFIG_BYTES + MAX_AU_BYTES:
        raise FFmpegBackendError("encoded H.264 output exceeds bound")
    if result.returncode != 0:
        raise FFmpegBackendError("FFmpeg frame encode failed")
    units = _annex_b_units(output)
    config_units = [unit for kind, unit in units if kind in (7, 8)]
    config_types = {kind for kind, _ in units if kind in (7, 8)}
    if config_types != {7, 8}:
        raise FFmpegBackendError("H.264 output is missing SPS or PPS")
    if not any(kind == 5 for kind, _ in units):
        raise FFmpegBackendError("H.264 output is missing an IDR frame")
    config = b"".join(config_units)
    payload = b"".join(unit for kind, unit in units if kind not in (7, 8))
    if len(config) > MAX_CONFIG_BYTES or len(payload) > MAX_AU_BYTES:
        raise FFmpegBackendError("H.264 config or access unit exceeds CMIP bound")
    return EncodedEnvelope(
        feed_id="ui",
        profile=profile,
        kind="idr",
        clock_domain="monotonic_ns",
        epoch=epoch,
        sequence=sequence,
        captured_at_ns=captured_at_ns,
        config=config,
        payload=payload,
    ).encode()


def run_synthetic_probe(
    *,
    encoder: str = PRODUCT_ENCODER,
    ffmpeg: str = "ffmpeg",
    synthetic_test: bool = False,
    timeout_seconds: float = 3.0,
) -> bytes:
    """Explicitly encode one synthetic 64x64 frame; no input device is opened."""
    pixels = bytes((0, 0, 0, 255)) * (64 * 64)
    return encode_rgba_record(
        pixels,
        width=64,
        height=64,
        sequence=1,
        captured_at_ns=1,
        epoch="ffmpeg-probe",
        encoder=encoder,
        ffmpeg=ffmpeg,
        synthetic_test=synthetic_test,
        timeout_seconds=timeout_seconds,
    )


@dataclass(frozen=True)
class _RawInput:
    rgba: bytes
    sequence: int
    captured_at_ns: int
    epoch: str


@dataclass(frozen=True)
class _EncodedOutput:
    sequence: int
    captured_at_ns: int
    epoch: str
    kind: str
    config: bytes
    payload: bytes
    completed_at_ns: int | None = None


MAX_PACKET_BYTES = MAX_AU_BYTES + MAX_CONFIG_BYTES
MAX_FRAMECRC_LINE = 1024


def _read_framed_packet(headers, payload, expected_sequence: int, fps: int) -> bytes:
    """Read one tee packet using its framecrc record, not a pipe read boundary."""
    timebase = f"#tb 0: 1/{fps}".encode()
    correct_timebase = expected_sequence > 0
    for _ in range(16):
        line = headers.readline(MAX_FRAMECRC_LINE + 1)
        if not line or not line.endswith(b"\n") or len(line) > MAX_FRAMECRC_LINE:
            raise FFmpegBackendError("persistent encoder packet metadata missing or oversized")
        if not line.startswith(b"#"):
            break
        if expected_sequence != 0:
            raise FFmpegBackendError("unexpected persistent encoder packet metadata header")
        if line.startswith(b"#tb "):
            correct_timebase = line.strip() == timebase
    else:
        raise FFmpegBackendError("too many persistent encoder metadata headers")
    fields = line.split(b",", 6)
    try:
        stream, dts, pts, _duration, size = map(int, fields[:5])
        checksum = int(fields[5].strip(), 16)
    except (IndexError, ValueError) as exc:
        raise FFmpegBackendError("invalid persistent encoder packet metadata") from exc
    if (not correct_timebase or stream != 0 or dts != expected_sequence
            or pts != expected_sequence or not 0 < size <= MAX_PACKET_BYTES
            or not 0 <= checksum <= 0xffffffff):
        raise FFmpegBackendError("persistent encoder packet order, timebase or size invalid")
    unit = payload.read(size)
    if len(unit) != size or zlib.adler32(unit, 0) != checksum:
        raise FFmpegBackendError("persistent encoder packet length or checksum mismatch")
    return unit


class PersistentH264Session:
    """One demand-owned FFmpeg process with bounded latest input/output queues.

    The caller submits only owned, tightly packed raw frames off the renderer thread. FFmpeg
    owns the continuous codec reference chain; output overflow invalidates the
    subscriber decoder chain until a complete SPS/PPS plus IDR arrives.
    """

    MAX_IN_FLIGHT = 2
    MAX_OUTPUT_STALL_SECONDS = 2.0

    def __init__(self, *, width: int, height: int, fps: int, encoder: str,
                 ffmpeg: str = "ffmpeg", synthetic_test: bool = False,
                 pixel_format: str = "rgba", output_size: tuple[int, int] | None = None,
                 completion_clock: Callable[[], int] | None = None) -> None:
        _validate_encoder(encoder, synthetic_test)
        if not 2 <= width <= MAX_WIDTH or not 2 <= height <= MAX_HEIGHT or width % 2 or height % 2:
            raise ValueError("persistent H.264 dimensions must be even and bounded")
        if not 1 <= fps <= 60:
            raise ValueError("persistent H.264 FPS must be between 1 and 60")
        self.width, self.height, self.fps = width, height, fps
        self.encoder, self.ffmpeg = encoder, ffmpeg
        self.synthetic_test = synthetic_test
        self._completion_clock = completion_clock
        self.command = make_ffmpeg_command(width=width, height=height, fps=fps,
                                           encoder=encoder, ffmpeg=ffmpeg,
                                           synthetic_test=synthetic_test, persistent=True,
                                           pixel_format=pixel_format, output_size=output_size)
        self.frame_bytes = width * height * 4 if pixel_format == "rgba" else width * height * 3 // 2
        if self.frame_bytes > MAX_RAW_BYTES:
            raise ValueError("encoder frame exceeds the byte bound")
        self._process = None
        self._packet_metadata = None
        self._input: queue.Queue[_RawInput] = queue.Queue(maxsize=1)
        self._output: queue.Queue[_EncodedOutput] = queue.Queue(maxsize=1)
        self._pending = deque()
        self._pending_lock = threading.Lock()
        self._in_flight = threading.BoundedSemaphore(self.MAX_IN_FLIGHT)
        self._output_lock = threading.Lock()
        self._stop = threading.Event()
        self._failure: str | None = None
        self._closed = False
        self._decoder_ready = False
        self._config_parts: dict[int, bytes] = {}
        self._config = b""
        self._source_epoch: str | None = None
        self._started_at: float | None = None
        self._last_input_at: float | None = None
        self._last_output_at: float | None = None
        self.output_overflows = 0
        self.frames_encoded = 0
        self._threads: list[threading.Thread] = []
        self._reaped = threading.Event()
        self._reaper: threading.Thread | None = None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def start(self) -> None:
        if self._closed:
            raise FFmpegBackendError("persistent encoder session is closed")
        if self._process is not None:
            return
        read_fd, write_fd = os.pipe()
        self._packet_metadata = os.fdopen(read_fd, "rb")
        try:
            command = self.command[:-1] + [self.command[-1].format(metadata_fd=write_fd)]
            self._process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, bufsize=0, pass_fds=(write_fd,),
            )
        except OSError as exc:
            self._packet_metadata.close()
            raise FFmpegBackendError("persistent FFmpeg encoder could not start") from exc
        finally:
            os.close(write_fd)
        self._started_at = time.monotonic()
        self._threads = [
            threading.Thread(target=self._write_loop, name="comma-h264-input", daemon=True),
            threading.Thread(target=self._read_loop, name="comma-h264-output", daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def submit(self, pixels: bytes, *, sequence: int, captured_at_ns: int, epoch: str) -> bool:
        if self._closed:
            raise FFmpegBackendError("persistent encoder session is closed")
        self._raise_failure()
        if not isinstance(pixels, bytes) or len(pixels) != self.frame_bytes:
            raise ValueError("raw input size does not match persistent session dimensions")
        if not 0 <= sequence <= 0xffffffffffffffff:
            raise ValueError("persistent encoder input exceeds bounds")
        if not 0 < captured_at_ns <= 0xffffffffffffffff or not isinstance(epoch, str) or not epoch:
            raise ValueError("persistent encoder source metadata is invalid")
        if len(epoch.encode("utf-8")) > 128:
            raise ValueError("persistent encoder epoch exceeds bound")
        if self._source_epoch is None:
            self._source_epoch = epoch
        elif self._source_epoch != epoch:
            raise FFmpegBackendError("source epoch changed; retire and recreate encoder session")
        frame = _RawInput(pixels, sequence, captured_at_ns, epoch)
        if self._last_input_at is None:
            self._last_input_at = time.monotonic()
        try:
            self._input.put_nowait(frame)
        except queue.Full:
            try:
                self._input.get_nowait()
            except queue.Empty:
                pass
            self._input.put_nowait(frame)
        return True

    def read_latest(self) -> _EncodedOutput | None:
        self.check_progress()
        self._raise_failure()
        with self._output_lock:
            if self._closed:
                return None
            try:
                return self._output.get_nowait()
            except queue.Empty:
                return None

    def check_progress(self) -> None:
        if self._closed or self._failure is not None:
            return
        reference = self._last_output_at
        if reference is None and self._last_input_at is not None:
            reference = self._last_input_at
        if reference is None:
            return
        if time.monotonic() - reference > self.MAX_OUTPUT_STALL_SECONDS:
            self._set_failure("persistent FFmpeg encoder output stalled")

    def _raise_failure(self) -> None:
        if self._failure is not None:
            raise FFmpegBackendError(self._failure)

    def _set_failure(self, message: str) -> None:
        if self._failure is None and not self._closed:
            self._failure = message
            self._stop.set()
            process = self._process
            if process is not None and process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass

    def _write_loop(self) -> None:
        assert self._process is not None and self._process.stdin is not None
        stream = self._process.stdin
        while not self._stop.is_set():
            try:
                frame = self._input.get(timeout=0.05)
            except queue.Empty:
                continue
            acquired = False
            while not self._stop.is_set():
                acquired = self._in_flight.acquire(timeout=0.05)
                if acquired:
                    break
            if self._stop.is_set():
                if acquired:
                    self._in_flight.release()
                return
            with self._pending_lock:
                self._pending.append(frame)
            try:
                view = memoryview(frame.rgba)
                while view and not self._stop.is_set():
                    written = stream.write(view)
                    if not written:
                        raise BrokenPipeError("encoder input pipe made no progress")
                    view = view[written:]
            except (OSError, ValueError) as exc:
                with self._pending_lock:
                    if self._pending and self._pending[-1] is frame:
                        self._pending.pop()
                        self._in_flight.release()
                if not self._stop.is_set():
                    self._set_failure("persistent FFmpeg input pipe failed")
                return

    def _read_loop(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        assert self._packet_metadata is not None
        # FileIO.read(n) can return fewer bytes while a packet is being
        # written. BufferedReader.read(n) combines short reads until n or EOF.
        sequence = 0
        try:
            with BufferedReader(self._process.stdout) as payload:
                while not self._stop.is_set():
                    unit = _read_framed_packet(self._packet_metadata, payload, sequence, self.fps)
                    self._consume_access_unit(unit)
                    sequence += 1
        except (OSError, FFmpegBackendError, ValueError) as exc:
            if not self._stop.is_set():
                message = str(exc) if isinstance(exc, FFmpegBackendError) else "persistent FFmpeg output failed"
                self._set_failure(message)

    def _consume_access_unit(self, unit: bytes) -> None:
        if self._closed or self._stop.is_set():
            return
        nals = _annex_b_units(unit)
        frame_types = {kind for kind, _ in nals}
        if not frame_types.intersection({1, 5}) or sum(kind == 9 for kind, _ in nals) != 1:
            raise FFmpegBackendError("encoder packet is not one Annex-B picture")
        is_idr = 5 in frame_types
        config_types = frame_types.intersection({7, 8})
        old_config = self._config
        if config_types:
            if config_types != {7, 8}:
                self._config_parts.clear()
                self._config = b""
            else:
                self._config_parts = {kind: nal for kind, nal in nals if kind in (7, 8)}
                self._config = self._config_parts[7] + self._config_parts[8]
        if self._config != old_config:
            with self._output_lock:
                self._decoder_ready = False
                self._clear_output_locked()
        with self._pending_lock:
            if not self._pending:
                raise FFmpegBackendError("encoder emitted a frame without source metadata")
            source = self._pending.popleft()
        self._in_flight.release()
        if not self._config:
            if is_idr:
                raise FFmpegBackendError("encoder IDR is missing SPS/PPS configuration")
            return
        payload = b"".join(nal for kind, nal in nals if kind not in (7, 8))
        if not payload or len(payload) > MAX_AU_BYTES or len(self._config) > MAX_CONFIG_BYTES:
            raise FFmpegBackendError("persistent encoder access unit exceeds bounds")
        output = _EncodedOutput(source.sequence, source.captured_at_ns, source.epoch,
                                "idr" if is_idr else "p", self._config, payload,
                                self._completion_clock() if self._completion_clock is not None else None)
        self.frames_encoded += 1
        self._offer_output(output)

    def _offer_output(self, output: _EncodedOutput) -> None:
        if self._closed or self._stop.is_set():
            return
        self._last_output_at = time.monotonic()
        is_idr = output.kind == "idr"
        with self._output_lock:
            if self._closed or self._stop.is_set():
                return
            if not self._decoder_ready and not is_idr:
                return
            if self._output.full():
                self._clear_output_locked()
                self.output_overflows += 1
                self._decoder_ready = False
                if not is_idr:
                    return
            if is_idr:
                self._decoder_ready = True
            self._output.put_nowait(output)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop.set()
        process = self._process
        if process is None:
            self._reaped.set()
        else:
            # Termination is non-blocking; pipe closure, wait and worker joins
            # belong to a reaper so one slow encoder cannot stall other feeds.
            if process.poll() is None:
                try:
                    process.terminate()
                except OSError:
                    pass
            self._reaper = threading.Thread(target=self._reap_process, name="comma-h264-reaper", daemon=True)
            self._reaper.start()
        with self._output_lock:
            self._decoder_ready = False
            self._clear_output_locked()
        while True:
            try:
                self._input.get_nowait()
            except queue.Empty:
                break

    @property
    def reaped(self) -> bool:
        return (self._reaped.is_set()
                and (self._process is None or self._process.poll() is not None)
                and not any(thread.is_alive() for thread in self._threads))

    def _reap_process(self) -> None:
        process = self._process
        try:
            if process is not None:
                try:
                    process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    try:
                        process.kill()
                    except OSError:
                        pass
                    try:
                        process.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        return
                for stream in (process.stdin, process.stdout, self._packet_metadata):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
            for thread in self._threads:
                if thread is not threading.current_thread():
                    thread.join(timeout=0.25)
        finally:
            self._reaped.set()

    def _clear_output_locked(self) -> None:
        while True:
            try:
                self._output.get_nowait()
            except queue.Empty:
                return
