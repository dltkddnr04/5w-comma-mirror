import io
import platform
import struct
import tempfile
import threading
import time
from pathlib import Path
from unittest import TestCase, mock

from comma.media_contract import PRIMARY, SECONDARY, ClockDomain
from zoompilot.feed_coordinator import MediaInput, RawLayout, SourceFormat
from zoompilot.feed_dispatcher import FeedDispatcher, _parse_args, secondary_size
from zoompilot.h264_profile import matches_negotiated_profile
from zoompilot.h264_profile import LEVEL_31, LEVEL_32
from zoompilot.native_v4l2_backend import (
    NativeEncodedOutput, NativeV4L2Error, NativeV4L2Session, PRODUCT_DEVICE, _INPUT_HEADER, _OUTPUT_HEADER,
    _CONTROL_ACK, _CONTROL_REQUEST, _BitrateAck, _InputFrame, _decode_output,
    _encode_bitrate_request, _encode_input, _sps_profile_level, target_bitrate_bps,
    validate_helper_runtime, MIN_BITRATE_BPS, MAX_BITRATE_BPS,
)


SPS = b"\x00\x00\x00\x01\x67\x42\xe0\x1f\x01"
PPS = b"\x00\x00\x00\x01\x68\xce"
CONFIG = SPS + PPS
CONFIG_32 = b"\x00\x00\x00\x01\x67\x42\xe0\x20\x01\x00\x00\x00\x01\x68\xce"
IDR = b"\x00\x00\x00\x01\x65\x88\x84"
PFRAME = b"\x00\x00\x00\x01\x41\x9a\x20"


def cmro(kind, *, width=320, height=240, sequence=7, captured=1234567000,
         epoch=b"fixture-epoch", config=b"", payload=b""):
    header = _OUTPUT_HEADER.pack(b"CMRO", 1, kind, 0, 0, width, height,
                                 sequence, captured, len(epoch), len(config), len(payload))
    body = header + epoch + config + payload
    return len(body).to_bytes(4, "big") + body


