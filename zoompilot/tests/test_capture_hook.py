import copy
import io
import json
import os
import queue
import stat
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from zoompilot import capture_hook


class SyntheticArray:
    def __init__(self, rows, dtype=None):
        self.rows = rows
        self.shape = (len(rows), len(rows[0]), 4)
        self.ndim = 3
        self.dtype = dtype if dtype is not None else "uint8"

    def copy(self):
        return SyntheticArray(copy.deepcopy(self.rows), self.dtype)

    def flipped(self):
        return SyntheticArray(list(reversed(self.rows)), self.dtype)

    def __getitem__(self, key):
        # The hook's `[..., :3]` removes alpha after vertical orientation.
        if key == (..., slice(None, 3)):
            return [
                [pixel[:3] for pixel in row]
                for row in self.rows
            ]
        raise AssertionError(f"unexpected synthetic array index: {key!r}")


class SyntheticFrameTests(unittest.TestCase):
    def setUp(self):
        self.metrics = copy.deepcopy(capture_hook._DIAGNOSTICS)
        self.error_print_state = (capture_hook._last_error_print_time, capture_hook._last_printed_error)

    def tearDown(self):
        capture_hook._DIAGNOSTICS.clear()
        capture_hook._DIAGNOSTICS.update(self.metrics)
        capture_hook._last_error_print_time, capture_hook._last_printed_error = self.error_print_state

    def test_sender_approval_marker_selects_only_fixed_private_ui_socket(self):
        marker = {
            "schema": 1, "product": "5w-comma-mirror-webrtc",
            "activation_plan_sha256": "a" * 64,
            "target_evidence_sha256": "b" * 64,
            "unit_sha256": "c" * 64, "boot_enable": False,
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "approved"
            path.write_text(json.dumps(marker, sort_keys=True, separators=(",", ":")) + "\n")
            path.chmod(0o600)
            self.assertEqual(
                capture_hook._load_managed_raw_ui_socket(path),
                "/data/5w-comma-mirror-webrtc/private/ui.sock")

            marker["product"] = "legacy-preview"
            path.write_text(json.dumps(marker, sort_keys=True, separators=(",", ":")) + "\n")
            path.chmod(0o600)
            self.assertIsNone(capture_hook._load_managed_raw_ui_socket(path))

            marker["product"] = "5w-comma-mirror-webrtc"
            marker["boot_enable"] = True
            path.write_text(json.dumps(marker, sort_keys=True, separators=(",", ":")) + "\n")
            path.chmod(0o600)
            self.assertIsNone(capture_hook._load_managed_raw_ui_socket(path))

            marker["boot_enable"] = False
            path.write_text(json.dumps(marker, sort_keys=True, separators=(",", ":")) + "\n")
            path.chmod(0o644)
            self.assertIsNone(capture_hook._load_managed_raw_ui_socket(path))

    def test_active_sender_marker_selects_raw_ipc_without_renderer_environment(self):
        class Screen:
            shape = (1, 1, 4)
            dtype = "uint8"

            def tobytes(self, order="C"):
                return b"RGBA"

        with patch.dict(os.environ, {}, clear=True), \
             patch.object(capture_hook, "_MANAGED_RAW_UI_SOCKET",
                          "/data/5w-comma-mirror-webrtc/private/ui.sock"), \
             patch.object(capture_hook, "_capture_raw_ipc") as raw_capture, \
             patch.object(capture_hook, "_worker_started", False):
            capture_hook.capture(lambda: Screen())
        raw_capture.assert_called_once()

    def test_renderer_hook_opt_in_copies_rgba_through_private_unix_receiver(self):
        from zoompilot.ui_source import UnixFrameReceiver

        class Screen:
            shape = (1, 1, 4)
            dtype = "uint8"

            def tobytes(self, order="C"):
                return b"RGBA"

        with tempfile.TemporaryDirectory() as directory:
            os.chmod(directory, 0o700)
            path = str(Path(directory) / "ui.sock")
            receiver = UnixFrameReceiver(path, socket_timeout=0.05)
            receiver.start()
            try:
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
                with patch.dict(os.environ, {
                    "ZOOMPILOT_RAW_UI_IPC": "1",
                    "ZOOMPILOT_RAW_UI_IPC_SOCKET": path,
                }, clear=False):
                    capture_hook._raw_adapter = None
                    capture_hook._raw_adapter_error = False
                    capture_hook.capture(lambda: Screen())
                    adapter = None
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        adapter = capture_hook._raw_adapter
                        if adapter is not None and adapter.active:
                            break
                        time.sleep(0.005)
                    self.assertIsNotNone(adapter)
                    self.assertTrue(adapter.active)
                    frame = receiver.get_latest()
                    while frame is None and time.monotonic() < deadline:
                        capture_hook.capture(lambda: Screen())
                        time.sleep(0.005)
                        frame = receiver.get_latest()
                    self.assertEqual(frame.feed_id, "ui")
                    self.assertEqual(frame.payload, b"RGBA")
                    self.assertEqual((frame.width, frame.height), (1, 1))
                    adapter.close()
                    capture_hook._raw_adapter = None
                    capture_hook._raw_adapter_error = False
            finally:
                receiver.close()

    def test_rgba_orientation_and_jpeg_worker_path(self):
        test_case = self
        expected_rgb = [
            [[0, 0, 0], [0, 255, 0]],
            [[0, 0, 255], [255, 255, 255]],
        ]
        bottom_up = SyntheticArray([
            [[0, 0, 255, 255], [255, 255, 255, 255]],
            [[0, 0, 0, 255], [0, 255, 0, 255]],
        ])
        fake_numpy = types.ModuleType("numpy")
        fake_numpy.uint8 = "uint8"
        fake_numpy.asarray = lambda value: value
        fake_numpy.flipud = lambda value: value.flipped()

        class FakeImage:
            @staticmethod
            def fromarray(rgb, mode):
                test_case.assertEqual(mode, "RGB")
                test_case.assertEqual(rgb, expected_rgb)
                return FakeImage()

            def save(self, output, format, quality, optimize):
                test_case.assertEqual((format, quality, optimize), ("JPEG", 82, False))
                output.write(b"\xff\xd8synthetic-jpeg\xff\xd9")

        fake_pil = types.ModuleType("PIL")
        fake_pil.Image = FakeImage
        before = capture_hook._diagnostic_snapshot()
        with patch.dict(sys.modules, {"numpy": fake_numpy, "PIL": fake_pil}):
            jpeg = capture_hook._encode_frame(bottom_up)
        self.assertEqual(jpeg, b"\xff\xd8synthetic-jpeg\xff\xd9")
        after = capture_hook._diagnostic_snapshot()
        self.assertEqual(after["encoded"], before["encoded"] + 1)
        self.assertEqual(after["jpeg_bytes"], len(jpeg))

    def test_capture_only_reads_while_interest_is_active(self):
        screen = SyntheticArray([[[0, 0, 0, 255]]])
        frames = queue.Queue(maxsize=1)
        with patch.object(capture_hook, "_frames", frames), \
             patch.object(capture_hook, "_worker_started", True), \
             patch.object(capture_hook, "_interested", False):
            reader = Mock()
            capture_hook.capture(reader)
            reader.assert_not_called()

        with patch.object(capture_hook, "_frames", frames), \
             patch.object(capture_hook, "_worker_started", True), \
             patch.object(capture_hook, "_interested", True), \
             patch.object(capture_hook, "_last_capture_time", 0.0):
            capture_hook.capture(lambda: screen)
        timestamp, captured = frames.get_nowait()
        self.assertGreater(timestamp, 0)
        self.assertEqual(captured.rows, screen.rows)
        after = capture_hook._diagnostic_snapshot()
        self.assertGreaterEqual(after["calls"], self.metrics["calls"] + 2)
        self.assertGreaterEqual(after["captures"], self.metrics["captures"] + 1)

    def test_screen_read_failure_is_counted_and_contained(self):
        with patch.object(capture_hook, "_worker_started", True), \
             patch.object(capture_hook, "_interested", True), \
             patch.object(capture_hook, "_last_capture_time", 0.0), \
             redirect_stdout(io.StringIO()):
            capture_hook.capture(Mock(side_effect=RuntimeError("sensitive detail")))
        after = capture_hook._diagnostic_snapshot()
        self.assertEqual(after["capture_errors"], self.metrics["capture_errors"] + 1)
        self.assertEqual(after["error_code"], "screen_read")

    def test_demand_pacing_skips_missed_slots(self):
        now = [100.0]
        reader = Mock(return_value=SyntheticArray([[[0, 0, 0, 255]]]))
        with patch.object(capture_hook, "_frames", queue.Queue(maxsize=1)), \
             patch.object(capture_hook, "_worker_started", True), \
             patch.object(capture_hook, "_interested", True), \
             patch.object(capture_hook, "_requested_fps", 20), \
             patch.object(capture_hook, "_last_capture_time", 0.0), \
             patch.object(capture_hook.time, "monotonic", side_effect=lambda: now[0]), \
             patch.object(capture_hook.time, "monotonic_ns", side_effect=lambda: int(now[0] * 1e9)):
            for stamp in (100.0, 100.025, 100.06, 101.01, 101.015):
                now[0] = stamp
                capture_hook.capture(reader)
        self.assertEqual(reader.call_count, 3)

    def test_bad_frame_dtype_or_layout_is_rejected(self):
        frames = queue.Queue(maxsize=1)
        invalid_frames = [
            SyntheticArray([[[0, 0, 0, 255]]], dtype="float32"),
            SyntheticArray([[[0, 0, 0, 255]]]),
        ]
        invalid_frames[1].shape = (1, 1, 3)
        with patch.object(capture_hook, "_frames", frames), \
             patch.object(capture_hook, "_worker_started", True), \
             patch.object(capture_hook, "_interested", True), \
             patch.object(capture_hook, "_last_capture_time", 0.0), \
             redirect_stdout(io.StringIO()):
            for frame in invalid_frames:
                capture_hook._last_capture_time = 0.0
                capture_hook.capture(lambda frame=frame: frame)
        after = capture_hook._diagnostic_snapshot()
        self.assertEqual(after["capture_errors"], self.metrics["capture_errors"] + 2)
        self.assertEqual(after["error_code"], "frame_layout")
        self.assertTrue(frames.empty())

    def test_encoder_failure_is_counted_and_redacted(self):
        fake_numpy = types.ModuleType("numpy")
        fake_numpy.uint8 = "uint8"
        fake_numpy.asarray = lambda value: value
        fake_numpy.flipud = lambda value: value.flipped()

        class BrokenImage:
            @staticmethod
            def fromarray(_rgb, mode):
                return BrokenImage()

            def save(self, *_args, **_kwargs):
                raise RuntimeError("private encoder stack detail")

        fake_pil = types.ModuleType("PIL")
        fake_pil.Image = BrokenImage
        frame = SyntheticArray([[[0, 0, 0, 255]]])
        with patch.dict(sys.modules, {"numpy": fake_numpy, "PIL": fake_pil}), \
             redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(RuntimeError):
                capture_hook._encode_frame(frame)
        after = capture_hook._diagnostic_snapshot()
        self.assertEqual(after["encode_errors"], self.metrics["encode_errors"] + 1)
        self.assertEqual(after["error_code"], "encoder")
        self.assertNotIn("private encoder stack detail", output.getvalue())

    def test_idle_callback_budget_does_not_read_screen(self):
        reader = Mock()
        with patch.object(capture_hook, "_worker_started", True), \
             patch.object(capture_hook, "_interested", False):
            started = time.perf_counter()
            for _ in range(1000):
                capture_hook.capture(reader)
            elapsed = time.perf_counter() - started
        reader.assert_not_called()
        self.assertLess(elapsed, 0.25)

    def test_diagnostic_payload_is_fixed_and_redacted(self):
        snapshot = capture_hook._diagnostic_snapshot()
        self.assertEqual(snapshot["version"], 1)
        self.assertEqual(set(snapshot), set(capture_hook._DIAGNOSTICS))
        serialized = str(snapshot).lower()
        for private_field in ("token", "password", "traceback", "path", "url"):
            self.assertNotIn(private_field, serialized)

    def test_diagnostics_publish_is_bounded_and_uses_publisher_route(self):
        with patch.object(capture_hook, "_request", return_value=(204, b"")) as request, \
             patch.object(capture_hook, "_last_diagnostic_time", 0.0):
            interval = capture_hook._DIAGNOSTIC_INTERVAL_SECONDS
            capture_hook._publish_diagnostics(interval / 2)
            request.assert_not_called()
            capture_hook._publish_diagnostics(interval)
            request.assert_called_once()
        args, kwargs = request.call_args
        self.assertEqual(args, ("/v1/capture/diagnostics",))
        self.assertEqual(kwargs["method"], "POST")
        self.assertEqual(kwargs["content_type"], "application/json")
        body = kwargs["body"]
        self.assertLessEqual(len(body), 4096)
        self.assertEqual(set(json.loads(body)), set(capture_hook._DIAGNOSTICS))


if __name__ == "__main__":
    unittest.main()
