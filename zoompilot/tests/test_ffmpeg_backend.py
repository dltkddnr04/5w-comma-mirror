from __future__ import annotations

import subprocess
import unittest
from unittest.mock import patch

from comma.media_ipc_v3 import EncodedEnvelope
from zoompilot.ffmpeg_backend import (
    FFmpegBackendError,
    PRODUCT_ENCODER,
    SYNTHETIC_ENCODER,
    encode_rgba_record,
    list_encoders,
    make_ffmpeg_command,
    parse_encoder_listing,
    probe_backend,
    run_synthetic_probe,
)


def ffmpeg_listing(*names: str) -> bytes:
    return "Encoders:\n V..... " + "\n V..... ".join(names) + "\n" if names else b"Encoders:\n"


def annnexb_idr() -> bytes:
    nals = (b"\x67\x42\x00\x1e", b"\x68\xce\x06\xe2", b"\x06\x05", b"\x65\x88\x84")
    return b"".join(b"\x00\x00\x00\x01" + nal for nal in nals)


class FFmpegBackendTests(unittest.TestCase):
    def test_imported_functions_do_not_launch_ffmpeg(self) -> None:
        with patch("subprocess.run") as run:
            self.assertEqual(parse_encoder_listing(" V..... h264_v4l2m2m\n"), frozenset({PRODUCT_ENCODER}))
            run.assert_not_called()

    def test_list_encoders_uses_bounded_no_shell_command(self) -> None:
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                ["ffmpeg"], 0, stdout=ffmpeg_listing(PRODUCT_ENCODER), stderr=b""
            )
            self.assertEqual(list_encoders("/usr/bin/ffmpeg", 1.0), frozenset({PRODUCT_ENCODER}))
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["/usr/bin/ffmpeg", "-hide_banner", "-encoders"])
            self.assertNotIn("shell", kwargs)
            self.assertEqual(kwargs["timeout"], 1.0)

    def test_probe_requires_explicit_product_encoder_and_availability(self) -> None:
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["ffmpeg"], 0, stdout=ffmpeg_listing(PRODUCT_ENCODER), stderr=b"")
            result = probe_backend(ffmpeg="ffmpeg", encoder=PRODUCT_ENCODER)
            self.assertTrue(result.available)
            self.assertFalse(result.synthetic_frame_ok)
        with self.assertRaisesRegex(FFmpegBackendError, "explicit synthetic test"):
            probe_backend(encoder=SYNTHETIC_ENCODER)

    def test_missing_v4l2_encoder_fails_cleanly(self) -> None:
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["ffmpeg"], 0, stdout=ffmpeg_listing("libx264"), stderr=b"")
            with self.assertRaisesRegex(FFmpegBackendError, "unavailable"):
                probe_backend(encoder=PRODUCT_ENCODER)

    def test_probe_timeout_is_bounded(self) -> None:
        with patch("zoompilot.ffmpeg_backend.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 1)):
            with self.assertRaisesRegex(FFmpegBackendError, "timed out"):
                list_encoders(timeout_seconds=1)

    def test_libx264_command_requires_explicit_test_flag(self) -> None:
        with self.assertRaises(FFmpegBackendError):
            make_ffmpeg_command(width=64, height=64, encoder=SYNTHETIC_ENCODER)
        command = make_ffmpeg_command(
            width=64, height=64, encoder=SYNTHETIC_ENCODER, synthetic_test=True
        )
        self.assertIn("libx264", command)
        self.assertIn("repeat-headers=1:keyint=1:min-keyint=1:scenecut=0", command)
        self.assertNotIn("v4l2", command)

    def test_one_frame_encode_becomes_cmip_idr_with_separate_config(self) -> None:
        raw = bytes((0, 0, 0, 255)) * (64 * 64)
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                ["ffmpeg"], 0, stdout=annnexb_idr(), stderr=b""
            )
            record = encode_rgba_record(
                raw, width=64, height=64, sequence=7, captured_at_ns=1234,
                epoch="source-epoch", encoder=SYNTHETIC_ENCODER, synthetic_test=True,
            )
        envelope = EncodedEnvelope.decode(record)
        self.assertEqual(envelope.feed_id, "ui")
        self.assertEqual(envelope.kind, "idr")
        self.assertEqual(envelope.sequence, 7)
        self.assertEqual(envelope.captured_at_ns, 1234)
        self.assertEqual(envelope.clock_domain, "monotonic_ns")
        self.assertIn(b"\x67", envelope.config)
        self.assertIn(b"\x68", envelope.config)
        self.assertIn(b"\x65", envelope.payload)
        self.assertNotIn(b"\x67", envelope.payload)
        run.assert_called_once()

    def test_missing_sps_pps_or_idr_fails_cleanly(self) -> None:
        raw = bytes(64 * 64 * 4)
        no_config = b"\x00\x00\x00\x01\x65\x88"
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["ffmpeg"], 0, stdout=no_config, stderr=b"")
            with self.assertRaisesRegex(FFmpegBackendError, "SPS or PPS"):
                encode_rgba_record(raw, width=64, height=64, sequence=1, captured_at_ns=1, epoch="e", synthetic_test=True, encoder=SYNTHETIC_ENCODER)
        no_idr = b"\x00\x00\x00\x01\x67\x42\x00\x1e\x00\x00\x00\x01\x68\xce\x06\xe2\x00\x00\x00\x01\x41\x11"
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["ffmpeg"], 0, stdout=no_idr, stderr=b"")
            with self.assertRaisesRegex(FFmpegBackendError, "IDR"):
                encode_rgba_record(raw, width=64, height=64, sequence=1, captured_at_ns=1, epoch="e", synthetic_test=True, encoder=SYNTHETIC_ENCODER)

    def test_bad_dimensions_input_and_output_bounds_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            make_ffmpeg_command(width=63, height=64, encoder=PRODUCT_ENCODER)
        with self.assertRaises(ValueError):
            encode_rgba_record(b"x", width=64, height=64, sequence=1, captured_at_ns=1, epoch="e")
        raw = bytes(64 * 64 * 4)
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                ["ffmpeg"], 0, stdout=b"x" * (1024 * 1024 + 64 * 1024 + 1), stderr=b""
            )
            with self.assertRaisesRegex(FFmpegBackendError, "exceeds bound"):
                encode_rgba_record(raw, width=64, height=64, sequence=1, captured_at_ns=1, epoch="e")

    def test_encoder_failure_and_timeout_are_reported(self) -> None:
        raw = bytes(64 * 64 * 4)
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["ffmpeg"], 1, stdout=b"", stderr=b"private details")
            with self.assertRaisesRegex(FFmpegBackendError, "encode failed"):
                encode_rgba_record(raw, width=64, height=64, sequence=1, captured_at_ns=1, epoch="e")
        with patch("zoompilot.ffmpeg_backend.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 2)):
            with self.assertRaisesRegex(FFmpegBackendError, "timed out"):
                encode_rgba_record(raw, width=64, height=64, sequence=1, captured_at_ns=1, epoch="e")

    def test_synthetic_probe_is_explicit_and_uses_no_input_device(self) -> None:
        with self.assertRaises(FFmpegBackendError):
            run_synthetic_probe(encoder=SYNTHETIC_ENCODER)
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["ffmpeg"], 0, stdout=annnexb_idr(), stderr=b"")
            record = run_synthetic_probe(encoder=SYNTHETIC_ENCODER, synthetic_test=True)
        self.assertEqual(EncodedEnvelope.decode(record).epoch, "ffmpeg-probe")
        command = run.call_args.args[0]
        self.assertIn("pipe:0", command)
        self.assertNotIn("/dev/video0", command)


if __name__ == "__main__":
    unittest.main()
