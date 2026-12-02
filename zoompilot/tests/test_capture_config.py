import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from zoompilot import capture_hook


class CaptureConfigTests(unittest.TestCase):
    def test_persistent_config_and_explicit_override(self):
        with tempfile.TemporaryDirectory() as directory:
            managed = Path(directory) / "managed.json"
            explicit = Path(directory) / "explicit.json"
            for path, token in ((managed, "managed"), (explicit, "overridden")):
                path.write_text(json.dumps({"url": "http://127.0.0.1:8766", "token": token}))
                path.chmod(0o600)
            with patch.object(capture_hook, "_MANAGED_CONFIG", managed):
                with patch.dict("os.environ", {}, clear=True):
                    self.assertEqual(capture_hook._capture_settings(), ("http://127.0.0.1:8766", "managed"))
                with patch.dict("os.environ", {"ZOOMPILOT_CAPTURE_CONFIG": str(explicit)}, clear=True):
                    self.assertEqual(capture_hook._capture_settings(), ("http://127.0.0.1:8766", "overridden"))

    def test_public_config_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            managed = Path(directory) / "managed.json"
            managed.write_text('{"url":"http://127.0.0.1:8766","token":"private"}')
            managed.chmod(0o644)
            with patch.object(capture_hook, "_MANAGED_CONFIG", managed), patch.dict("os.environ", {}, clear=True):
                self.assertEqual(capture_hook._capture_settings(), ("", ""))


if __name__ == "__main__":
    unittest.main()
