from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.summarize_local_pipeline import summarize
from zoompilot.feed_dispatcher import _parse_args


ENTRY = Path(__file__).resolve().parents[1] / "scripts/summarize_local_pipeline.py"
EPOCH_A = "abcdef0123454abc8def0123456789ab"
EPOCH_B = "123abc0123454abc8def0123456789ab"


def event(stage, *, epoch=EPOCH_A, profile="primary", timestamp=100_000_000):
    clock, observed = {
        "capture_admitted": ("fixture.sender.monotonic_ns", timestamp),
        "encoded_for_dispatch": ("fixture.sender.monotonic_ns", timestamp + 6_000_000),
        "bridge_cmip_received": ("bridge.process_elapsed_ns", 10),
    }[stage]
    return dict(stage=stage, feed="ui", profile=profile, epoch=epoch, sequence=1, captured_ns=timestamp,
                source_clock="monotonic_ns", observed_clock=clock, observed_ns=observed)


class LocalPipelineTraceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.out = Path(self.temp.name)

    def record(self, participant, rows, dropped=0):
        header = dict(kind="local-frame-trace", schema=1, participant=participant,
                      event_count=len(rows), dropped=dropped)
        if participant == "dispatcher":
            header.update(synthetic=True, exit_code=0)
        path = self.out / ("dispatcher.jsonl" if participant == "dispatcher" else "bridge.jsonl")
        path.write_text("".join(json.dumps(r) + "\n" for r in [header, *rows]))

    def run_cli(self):
        return subprocess.run([sys.executable, str(ENTRY), "--directory", str(self.out), "--expect", "ui/primary"],
                              capture_output=True, text=True, timeout=5)

    def test_opt_in_is_not_allowed_in_lan_passive_or_probe_runs(self):
        with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
            _parse_args([])
        base = ["--go-binary", "/fixture/mirror-integration",
                "--encoder-backend", "native-v4l2",
                "--encoder-binary", "/data/5w-comma-mirror-webrtc/bin/msm-v4l2-encoder-helper",
                "--approval-marker", "/data/5w-comma-mirror-webrtc/private/approved",
                "--local-performance-dir", str(self.out / "new")]
        for change in (["--lan-config", "/fixture/lan.json"],
                       ["--road-source", "passive-h264"], ["--probe-only"]):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                _parse_args(base + change)
        self.assertEqual(_parse_args(base).local_performance_dir, self.out / "new")

    def test_records_correlate_without_subtracting_process_clocks(self):
        self.record("dispatcher", [event("capture_admitted"), event("encoded_for_dispatch")])
        self.record("cmip-bridge", [event("bridge_cmip_received")])
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(result.stdout)
        self.assertEqual(data["groups"][0]["capture_to_encoder_packet"]["p50_ms"], 6)
        self.assertEqual(data["receiver_and_display"], "not-observed")
        self.assertFalse(data["releaseEligible"])

    def test_unmatched_epochs_profiles_and_missing_stages_stay_missing(self):
        self.record("dispatcher", [event("capture_admitted"), event("encoded_for_dispatch", epoch=EPOCH_B)])
        self.record("cmip-bridge", [event("bridge_cmip_received", profile="secondary")])
        outcome = self.run_cli()
        self.assertEqual(outcome.returncode, 1)
        data = json.loads(outcome.stdout)
        self.assertEqual(len(data["groups"]), 3)
        self.assertEqual(data["missing_required_feed_profiles"], ["ui/primary"])
        self.assertTrue(all(g["capture_to_encoder_packet"] is None for g in data["groups"]))

    def test_recorder_loss_and_cross_clock_disagreement_do_not_satisfy_requirements(self):
        self.record("dispatcher", [event("capture_admitted"), event("encoded_for_dispatch")], dropped=1)
        self.record("cmip-bridge", [event("bridge_cmip_received")])
        result = self.run_cli()
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["recorder_dropped"]["dispatcher"], 1)
        self.record("cmip-bridge", [event("bridge_cmip_received", timestamp=200)])
        with self.assertRaisesRegex(ValueError, "capture stamp"):
            summarize(self.out)


if __name__ == "__main__":
    unittest.main()
