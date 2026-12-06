from __future__ import annotations

from io import BytesIO
import zlib

import subprocess
import sys
import shutil
import time
import unittest
from unittest.mock import patch

from comma.media_ipc_v3 import EncodedEnvelope
from zoompilot.ffmpeg_backend import (
    FFmpegBackendError,
    PersistentH264Session,
    SYNTHETIC_ENCODER,
    _EncodedOutput,
    _read_framed_packet,
    encode_rgba_record,
    list_encoders,
    list_bitstream_filters,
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
            self.assertEqual(parse_encoder_listing(" V..... libx264\n"), frozenset({SYNTHETIC_ENCODER}))
            run.assert_not_called()

    def test_list_encoders_uses_bounded_no_shell_command(self) -> None:
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                ["ffmpeg"], 0, stdout=ffmpeg_listing(SYNTHETIC_ENCODER), stderr=b""
            )
            self.assertEqual(list_encoders("/usr/bin/ffmpeg", 1.0), frozenset({SYNTHETIC_ENCODER}))
            args, kwargs = run.call_args
            self.assertEqual(args[0], ["/usr/bin/ffmpeg", "-hide_banner", "-encoders"])
            self.assertNotIn("shell", kwargs)
            self.assertEqual(kwargs["timeout"], 1.0)

    def test_probe_requires_explicit_synthetic_mode_and_available_encoder(self) -> None:
        with self.assertRaisesRegex(FFmpegBackendError, "explicit synthetic test"):
            probe_backend(encoder=SYNTHETIC_ENCODER)
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["ffmpeg"], 0, stdout=ffmpeg_listing(SYNTHETIC_ENCODER), stderr=b"")
            result = probe_backend(ffmpeg="ffmpeg", encoder=SYNTHETIC_ENCODER, synthetic_test=True)
            self.assertTrue(result.available)
            self.assertFalse(result.synthetic_frame_ok)

    def test_missing_synthetic_encoder_fails_cleanly(self) -> None:
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["ffmpeg"], 0, stdout=ffmpeg_listing("other"), stderr=b"")
            with self.assertRaisesRegex(FFmpegBackendError, "unavailable"):
                probe_backend(encoder=SYNTHETIC_ENCODER, synthetic_test=True)

    def test_probe_timeout_is_bounded(self) -> None:
        with patch("zoompilot.ffmpeg_backend.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 1)):
            with self.assertRaisesRegex(FFmpegBackendError, "timed out"):
                list_encoders(timeout_seconds=1)

    def test_persistent_probe_requires_aud_filter(self) -> None:
        with patch("zoompilot.ffmpeg_backend.list_encoders", return_value=frozenset({SYNTHETIC_ENCODER})), \
                patch("zoompilot.ffmpeg_backend.list_bitstream_filters", return_value=frozenset()):
            with self.assertRaisesRegex(FFmpegBackendError, "AUD filters"):
                probe_backend(encoder=SYNTHETIC_ENCODER, synthetic_test=True, persistent=True)
        self.assertIn("h264_metadata", list_bitstream_filters())

    def test_framed_packet_rejects_missing_bytes_corruption_and_wrong_order(self):
        header = b"#tb 0: 1/5\n"
        data = b"h264"
        row = f"0,0,0,1,{len(data)},{zlib.adler32(data, 0):#x}\n".encode()
        self.assertEqual(_read_framed_packet(BytesIO(header + row), BytesIO(data), 0, 5), data)
        for metadata, body in ((header + row, b"h263"), (header + row, b"h26"),
                               (header + row.replace(b",0,0,", b",1,0,"), data),
                               (header + row.replace(b",4,", b",2000000,"), data),
                               (header.replace(b"1/5", b"1/20") + row, data),
                               (header + b"x" * 1025, data)):
            with self.subTest(metadata=metadata[:48]):
                with self.assertRaises(FFmpegBackendError):
                    _read_framed_packet(BytesIO(metadata), BytesIO(body), 0, 5)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg must be installed")
    def test_five_fps_delivers_every_picture_before_next_submission(self):
        session = PersistentH264Session(width=64, height=64, fps=5,
                                        encoder=SYNTHETIC_ENCODER, synthetic_test=True)
        outputs = []
        try:
            session.start()
            pid = session.pid
            for seq in range(1, 9):
                captured = time.monotonic_ns()
                rgba = bytes((seq * 24, 15, 80, 255)) * (64 * 64)
                session.submit(rgba, sequence=seq, captured_at_ns=captured, epoch="serial-5fps")
                deadline = time.monotonic() + 1.0
                output = None
                while output is None and time.monotonic() < deadline:
                    output = session.read_latest()
                    if output is None:
                        time.sleep(0.005)
                self.assertIsNotNone(output, f"picture {seq} was held until a later input")
                self.assertEqual((output.sequence, output.captured_at_ns, session.pid), (seq, captured, pid))
                outputs.append(output)
        finally:
            session.close()
            self.assertTrue(session._reaped.wait(2))
        self.assertEqual([o.kind for o in outputs], ["idr", "p", "p", "p", "p", "idr", "p", "p"])
        annexb = b"".join((o.config if o.kind == "idr" else b"") + o.payload for o in outputs)
        pixels = subprocess.run(
            ["ffmpeg", "-v", "error", "-f", "h264", "-i", "pipe:0", "-f", "rawvideo",
             "-pix_fmt", "rgb24", "pipe:1"],
            input=annexb, capture_output=True, check=True, timeout=5).stdout
        size = 64 * 64 * 3
        self.assertEqual(len(pixels), len(outputs) * size)
        self.assertGreater(pixels[-size], pixels[0] + 100)

    def test_persistent_session_encodes_idr_and_interframes_in_one_process(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            self.skipTest("FFmpeg unavailable; Linux host acceptance installs it")
        try:
            probe_backend(ffmpeg=ffmpeg, encoder=SYNTHETIC_ENCODER,
                          synthetic_test=True, persistent=True)
        except FFmpegBackendError as error:
            self.skipTest(f"local FFmpeg lacks required synthetic persistent capability: {error}")
        session = PersistentH264Session(width=64, height=64, fps=20,
                                        encoder=SYNTHETIC_ENCODER,
                                        ffmpeg=ffmpeg, synthetic_test=True)
        session.start()
        pid = session.pid
        observed = []
        try:
            for sequence in range(1, 25):
                channel = sequence % 220
                frame = bytes((channel, 80, 160, 255)) * (64 * 64)
                captured = time.monotonic_ns()
                self.assertTrue(session.submit(frame, sequence=sequence, captured_at_ns=captured,
                                               epoch="continuous-ui"))
                # This test verifies one continuous decodable reference chain.
                # Waiting for each result avoids accidentally exercising the
                # depth-one overflow policy when the test process is descheduled.
                deadline = time.monotonic() + 1.0
                output = None
                while output is None and time.monotonic() < deadline:
                    output = session.read_latest()
                    if output is None:
                        time.sleep(0.005)
                self.assertIsNotNone(output, f"encoder did not deliver frame {sequence}")
                self.assertEqual((output.sequence, output.captured_at_ns), (sequence, captured))
                self.assertEqual(session.pid, pid, "all frames must share one persistent encoder process")
                observed.append(output)
            self.assertIsNotNone(pid)
            self.assertEqual(session.frames_encoded, 24)
            self.assertEqual(session.output_overflows, 0)
            self.assertTrue(any(item.kind == "idr" for item in observed))
            self.assertTrue(any(item.kind == "p" for item in observed))
            self.assertTrue(all(item.epoch == "continuous-ui" and item.config for item in observed))
            bitstream = b"".join((item.config if item.kind == "idr" else b"") + item.payload
                                 for item in observed)
            decoded = subprocess.run(
                [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "h264", "-i", "pipe:0",
                 "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                input=bitstream, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                check=False, timeout=5,
            )
            self.assertEqual(decoded.returncode, 0, decoded.stderr.decode(errors="replace"))
            decoded_frame_bytes = 64 * 64 * 3
            self.assertEqual(len(decoded.stdout), 24 * decoded_frame_bytes)
            first_pixels = {decoded.stdout[index:index + 3] for index in range(0, len(decoded.stdout), decoded_frame_bytes)}
            self.assertGreater(len(first_pixels), 1, "decoded synthetic frames should retain changing source pixels")
            with self.assertRaisesRegex(FFmpegBackendError, "epoch changed"):
                session.submit(bytes(64 * 64 * 4), sequence=25,
                               captured_at_ns=time.monotonic_ns(), epoch="new-ui-session")
        finally:
            session.close()
        self.assertTrue(session._reaped.wait(2.0), "asynchronous close must reap the FFmpeg process")
        self.assertIsNotNone(session._process.poll(), "close must reap the FFmpeg process")

    def test_bounded_output_overflow_recovers_only_at_a_new_idr(self) -> None:
        session = PersistentH264Session(width=64, height=64, fps=20,
                                        encoder=SYNTHETIC_ENCODER, synthetic_test=True)
        def output(sequence, kind):
            return _EncodedOutput(sequence, sequence + 100, "epoch", kind, b"cfg", b"au")

        session._offer_output(output(1, "idr"))
        session._offer_output(output(2, "p"))
        self.assertIsNone(session.read_latest(), "overflow must clear the queued decoder chain")
        session._offer_output(output(3, "p"))
        self.assertIsNone(session.read_latest(), "dependent frames stay blocked before IDR")
        session._offer_output(output(4, "idr"))
        recovered = session.read_latest()
        self.assertIsNotNone(recovered)
        self.assertEqual((recovered.sequence, recovered.kind), (4, "idr"))
        session._offer_output(output(5, "p"))
        self.assertEqual(session.read_latest().sequence, 5)
        self.assertEqual(session.output_overflows, 1)
        session.close()
        session._offer_output(output(6, "idr"))
        self.assertIsNone(session.read_latest(), "late encoder output after close must be discarded")

    def test_hung_child_reap_returns_without_waiting_in_caller(self) -> None:
        session = PersistentH264Session(width=64, height=64, fps=20,
                                        encoder=SYNTHETIC_ENCODER, synthetic_test=True)
        child = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); print('ready'); time.sleep(10)"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )
        try:
            self.assertEqual(child.stdout.readline(), b"ready\n")
            session._process = child
            start = time.monotonic()
            session.close()
            self.assertLess(time.monotonic() - start, 0.2)
            self.assertFalse(session.reaped, "ignored SIGTERM must keep the process slot occupied")
            self.assertTrue(session._reaped.wait(2.0))
            self.assertTrue(session.reaped)
            self.assertEqual(child.returncode, -9)
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=2)
            child.stdin.close()
            child.stdout.close()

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
            make_ffmpeg_command(width=63, height=64, encoder=SYNTHETIC_ENCODER, synthetic_test=True)
        with self.assertRaises(ValueError):
            encode_rgba_record(b"x", width=64, height=64, sequence=1, captured_at_ns=1, epoch="e",
                               encoder=SYNTHETIC_ENCODER, synthetic_test=True)
        raw = bytes(64 * 64 * 4)
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(
                ["ffmpeg"], 0, stdout=b"x" * (1024 * 1024 + 64 * 1024 + 1), stderr=b""
            )
            with self.assertRaisesRegex(FFmpegBackendError, "exceeds bound"):
                encode_rgba_record(raw, width=64, height=64, sequence=1, captured_at_ns=1, epoch="e",
                                   encoder=SYNTHETIC_ENCODER, synthetic_test=True)

    def test_encoder_failure_and_timeout_are_reported(self) -> None:
        raw = bytes(64 * 64 * 4)
        with patch("zoompilot.ffmpeg_backend.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess(["ffmpeg"], 1, stdout=b"", stderr=b"private details")
            with self.assertRaisesRegex(FFmpegBackendError, "encode failed"):
                encode_rgba_record(raw, width=64, height=64, sequence=1, captured_at_ns=1, epoch="e",
                                   encoder=SYNTHETIC_ENCODER, synthetic_test=True)
        with patch("zoompilot.ffmpeg_backend.subprocess.run", side_effect=subprocess.TimeoutExpired("ffmpeg", 2)):
            with self.assertRaisesRegex(FFmpegBackendError, "timed out"):
                encode_rgba_record(raw, width=64, height=64, sequence=1, captured_at_ns=1, epoch="e",
                                   encoder=SYNTHETIC_ENCODER, synthetic_test=True)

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
