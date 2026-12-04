"""Exercise the offline performance checker only with fabricated observations."""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


RUNNER = Path(__file__).resolve().parents[1] / "scripts/webrtc_host_acceptance.py"
APK = "a" * 64
SENDER = "b" * 64
NS = 1_000_000_000


def synthetic_trace():
    header = {
        "type": "performance-trace", "schema": 1, "provenance": "synthetic",
        "apk_sha256": APK, "sender_sha256": SENDER, "mode": "multiview", "primary_feed": "ui",
        "physical": {"method": "single-calibrated-camera", "camera_rate_num": 240,
                     "camera_rate_den": 1, "extra_uncertainty_ns": 2_000_000, "events_per_feed": 30},
    }
    observe = {
        "capture": ("sender.boottime_ns", 420 * NS),
        "encode": ("sender.boottime_ns", 420 * NS + 5_000_000),
        "receive": ("viewer.monotonic_ns", 19 * NS),
        "display": ("viewer.monotonic_ns", 19 * NS + 7_000_000),
    }
    yield header
    for feed in ("ui", "wide", "narrow"):
        fps = 20 if feed == "ui" else 5
        for stage, (clock, begin) in observe.items():
            identity = {"feed": feed, "stage": stage, "clock": clock, "epoch": feed + "-fixture"}
            yield {"type": "stage-window", "begin_ns": begin, "end_ns": begin + 10 * NS, **identity}
            for position in range(10 * fps):
                # Secondary sampling legitimately skips capture IDs.
                yield {"type": "stage-frame", "sequence": 10 + position * (20 // fps),
                       "observed_ns": begin + 1_000_000 + position * NS // fps, **identity}
        for marker in range(1, 31):
            yield {"type": "physical-transition", "feed": feed, "marker": marker,
                   "source_frame": 40 * marker, "viewer_frame": 40 * marker + 12}


class PerformanceObservationCLI(unittest.TestCase):
    def setUp(self):
        self.rows = list(synthetic_trace())

    def run_check(self, expected=0, rows=None, apk=APK):
        with tempfile.TemporaryDirectory() as temp:
            trace = Path(temp) / "observations.jsonl"
            trace.write_text("".join(json.dumps(row) + "\n" for row in (rows or self.rows)), encoding="utf-8")
            result = subprocess.run(
                [sys.executable, str(RUNNER), "assess-parked", "--trace", str(trace),
                 "--expected-apk-sha256", apk, "--expected-sender-sha256", SENDER],
                capture_output=True, text=True, timeout=10,
            )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return json.loads(result.stdout) if result.stdout else result.stderr

    def test_good_synthetic_observations_pass_checks_but_never_award_hardware(self):
        report = self.run_check()
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["provenance"], "synthetic")
        self.assertEqual(report["hardwareAcceptance"], "not-assessed")
        self.assertIs(report["releaseEligible"], False)
        ui, wide = report["feeds"]["ui"], report["feeds"]["wide"]
        self.assertEqual(ui["stages"]["display"]["fps"], 20)
        self.assertEqual(wide["stages"]["display"]["fps"], 5)
        self.assertEqual(wide["stages"]["display"]["frame_interval"]["p95_ms"], 200)
        self.assertEqual(ui["stream_intervals"]["capture_to_encode"]["max_ms"], 5)
        self.assertEqual(ui["stream_intervals"]["receive_to_display"]["max_ms"], 7)
        self.assertNotIn("encode_to_receive", ui["stream_intervals"])
        self.assertEqual(ui["physical_source_to_display"]["difference"]["max_ms"], 50)
        self.assertEqual(ui["physical_source_to_display"]["conservative_upper"]["max_ms"], 56.167)

    def test_stall_fails_even_with_sufficient_aggregate_display_fps(self):
        # Keep all 200 observations but compact the last 100 after a 1s freeze.
        selected = [row for row in self.rows if row.get("type") == "stage-frame"
                    and row["feed"] == "ui" and row["stage"] == "display"]
        first = selected[0]["observed_ns"]
        for index in range(100, 200):
            selected[index]["observed_ns"] = first + 6 * NS + (index - 100) * 39_000_000
        display = self.run_check(1)["feeds"]["ui"]["stages"]["display"]
        self.assertEqual(display["fps"], 20)
        self.assertGreater(display["max_gap_ms"], 1000)
        self.assertEqual(display["status"], "below-floor-or-stalled")

    def test_no_physical_measurement_cannot_be_replaced_with_stream_intervals(self):
        self.rows[0]["physical"] = None
        self.rows = [row for row in self.rows if row["type"] != "physical-transition"]
        ui = self.run_check(1)["feeds"]["ui"]
        self.assertEqual(ui["stream_intervals"]["receive_to_display"]["status"], "measured")
        self.assertEqual(ui["physical_source_to_display"], {"status": "not-measured"})

    def test_missing_and_unmatched_transitions_are_not_silently_skipped(self):
        values = [row for row in self.rows if row["type"] == "physical-transition" and row["feed"] == "ui"]
        values[0]["viewer_frame"] = None
        self.rows.remove(values[-1])
        physical = self.run_check(1)["feeds"]["ui"]["physical_source_to_display"]
        self.assertEqual(physical, {"status": "incomplete", "expected": 30, "observed": 29, "matched": 28})
        self.assertNotIn("difference", physical)

    def test_physical_uncertainty_is_included_in_the_limit(self):
        event = next(row for row in self.rows if row.get("type") == "physical-transition" and row["feed"] == "ui")
        event["viewer_frame"] = event["source_frame"] + 23
        physical = self.run_check(1)["feeds"]["ui"]["physical_source_to_display"]
        self.assertLess(physical["difference"]["max_ms"], 100)
        self.assertGreater(physical["conservative_upper"]["max_ms"], 100)
        self.assertEqual(physical["status"], "over-100ms")

    def test_incompatible_sender_clocks_or_source_epochs_cannot_be_paired(self):
        drift = copy.deepcopy(self.rows)
        for row in drift:
            if row.get("stage") == "encode" and row["feed"] == "ui":
                row["clock"] = "sender.monotonic_ns"
        ui = self.run_check(1, rows=drift)["feeds"]["ui"]
        self.assertEqual(ui["stream_intervals"]["capture_to_encode"], {"status": "clock-or-epoch-mismatch"})
        self.assertEqual(ui["physical_source_to_display"]["status"], "pass")
        for row in self.rows:
            if row.get("stage") in ("receive", "display") and row["feed"] == "ui":
                row["epoch"] = "another-source"
        self.assertEqual(self.run_check(1)["feeds"]["ui"]["encoded_to_received_linkage"],
                         {"status": "source-epoch-mismatch"})

    def test_missing_stage_window_and_duplicate_frames_fail(self):
        short = [row for row in self.rows if not (row.get("stage") == "display" and row["feed"] == "wide")]
        self.assertEqual(self.run_check(1, rows=short)["feeds"]["wide"]["stages"]["display"],
                         {"status": "missing-window"})
        record = next(i for i, row in enumerate(self.rows) if row["type"] == "stage-frame")
        self.rows.insert(record, self.rows[record])
        self.assertIn("repeated or backward", self.run_check(1))

    def test_artifact_binding_and_clock_in_frame_must_match(self):
        self.assertIn("independently supplied candidate", self.run_check(1, apk="c" * 64))
        row = next(row for row in self.rows if row["type"] == "stage-frame")
        row["clock"] = "sender.monotonic_ns"
        self.assertIn("matching stage window, clock or epoch", self.run_check(1))


if __name__ == "__main__":
    unittest.main()
