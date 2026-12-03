"""Explicit, bounded FFmpeg H.264 encoder helpers for the real-source runner.

Importing this module never launches FFmpeg. The production path supports only
``h264_v4l2m2m``; ``libx264`` is accepted only when the caller explicitly opts
into a synthetic test path.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import subprocess
from typing import Iterable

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


def probe_backend(
    *,
    ffmpeg: str = "ffmpeg",
    encoder: str = PRODUCT_ENCODER,
    synthetic_test: bool = False,
    run_synthetic_frame: bool = False,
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
    result = BackendProbe(ffmpeg, encoder, True, names)
    if run_synthetic_frame:
        frame = bytes((0, 0, 0, 255)) * (64 * 64)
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
    fps: int = 1,
) -> list[str]:
    """Build a one-frame raw-RGBA to Annex-B command without shell parsing."""
    _validate_encoder(encoder, synthetic_test)
    if not (1 <= width <= MAX_WIDTH and 1 <= height <= MAX_HEIGHT):
        raise ValueError("frame dimensions exceed supported bounds")
    if width % 2 or height % 2:
        raise ValueError("H.264 yuv420p dimensions must be even")
    if not 1 <= fps <= 60:
        raise ValueError("FPS must be between 1 and 60")
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "rawvideo",
        "-pixel_format", "rgba", "-video_size", f"{width}x{height}",
        "-framerate", str(fps), "-i", "pipe:0", "-frames:v", "1", "-an",
        "-vf", "format=yuv420p", "-c:v", encoder, "-g", "1", "-keyint_min", "1",
    ]
    if encoder == SYNTHETIC_ENCODER:
        command += ["-profile:v", "baseline", "-level:v", "3.1",
                    "-x264-params", "repeat-headers=1:keyint=1:min-keyint=1:scenecut=0"]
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
