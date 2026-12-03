#!/usr/bin/env python3
"""Read-only Linux resource sampler. Emits one JSON object per sample."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
import time
from typing import Callable


def read_cpu_ticks(proc_root: Path) -> tuple[int, int]:
    fields = [int(value) for value in (proc_root / "stat").read_text().splitlines()[0].split()[1:]]
    # Guest ticks are already included in user and nice.
    return sum(fields[:8]), sum(fields[3:5])


def read_process(proc_root: Path, pid: int, page_size: int) -> tuple[int, int]:
    raw = (proc_root / str(pid) / "stat").read_text()
    # comm is parenthesized and may itself contain spaces or parentheses.
    tail = raw[raw.rfind(")") + 2 :].split()
    cpu_ticks = int(tail[11]) + int(tail[12])
    rss_bytes = max(0, int(tail[21])) * page_size
    return cpu_ticks, rss_bytes


def read_memory(proc_root: Path) -> dict[str, int]:
    values = {}
    for line in (proc_root / "meminfo").read_text().splitlines():
        key, _, value = line.partition(":")
        parts = value.split()
        if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree") and parts:
            values[key] = int(parts[0]) * 1024
    return values


def read_interface(proc_root: Path, interface: str) -> tuple[int, int]:
    for line in (proc_root / "net/dev").read_text().splitlines()[2:]:
        name, _, counters = line.partition(":")
        if name.strip() == interface:
            fields = counters.split()
            return int(fields[0]), int(fields[8])
    raise ValueError(f"network interface not found: {interface}")


class Sampler:
    def __init__(self, proc_root: Path, pid: int | None, interface: str | None,
                 monotonic_ns: Callable[[], int] = time.monotonic_ns,
                 page_size: int | None = None):
        self.proc_root = proc_root
        self.pid = pid
        self.interface = interface
        self.clock = monotonic_ns
        self.page_size = page_size or os.sysconf("SC_PAGE_SIZE")
        self.previous = None

    def sample(self) -> dict:
        now = self.clock()
        cpu, idle = read_cpu_ticks(self.proc_root)
        result = {"clock": "host_monotonic_ns", "monotonic_ns": now,
                  "system_cpu_ticks": cpu, "memory_bytes": read_memory(self.proc_root)}
        if self.pid is not None:
            ticks, rss = read_process(self.proc_root, self.pid, self.page_size)
            result["process"] = {"pid": self.pid, "cpu_ticks": ticks, "rss_bytes": rss}
        if self.interface:
            rx, tx = read_interface(self.proc_root, self.interface)
            result["network"] = {"interface": self.interface, "rx_bytes": rx, "tx_bytes": tx}
        if self.previous:
            elapsed_ns = now - self.previous["monotonic_ns"]
            if elapsed_ns <= 0:
                raise ValueError("monotonic clock did not advance")
            total_delta = cpu - self.previous["system_cpu_ticks"]
            result["interval"] = {"elapsed_ns": elapsed_ns}
            if total_delta > 0:
                # Linux proc/stat tick accounting includes idle. This is host-wide busy share.
                idle_before = self.previous["idle_ticks"]
                result["interval"]["system_cpu_busy_percent"] = round(
                    100 * (total_delta - min(total_delta, max(0, idle - idle_before))) / total_delta, 2)
            if self.pid is not None:
                pt = result["process"]["cpu_ticks"] - self.previous["process_cpu_ticks"]
                hz = os.sysconf("SC_CLK_TCK")
                result["interval"]["process_cpu_one_core_percent"] = round(100 * pt / (hz * elapsed_ns / 1e9), 2)
            if self.interface:
                result["interval"]["network_rx_bytes"] = result["network"]["rx_bytes"] - self.previous["rx_bytes"]
                result["interval"]["network_tx_bytes"] = result["network"]["tx_bytes"] - self.previous["tx_bytes"]
        prev = {"monotonic_ns": now, "system_cpu_ticks": cpu, "idle_ticks": idle}
        if self.pid is not None:
            prev["process_cpu_ticks"] = result["process"]["cpu_ticks"]
        if self.interface:
            prev["rx_bytes"], prev["tx_bytes"] = result["network"]["rx_bytes"], result["network"]["tx_bytes"]
        self.previous = prev
        return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pid", type=int, help="optional process ID")
    parser.add_argument("--interface", help="optional network interface")
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--samples", type=int, default=30)
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("resource sampling requires Linux /proc")
    if args.interval <= 0 or args.samples < 1:
        parser.error("interval must be positive and samples must be at least 1")
    sampler = Sampler(Path("/proc"), args.pid, args.interface)
    for index in range(args.samples):
        if index:
            time.sleep(args.interval)
        print(json.dumps(sampler.sample(), sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
