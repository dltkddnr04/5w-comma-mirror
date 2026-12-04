import tempfile
import unittest
from pathlib import Path

from scripts.measure_resources import Sampler


class ResourceSamplerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        (self.root / "123").mkdir()
        self.now = 1_000_000_000
        self.write_snapshot(100, 40, 10, 4096, 1000, 2000)

    def tearDown(self):
        self.temp.cleanup()

    def write_snapshot(self, cpu, idle, process_cpu, rss_pages, rx, tx, started=7):
        # /proc/stat aggregate CPU plus four required idle counters.
        (self.root / "stat").write_text(f"cpu {cpu-idle} 0 0 {idle} 0 0 0 0 0 0\n")
        (self.root / "meminfo").write_text("MemTotal: 1000 kB\nMemAvailable: 500 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
        fields = ["S"] + ["0"] * 21
        fields[11] = str(process_cpu)
        fields[12] = "0"
        fields[19] = str(started)
        fields[21] = str(rss_pages)
        (self.root / "123" / "stat").write_text("123 (test (process)) " + " ".join(fields) + "\n")
        (self.root / "net").mkdir(exist_ok=True)
        (self.root / "net" / "dev").write_text("Inter-| Receive | Transmit\n face |bytes packets errs drop fifo frame compressed multicast|bytes packets errs drop fifo colls carrier compressed\n wlan0: %d 0 0 0 0 0 0 0 %d 0 0 0 0 0 0 0\n" % (rx, tx))

    def test_emits_host_monotonic_deltas_and_read_only_metrics(self):
        sampler = Sampler(self.root, 123, "wlan0", lambda: self.now, page_size=4096)
        first = sampler.sample()
        self.assertEqual(first["clock"], "host_monotonic_ns")
        self.assertEqual(first["kind"], "linux-host-resource-sample")
        self.assertEqual(first["process"]["start_ticks"], 7)
        self.assertNotIn("latency", first)
        self.assertEqual(first["process"]["rss_bytes"], 4096 * 4096)
        self.now += 1_000_000_000
        self.write_snapshot(200, 80, 20, 4096, 1500, 2700)
        second = sampler.sample()
        self.assertEqual(second["interval"]["elapsed_ns"], 1_000_000_000)
        self.assertEqual(second["interval"]["network_rx_bytes"], 500)
        self.assertEqual(second["interval"]["network_tx_bytes"], 700)
        self.assertIn("system_cpu_busy_percent", second["interval"])
        self.assertIn("process_cpu_one_core_percent", second["interval"])

    def test_rejects_clock_that_does_not_advance(self):
        sampler = Sampler(self.root, None, None, lambda: 9)
        sampler.sample()
        with self.assertRaisesRegex(ValueError, "monotonic"):
            sampler.sample()


    def test_counter_reset_and_reused_pid_do_not_emit_intervals(self):
        candidates = [
            ((90, 30, 20, 4096, 1500, 2700, 7), "system CPU counters"),
            ((200, 80, 20, 4096, 1500, 2700, 8), "PID was reused"),
            ((200, 80, 20, 4096, 5, 2700, 7), "network byte counters"),
        ]
        for snapshot, expected in candidates:
            with self.subTest(expected=expected):
                self.write_snapshot(100, 40, 10, 4096, 1000, 2000)
                sampler = Sampler(self.root, 123, "wlan0", lambda: self.now, page_size=4096)
                sampler.sample()
                self.now += 1_000_000_000
                self.write_snapshot(*snapshot)
                with self.assertRaisesRegex(ValueError, expected):
                    sampler.sample()


if __name__ == "__main__":
    unittest.main()
