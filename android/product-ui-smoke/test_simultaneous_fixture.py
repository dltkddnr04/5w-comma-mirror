"""Host-side proof that the three test tracks carry distinct decodable H.264 pixels."""

import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

from comma.media_contract import PRIMARY, SECONDARY
from comma.media_ipc_v3 import EncodedEnvelope


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(__file__).with_name("run-android.py")
SPEC = importlib.util.spec_from_file_location("product_ui_runner", RUNNER)
RUNNER_MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUNNER_MODULE)


class SimultaneousFixtureTests(unittest.TestCase):
    def test_three_public_tracks_decode_to_their_expected_colors(self):
        expected = {"ui": 0, "wide": 1, "narrow": 2}
        with tempfile.TemporaryDirectory(prefix="comma-product-fixture-test-") as directory:
            stage = Path(directory)
            for feed, channel in expected.items():
                for profile in (PRIMARY, SECONDARY):
                    RUNNER_MODULE.color_fixture(stage, feed, {0: "red", 1: "lime", 2: "blue"}[channel], profile)
                    filename = ("fixture.cmip" if feed == "ui" else f"fixture-{feed}.cmip") \
                        if profile == PRIMARY else f"fixture-secondary-{feed}.cmip"
                    envelope = EncodedEnvelope.decode(
                        (stage / filename).read_bytes())
                    self.assertEqual(envelope.feed_id, feed)
                    self.assertEqual(envelope.profile, profile)
                    self.assertEqual(envelope.kind, "idr")
                    self.assertTrue(envelope.config)
                    self.assertTrue(envelope.payload)
                    decoded = subprocess.run(
                        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "h264", "-i", "pipe:0",
                         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                        input=envelope.config + envelope.payload, check=True, capture_output=True, timeout=10,
                    ).stdout
                    self.assertEqual(len(decoded), 64 * 48 * 3)
                    pixel = decoded[(24 * 64 + 32) * 3:(24 * 64 + 32) * 3 + 3]
                    rgb = tuple(pixel)
                    self.assertGreater(rgb[channel], 170, (feed, profile, rgb))
                    self.assertGreater(rgb[channel], max(rgb[(channel + 1) % 3], rgb[(channel + 2) % 3]) + 90,
                                       (feed, profile, rgb))


if __name__ == "__main__":
    unittest.main()