class NativeProtocolTests(TestCase):
    def _session(self, process=None):
        session = NativeV4L2Session(
            helper="/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper",
            feed_id="wide", profile=PRIMARY, input_format="nv12", width=320, height=240,
            stride=320, uv_offset=320 * 240,
            bitrate_bps=target_bitrate_bps(320, 240, PRIMARY.fps),
        )
        session._process = process
        session._started = True
        session._config = CONFIG
        return session

    def test_secondary_profile_matches_documented_camera_scale(self):
        self.assertEqual(secondary_size(1344, 760), (448, 254))
        width, height = secondary_size(320, 240)
        self.assertEqual((width % 2, height % 2), (0, 0))
        self.assertLess(abs(width / height - 320 / 240), 0.02)

    def test_native_session_selects_only_supported_output_level(self):
        session = NativeV4L2Session(
            helper="/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper",
            feed_id="wide", profile=PRIMARY, input_format="nv12", width=1344, height=760,
            stride=1344, uv_offset=1344 * 760,
            bitrate_bps=target_bitrate_bps(1344, 760, PRIMARY.fps),
        )
        self.assertEqual(session.expected_profile_level, LEVEL_32)
        smaller = self._session()
        self.assertEqual(smaller.expected_profile_level, LEVEL_31)
        with self.assertRaisesRegex(ValueError, "output mode"):
            NativeV4L2Session(
                helper="/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper",
                feed_id="wide", profile=PRIMARY, input_format="nv12", width=1920, height=720,
                stride=1920, uv_offset=1920 * 720,
                bitrate_bps=target_bitrate_bps(1920, 720, PRIMARY.fps),
            )

    def test_config_decoder_requires_the_mode_specific_actual_sps_level(self):
        event = _decode_output(io.BytesIO(cmro(0, width=1344, height=760, config=CONFIG_32)), (1344, 760),
                                expected_profile_level=LEVEL_32)
        self.assertEqual(_sps_profile_level(event.config), (0x42, 0xE0, 0x20))
        with self.assertRaisesRegex(NativeV4L2Error, "invalid or incompatible"):
            _decode_output(io.BytesIO(cmro(0, width=1344, height=760, config=CONFIG_32)), (1344, 760))

    def test_native_bitrate_is_explicit_bounded_and_profile_derived(self):
        self.assertEqual(target_bitrate_bps(1344, 760, 20), 2_042_880)
        self.assertEqual(target_bitrate_bps(448, 254, 5), MIN_BITRATE_BPS)
        self.assertEqual(target_bitrate_bps(3840, 2160, 20), 16_588_800)
        for args in ((0, 240, 20), (536, 241, 20), (536, 240, 10)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                target_bitrate_bps(*args)

    def test_native_helper_receives_required_bitrate_without_implicit_default(self):
        profile_bitrate = target_bitrate_bps(320, 240, PRIMARY.fps)

        class FakeProcess:
            pid = 42
            stdin = io.BytesIO()
            stdout = io.BytesIO()

            def poll(self):
                return 0

        process = FakeProcess()
        session = NativeV4L2Session(
            helper="/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper",
            feed_id="ui", profile=PRIMARY, input_format="rgba", width=320, height=240,
            stride=1280, uv_offset=0, bitrate_bps=profile_bitrate,
            popen_factory=mock.Mock(return_value=process),
        )
        with mock.patch("zoompilot.native_v4l2_backend.validate_helper_runtime",
                        return_value=Path(session.helper)), \
                mock.patch("zoompilot.native_v4l2_backend.threading.Thread.start"):
            session.start()
        command = session._popen.call_args.args[0]
        self.assertEqual(command[command.index("--bitrate") + 1], str(profile_bitrate))
        # The mocked process has no OS resources or worker threads to reap.
        session._closed = True

        for value in (None, 0, MIN_BITRATE_BPS - 1, MAX_BITRATE_BPS + 1):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "bitrate"):
                NativeV4L2Session(
                    helper="/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper",
                    feed_id="ui", profile=PRIMARY, input_format="rgba", width=320, height=240,
                    stride=1280, uv_offset=0, bitrate_bps=value,
                )

    def test_cmri_preserves_padded_nv12_stride_uv_offset_and_clock_metadata(self):
        raw = bytes(range(40))
        frame = _InputFrame(raw, "nv12", 4, 2, 8, 24, 9, 1234567890123, "road-epoch")
        record = _encode_input(frame, PRIMARY)
        self.assertEqual(len(record[:_INPUT_HEADER.size]), 46)
        values = _INPUT_HEADER.unpack(record[:_INPUT_HEADER.size])
        self.assertEqual(values, (b"CMRI", 1, 2, 0, 0, 4, 2, 8, 24, 9,
                                  1234567890123, len(b"road-epoch"), 32))
        self.assertEqual(record[_INPUT_HEADER.size:], b"road-epoch" + raw[:32])

    def test_cmri_rgba_contract_and_malformed_nv12_rejected(self):
        rgba = _InputFrame(bytes(4 * 2 * 2), "rgba", 2, 2, 8, 0, 1, 1000, "ui")
        self.assertEqual(_INPUT_HEADER.unpack(_encode_input(rgba, PRIMARY)[:46])[2:5], (1, 0, 0))
        bad = _InputFrame(bytes(20), "nv12", 4, 2, 8, 16, 1, 1000, "wide")
        with self.assertRaisesRegex(ValueError, "NV12 planes"):
            _encode_input(bad, SECONDARY)

    def test_cmro_reads_config_then_real_idr_and_p_frame_with_exact_source_metadata(self):
        config = _decode_output(io.BytesIO(cmro(0, config=CONFIG)), (320, 240))
        self.assertEqual(config.kind, "config")
        self.assertEqual(config.config, CONFIG)
        self.assertTrue(matches_negotiated_profile(config.config))
        idr = _decode_output(io.BytesIO(cmro(1, payload=IDR)), (320, 240))
        self.assertEqual((idr.kind, idr.sequence, idr.captured_at_ns, idr.epoch),
                         ("idr", 7, 1234567000, "fixture-epoch"))
        p = _decode_output(io.BytesIO(cmro(2, payload=PFRAME)), (320, 240))
        self.assertEqual(p.kind, "p")
        self.assertEqual(_sps_profile_level(config.config), (0x42, 0xE0, 0x1F))

    def test_cmra_ack_is_bounded_and_request_framing_is_fixed(self):
        request = _encode_bitrate_request(9, 450_000)
        self.assertEqual(len(request), _CONTROL_REQUEST.size)
        self.assertEqual(_CONTROL_REQUEST.unpack(request), (b"CMRC", 1, 1, 0, 9, 450_000))
        body = _CONTROL_ACK.pack(b"CMRA", 1, 1, 0, 9, 450_000, 450_000)
        ack = _decode_output(io.BytesIO(len(body).to_bytes(4, "big") + body), (320, 240))
        self.assertEqual(ack, _BitrateAck(9, True, 450_000, 450_000))
        malformed = _CONTROL_ACK.pack(b"CMRA", 1, 1, 0, 9, 450_000, MAX_BITRATE_BPS + 1)
        with self.assertRaisesRegex(NativeV4L2Error, "malformed"):
            _decode_output(io.BytesIO(len(malformed).to_bytes(4, "big") + malformed), (320, 240))
        for value in (95_999, 20_000_001):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _encode_bitrate_request(1, value)

    def test_active_bitrate_update_round_trip_and_rejection_preserve_previous_rate(self):
        class PipeReader:
            def __init__(self):
                self.condition = threading.Condition()
                self.data = bytearray()
                self.closed = False

            def feed(self, data):
                with self.condition:
                    self.data.extend(data)
                    self.condition.notify_all()

            def read(self, size):
                with self.condition:
                    self.condition.wait_for(lambda: self.data or self.closed, timeout=1.0)
                    if not self.data:
                        return b""
                    result = bytes(self.data[:size])
                    del self.data[:size]
                    return result

            def close(self):
                with self.condition:
                    self.closed = True
                    self.condition.notify_all()

        class FakeProcess:
            pid = 77

            def __init__(self, mode="normal"):
                self.returncode = None
                self.stdout = PipeReader()
                self.stdin = self
                self.request_ids = []
                self.mode = mode

            def poll(self):
                return self.returncode

            def write(self, data):
                raw = bytes(data)
                magic = raw[:4]
                if magic == b"CMRC":
                    fields = _CONTROL_REQUEST.unpack(raw)
                    _, version, op, reserved, request_id, requested = fields
                    self.request_ids.append(request_id)
                    if self.mode == "timeout":
                        return len(raw)
                    accepted = requested != 600_000
                    actual = requested if accepted else session.bitrate_bps
                    if self.mode == "wrong-id":
                        request_id += 1
                    body = _CONTROL_ACK.pack(b"CMRA", version, int(accepted), reserved,
                                             request_id, requested, actual)
                    self.stdout.feed(len(body).to_bytes(4, "big") + body)
                return len(raw)

            def terminate(self):
                self.returncode = 0
                self.stdout.close()

            def close(self):
                self.terminate()

            def kill(self):
                self.terminate()

            def wait(self, timeout=None):
                return self.returncode or 0

        process = FakeProcess()
        session = self._session(process)
        process.stdout.feed(cmro(0, config=CONFIG))
        session._expected[7] = (1234567000, "fixture-epoch")
        session._threads = [threading.Thread(target=session._write_loop, daemon=True),
                            threading.Thread(target=session._read_loop, daemon=True)]
        for worker in session._threads:
            worker.start()
        self.assertEqual(session.set_bitrate(500_000), 500_000)
        self.assertEqual(session.bitrate_bps, 500_000)
        self.assertEqual(session.output_profile_level, (0x42, 0xE0, 0x1F))
        with self.assertRaisesRegex(NativeV4L2Error, "prior rate restored"):
            session.set_bitrate(600_000)
        self.assertEqual(session.bitrate_bps, 500_000)
        self.assertEqual(process.request_ids, [1, 2])
        session.close()
        self.assertTrue(session._reaped.wait(1.5))

        for mode in ("wrong-id", "timeout"):
            with self.subTest(mode=mode):
                process = FakeProcess(mode)
                failed = self._session(process)
                failed._threads = [threading.Thread(target=failed._write_loop, daemon=True),
                                   threading.Thread(target=failed._read_loop, daemon=True)]
                for worker in failed._threads:
                    worker.start()
                with self.assertRaisesRegex(NativeV4L2Error, "mismatch|unsolicited|timed out"):
                    failed.set_bitrate(500_000, timeout=0.1)
                self.assertIsNotNone(failed._failure)
                self.assertIsNone(failed._pending_bitrate)
                self.assertEqual(failed.bitrate_bps, target_bitrate_bps(320, 240, PRIMARY.fps))
                failed.close()
                self.assertTrue(failed._reaped.wait(1.5))

    def test_sps_profile_level_is_taken_from_annex_b_and_rejects_missing_sps(self):
        self.assertEqual(_sps_profile_level(CONFIG), (0x42, 0xE0, 0x1F))
        with self.assertRaisesRegex(NativeV4L2Error, "unavailable"):
            _sps_profile_level(PPS)

    def test_cmro_rejects_wrong_profile_dimensions_and_framing(self):
        high = b"\x00\x00\x00\x01\x67\x64\x00\x1f\x01" + PPS
        with self.assertRaisesRegex(NativeV4L2Error, "codec config"):
            _decode_output(io.BytesIO(cmro(0, config=high)), (320, 240))
        with self.assertRaisesRegex(NativeV4L2Error, "dimensions"):
            _decode_output(io.BytesIO(cmro(1, width=640, payload=IDR)), (320, 240))
        with self.assertRaisesRegex(NativeV4L2Error, "does not contain an IDR"):
            _decode_output(io.BytesIO(cmro(1, payload=PFRAME)), (320, 240))
        with self.assertRaisesRegex(NativeV4L2Error, "record size"):
            _decode_output(io.BytesIO((0xffffffff).to_bytes(4, "big")), (320, 240))

    def test_pli_clears_queued_frames_and_gates_concurrent_p_until_idr(self):
        class Process:
            def __init__(self):
                self.signals = []

            def poll(self):
                return None

            def send_signal(self, value):
                self.signals.append(value)

        process = Process()
        session = self._session(process)
        old_p = NativeEncodedOutput(3, 3_000, "epoch", "p", b"", PFRAME)
        recovery_p = NativeEncodedOutput(4, 4_000, "epoch", "p", b"", PFRAME)
        recovery_idr = NativeEncodedOutput(5, 5_000, "epoch", "idr", b"", IDR)
        session._decoder_ready = True
        session._output.put_nowait(old_p)

        session.request_keyframe()
        self.assertEqual(process.signals, [__import__("signal").SIGUSR1])
        self.assertFalse(session._decoder_ready)
        self.assertTrue(session._output.empty())
        # This represents a reader completion already in flight when PLI is
        # requested. The output lock serializes it after the recovery gate.
        self.assertFalse(session._queue_video_event(recovery_p))
        self.assertTrue(session._output.empty())
        self.assertTrue(session._queue_video_event(recovery_idr))
        self.assertTrue(session._decoder_ready)
        output = session.read_latest()
        self.assertEqual((output.kind, output.sequence, output.config), ("idr", 5, CONFIG))
        session._closed = True
        self.assertFalse(session._queue_video_event(old_p))

    def test_keyframe_request_signal_failure_fails_closed_without_locking_reader(self):
        class Process:
            def poll(self):
                return None

            def send_signal(self, _value):
                raise OSError("synthetic signal failure")

            def terminate(self):
                self.terminated = True

        process = Process()
        process.terminated = False
        session = self._session(process)
        session._decoder_ready = True
        with self.assertRaisesRegex(NativeV4L2Error, "keyframe request failed"):
            session.request_keyframe()
        self.assertEqual(session._failure, "native encoder keyframe request failed")
        self.assertTrue(process.terminated)
        self.assertFalse(session._decoder_ready)
        self.assertTrue(session._output.empty())

    def test_keyframe_signal_is_serialized_with_close(self):
        entered_signal = threading.Event()
        finish_signal = threading.Event()

        class Process:
            def __init__(self):
                self.events = []
                self.returncode = None
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO()

            def poll(self):
                return self.returncode

            def send_signal(self, _value):
                self.events.append("signal-start")
                entered_signal.set()
                if not finish_signal.wait(2.0):
                    raise OSError("test signal release timed out")
                self.events.append("signal-done")

            def terminate(self):
                self.events.append("terminate")
                self.returncode = -15

            def wait(self, timeout=None):
                return self.returncode

        process = Process()
        session = self._session(process)
        session._decoder_ready = True
        request_error = []

        def request():
            try:
                session.request_keyframe()
            except Exception as exc:  # captured for assertion in the test thread
                request_error.append(exc)

        requester = threading.Thread(target=request)
        requester.start()
        self.assertTrue(entered_signal.wait(1.0))
        state_lock_available = session._state_lock.acquire(blocking=False)
        if state_lock_available:
            session._state_lock.release()
            finish_signal.set()
            requester.join(1.0)
            self.fail("request released ownership before the signal syscall completed")

        closer = threading.Thread(target=session.close)
        closer.start()
        finish_signal.set()
        requester.join(1.0)
        closer.join(1.0)
        self.assertFalse(requester.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertEqual(request_error, [])
        self.assertEqual(process.events, ["signal-start", "signal-done", "terminate"])
        self.assertTrue(session._closed)

    def test_blocked_native_output_reader_does_not_block_sibling_session_and_close_releases_it(self):
        read_started = threading.Event()
        unblock_read = threading.Event()

        class BlockingReader:
            def __init__(self):
                self.closed = False

            def read(self, _size):
                read_started.set()
                unblock_read.wait(1.0)
                return b"" if self.closed else b""

            def close(self):
                self.closed = True
                unblock_read.set()

        class Sink:
            def close(self):
                pass

        class Process:
            def __init__(self):
                self.stdin = Sink()
                self.stdout = BlockingReader()
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = 0
                self.stdout.close()

            def kill(self):
                self.terminate()

            def wait(self, timeout=None):
                self.returncode = 0
                return self.returncode

        slow_process = Process()
        slow = self._session(slow_process)
        slow_reader = threading.Thread(target=slow._read_loop, name="test-slow-wide-output", daemon=True)
        slow._threads = [slow_reader]
        slow_reader.start()
        self.assertTrue(read_started.wait(1.0), "slow helper should block in its own stdout reader")

        sibling = self._session(Process())
        self.assertTrue(sibling._queue_video_event(
            NativeEncodedOutput(11, 11_000, "sibling-epoch", "idr", b"", IDR)))
        delivered = sibling.read_latest()
        self.assertIsNotNone(delivered, "another feed's output must remain independently readable")
        self.assertEqual((delivered.sequence, delivered.epoch), (11, "sibling-epoch"))
        self.assertIsNone(slow._failure, "a blocked sibling reader is not a global encoder fault")

        slow.close()
        self.assertTrue(slow._reaped.wait(1.5), "closing the feed must reap its blocked helper")
        self.assertFalse(slow_reader.is_alive(), "closing the helper pipe must release the output worker")
        self.assertIsNone(sibling._failure)
        sibling.close()
        self.assertTrue(sibling._reaped.wait(1.5))

    def test_blocked_input_pipe_failure_is_local_and_releases_only_its_own_worker(self):
        write_started = threading.Event()
        release_bad_write = threading.Event()

        class Sink:
            def __init__(self, *, blocks=False):
                self.blocks = blocks
                self.closed = False
                self.bytes_written = bytearray()

            def write(self, data):
                if self.blocks:
                    write_started.set()
                    release_bad_write.wait(1.0)
                    raise BrokenPipeError("synthetic V4L2 input failure")
                self.bytes_written.extend(data)
                return len(data)

            def close(self):
                self.closed = True
                release_bad_write.set()

        class Reader:
            def close(self):
                pass

        class Process:
            def __init__(self, stdin):
                self.stdin = stdin
                self.stdout = Reader()
                self.returncode = None

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = 0
                self.stdin.close()

            def kill(self):
                self.terminate()

            def wait(self, timeout=None):
                self.returncode = 0
                return self.returncode

        blocked_process = Process(Sink(blocks=True))
        blocked = self._session(blocked_process)
        blocked._input.put_nowait(_InputFrame(bytes(320 * 240 * 3 // 2), "nv12", 320, 240,
                                              320, 320 * 240, 1, 1_000, "blocked-epoch"))
        blocked_writer = threading.Thread(target=blocked._write_loop, name="test-blocked-wide-input", daemon=True)
        blocked._threads = [blocked_writer]
        blocked_writer.start()
        self.assertTrue(write_started.wait(1.0), "slow helper should block in its own stdin writer")

        healthy_process = Process(Sink())
        healthy = self._session(healthy_process)
        healthy._input.put_nowait(_InputFrame(bytes(320 * 240 * 3 // 2), "nv12", 320, 240,
                                              320, 320 * 240, 2, 2_000, "healthy-epoch"))
        healthy_writer = threading.Thread(target=healthy._write_loop, name="test-healthy-wide-input", daemon=True)
        healthy._threads = [healthy_writer]
        healthy_writer.start()
        deadline = time.monotonic() + 1.0
        while len(healthy_process.stdin.bytes_written) == 0 and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertGreater(len(healthy_process.stdin.bytes_written), 0,
                           "sibling feed input must progress while one helper pipe is blocked")
        self.assertIsNone(healthy._failure)

        release_bad_write.set()
        deadline = time.monotonic() + 1.0
        while not blocked._stop.is_set() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertEqual(blocked._failure, "native helper input pipe failed")
        self.assertIsNone(healthy._failure, "one helper failure must not fault sibling session state")
        self.assertGreater(len(healthy_process.stdin.bytes_written), 0)

        blocked.close()
        healthy.close()
        self.assertTrue(blocked._reaped.wait(1.5))
        self.assertTrue(healthy._reaped.wait(1.5))
        self.assertFalse(blocked_writer.is_alive())
        self.assertFalse(healthy_writer.is_alive())

    def test_runtime_preflight_refuses_non_target_without_opening_device(self):
        if platform.system() != "Linux" or platform.machine().lower() not in ("aarch64", "arm64"):
            with self.assertRaisesRegex(NativeV4L2Error, "Linux/aarch64"):
                validate_helper_runtime("/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper")

    def test_real_source_cli_requires_native_helper_and_rejects_ffmpeg(self):
        with self.assertRaises(SystemExit):
            _parse_args(["--go-binary", "/fixture/mirror-integration"])
        args = _parse_args(["--go-binary", "/fixture/mirror-integration",
                            "--encoder-binary", "/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper",
                            "--approval-marker", "/data/5w-comma-mirror-webrtc/private/approved"])
        self.assertEqual(args.encoder_backend, "native-v4l2")
        self.assertEqual(args.v4l2_device, PRODUCT_DEVICE)
        with self.assertRaises(SystemExit):
            _parse_args(["--encoder-backend", "ffmpeg-synthetic", "--encoder", "libx264"])

    def test_dispatcher_passes_original_nv12_layout_to_native_session(self):
        now = __import__("time").monotonic_ns()
        sample = MediaInput(
            feed_id="wide", sequence=1, captured_at_ns=now,
            clock_domain=ClockDomain.MONOTONIC_NS, width=4, height=2,
            payload=bytes(range(40)),
            layout=RawLayout(SourceFormat.NV12, stride=8, uv_offset=24,
                             orientation="upstream_native"),
            source_epoch="road-epoch",
        )

        class Coordinator:
            def acquire(self, feed_id, profile):
                return object()

            def read(self, lease):
                return sample

            def release(self, lease):
                pass

        class Publisher:
            def publish(self, record):
                return True

        session = mock.Mock()
        session.reaped = False
        session.read_latest.return_value = None
        with mock.patch("zoompilot.feed_dispatcher.NativeV4L2Session", return_value=session) as create:
            dispatcher = FeedDispatcher(Coordinator(), Publisher(), encoder=None,
                                         encoder_backend="native-v4l2",
                                         encoder_binary="/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper")
            dispatcher.reconcile({"feeds": [{"id": "wide", "profile": "primary", "subscribers": 1}]})
            dispatcher.dispatch_once()
            kwargs = create.call_args.kwargs
            self.assertEqual((kwargs["input_format"], kwargs["width"], kwargs["height"],
                              kwargs["stride"], kwargs["uv_offset"]), ("nv12", 4, 2, 8, 24))
            self.assertEqual(kwargs["bitrate_bps"], target_bitrate_bps(4, 2, PRIMARY.fps))
            session.submit_frame.assert_called_once_with(sample, epoch=mock.ANY)
            session.start.assert_called_once_with()
            dispatcher.close()

    def test_native_dispatch_admits_one_hardware_session_and_reports_other_profiles(self):
        samples = {
            "ui": MediaInput(feed_id="ui", sequence=1, captured_at_ns=__import__("time").monotonic_ns(),
                             clock_domain=ClockDomain.MONOTONIC_NS, width=4, height=2,
                             payload=bytes(32),
                             layout=RawLayout(SourceFormat.RGBA, stride=16, uv_offset=0),
                             source_epoch="ui"),
            "wide": MediaInput(feed_id="wide", sequence=1, captured_at_ns=__import__("time").monotonic_ns(),
                               clock_domain=ClockDomain.MONOTONIC_NS, width=4, height=2,
                               payload=bytes(12),
                               layout=RawLayout(SourceFormat.NV12, stride=4, uv_offset=8,
                                                orientation="upstream_native"),
                               source_epoch="wide"),
            "narrow": MediaInput(feed_id="narrow", sequence=1, captured_at_ns=__import__("time").monotonic_ns(),
                                 clock_domain=ClockDomain.MONOTONIC_NS, width=4, height=2,
                                 payload=bytes(12),
                                 layout=RawLayout(SourceFormat.NV12, stride=4, uv_offset=8,
                                                  orientation="upstream_native"),
                                 source_epoch="narrow"),
        }

        class Coordinator:
            def acquire(self, feed_id, profile):
                return feed_id

            def read(self, lease):
                return samples[lease]

            def release(self, lease):
                pass

        class Session:
            instances = []

            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.reaped = False
                self.closed = False
                self.started = False
                Session.instances.append(self)

            def start(self):
                self.started = True

            def submit_frame(self, sample, *, epoch):
                return True

            def read_latest(self):
                return None

            def close(self):
                self.closed = True
                self.reaped = True

        Session.instances = []
        dispatcher = FeedDispatcher(Coordinator(), mock.Mock(publish=mock.Mock(return_value=True)),
                                     encoder=None, encoder_backend="native-v4l2",
                                     encoder_binary="/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper")
        with mock.patch("zoompilot.feed_dispatcher.NativeV4L2Session", Session):
            dispatcher.reconcile({"feeds": [
                {"id": "wide", "profile": "primary", "subscribers": 2},
                {"id": "ui", "profile": "primary", "subscribers": 1},
                {"id": "narrow", "profile": "primary", "subscribers": 1},
                {"id": "narrow", "profile": "secondary", "subscribers": 3},
            ]})
            snapshot = dispatcher.admission_snapshot()
            decisions = {(row["feed"], row["profile"]): row["decision"]
                         for row in snapshot["profiles"]}
            self.assertEqual(snapshot["max_encoder_processes"], 1)
            self.assertEqual(snapshot["encoder_processes"], 0)
            self.assertEqual(decisions["wide", "primary"], "selected")
            self.assertEqual(decisions["ui", "primary"], "capacity_exhausted")
            self.assertEqual(decisions["narrow", "primary"], "capacity_exhausted")
            self.assertEqual(decisions["narrow", "secondary"], "capacity_exhausted")
            statuses = {(row["feed"], row["profile"]): row["admission_status"]
                        for row in snapshot["profiles"]}
            self.assertEqual(statuses["wide", "primary"], "admitted")
            self.assertEqual(statuses["ui", "primary"], "capacity_deferred")
            self.assertEqual(statuses["narrow", "primary"], "capacity_deferred")
            self.assertEqual(statuses["narrow", "secondary"], "capacity_deferred")
            dispatcher.dispatch_once()
            self.assertEqual(len(Session.instances), 1)
            self.assertEqual(dispatcher.admission_snapshot()["encoder_processes"], 1)
            dispatcher.close()
