import io
import json
import os
import stat
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from zoompilot import capture_hook


class CaptureHookTests(unittest.TestCase):
    def setUp(self):
        self.adapter = capture_hook._raw_adapter
        self.error = capture_hook._raw_adapter_error
        self.last_error = capture_hook._last_error_at

    def tearDown(self):
        if capture_hook._raw_adapter is not None and capture_hook._raw_adapter is not self.adapter:
            capture_hook._raw_adapter.close()
        capture_hook._raw_adapter = self.adapter
        capture_hook._raw_adapter_error = self.error
        capture_hook._last_error_at = self.last_error

    @staticmethod
    def marker(**overrides):
        value = {
            "schema": 1, "product": "5w-comma-mirror-webrtc",
            "activation_plan_sha256": "a" * 64,
            "target_evidence_sha256": "b" * 64,
            "unit_sha256": "c" * 64, "boot_enable": False,
        }
        value.update(overrides)
        return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()

    def test_sender_approval_marker_selects_only_fixed_private_ui_socket(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "approved"
            path.write_bytes(self.marker())
            path.chmod(0o600)
            self.assertEqual(capture_hook._load_managed_raw_ui_socket(path),
                             "/data/5w-comma-mirror-webrtc/private/ui.sock")

            path.write_bytes(self.marker(product="legacy-preview"))
            path.chmod(0o600)
            self.assertIsNone(capture_hook._load_managed_raw_ui_socket(path))

            path.write_bytes(self.marker(boot_enable=True))
            path.chmod(0o600)
            self.assertIsNone(capture_hook._load_managed_raw_ui_socket(path))

            path.write_bytes(self.marker())
            path.chmod(0o644)
            self.assertIsNone(capture_hook._load_managed_raw_ui_socket(path))

    def test_unapproved_renderer_is_a_noop_and_never_reads_framebuffer(self):
        reader = Mock()
        with patch.object(capture_hook, "_MANAGED_RAW_UI_SOCKET", None), \
                patch.dict(os.environ, {}, clear=True):
            capture_hook.capture(reader)
        reader.assert_not_called()

    def test_active_sender_marker_selects_raw_ipc_without_renderer_environment(self):
        class Screen:
            shape = (1, 1, 4)
            dtype = "uint8"

            def tobytes(self, order="C"):
                return b"RGBA"

        with patch.dict(os.environ, {}, clear=True), \
                patch.object(capture_hook, "_MANAGED_RAW_UI_SOCKET",
                             "/data/5w-comma-mirror-webrtc/private/ui.sock"), \
                patch.object(capture_hook, "_raw_adapter", None), \
                patch.object(capture_hook, "_raw_adapter_error", False), \
                patch("zoompilot.ui_source.UiFrameSourceAdapter") as adapter_type:
            adapter_type.return_value.start.return_value = None
            capture_hook.capture(lambda: Screen())
            adapter_type.assert_called_once_with(
                "/data/5w-comma-mirror-webrtc/private/ui.sock", initially_active=False)

    def test_renderer_hook_copies_owned_rgba_through_private_unix_receiver(self):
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
            finally:
                receiver.close()

    def test_raw_hook_errors_are_contained_and_logs_are_fixed_enum_only(self):
        with patch.object(capture_hook, "_MANAGED_RAW_UI_SOCKET", "/private/ui.sock"), \
                patch.object(capture_hook, "_raw_adapter", None), \
                patch.dict(os.environ, {}, clear=True), \
                patch("zoompilot.ui_source.UiFrameSourceAdapter", side_effect=RuntimeError("secret detail")), \
                redirect_stdout(io_capture := io.StringIO()):
            capture_hook._raw_adapter_error = False
            capture_hook._last_error_at = None
            capture_hook.capture(Mock())
        self.assertTrue(capture_hook._raw_adapter_error)
        self.assertIn("Comma Mirror raw UI capture unavailable", io_capture.getvalue())
        self.assertNotIn("secret detail", io_capture.getvalue())


if __name__ == "__main__":
    unittest.main()
