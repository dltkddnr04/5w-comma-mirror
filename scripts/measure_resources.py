#!/usr/bin/env python3
"""Read-only Linux resource sampler. Emits one JSON object per sample."""

from __future__ import annotations

import argparse
import json
import math
import re
import os
import sys
from pathlib import Path
import time
from typing import Callable


def read_cpu_ticks(proc_root: Path) -> tuple[int, int]:
    fields = [int(value) for value in (proc_root / "stat").read_text().splitlines()[0].split()[1:]]
    # Guest ticks are already included in user and nice.
    return sum(fields[:8]), sum(fields[3:5])


def read_process(proc_root: Path, pid: int, page_size: int) -> tuple[int, int, int]:
    raw = (proc_root / str(pid) / "stat").read_text()
    # comm is parenthesized and may itself contain spaces or parentheses.
    tail = raw[raw.rfind(")") + 2 :].split()
    cpu_ticks = int(tail[11]) + int(tail[12])
    rss_bytes = max(0, int(tail[21])) * page_size
    return cpu_ticks, rss_bytes, int(tail[19])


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
        result = {"kind": "linux-host-resource-sample", "schema": 1,
                  "clock": "host_monotonic_ns", "monotonic_ns": now,
                  "system_cpu_ticks": cpu, "memory_bytes": read_memory(self.proc_root)}
        if self.pid is not None:
            ticks, rss, started = read_process(self.proc_root, self.pid, self.page_size)
            result["process"] = {"pid": self.pid, "start_ticks": started, "cpu_ticks": ticks, "rss_bytes": rss}
        if self.interface:
            rx, tx = read_interface(self.proc_root, self.interface)
            result["network"] = {"interface": self.interface, "rx_bytes": rx, "tx_bytes": tx}
        if self.previous:
            elapsed_ns = now - self.previous["monotonic_ns"]
            if elapsed_ns <= 0:
                raise ValueError("monotonic clock did not advance")
            total_delta = cpu - self.previous["system_cpu_ticks"]
            result["interval"] = {"elapsed_ns": elapsed_ns}
            idle_delta = idle - self.previous["idle_ticks"]
            if total_delta < 0 or not 0 <= idle_delta <= total_delta:
                raise ValueError("system CPU counters reset or are inconsistent")
            if total_delta > 0:
                result["interval"]["system_cpu_busy_percent"] = round(
                    100 * (total_delta - idle_delta) / total_delta, 2)
            if self.pid is not None:
                pt = result["process"]["cpu_ticks"] - self.previous["process_cpu_ticks"]
                if pt < 0 or started != self.previous["process_start_ticks"]:
                    raise ValueError("process CPU counter reset or PID was reused")
                hz = os.sysconf("SC_CLK_TCK")
                result["interval"]["process_cpu_one_core_percent"] = round(100 * pt / (hz * elapsed_ns / 1e9), 2)
            if self.interface:
                result["interval"]["network_rx_bytes"] = result["network"]["rx_bytes"] - self.previous["rx_bytes"]
                result["interval"]["network_tx_bytes"] = result["network"]["tx_bytes"] - self.previous["tx_bytes"]
                if min(result["interval"]["network_rx_bytes"], result["interval"]["network_tx_bytes"]) < 0:
                    raise ValueError("network byte counters reset")
        prev = {"monotonic_ns": now, "system_cpu_ticks": cpu, "idle_ticks": idle}
        if self.pid is not None:
            prev["process_cpu_ticks"] = result["process"]["cpu_ticks"]
            prev["process_start_ticks"] = result["process"]["start_ticks"]
        if self.interface:
            prev["rx_bytes"], prev["tx_bytes"] = result["network"]["rx_bytes"], result["network"]["tx_bytes"]
        self.previous = prev
        return result


_NS = 1_000_000_000
_MAX_TRACE_BYTES = 16 * 1024 * 1024
_MAX_RECORD_BYTES = 4096
_MAX_I64 = 2**63 - 1
_STAGES = {
    "capture": {"sender.monotonic_ns", "sender.boottime_ns"},
    "encode": {"sender.monotonic_ns", "sender.boottime_ns"},
    "receive": {"viewer.monotonic_ns"},
    "display": {"viewer.monotonic_ns"},
}
_FEEDS = ("ui", "wide", "narrow")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _read_trace(path):
    """Read only bounded line-oriented observations, never private footage."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size > _MAX_TRACE_BYTES:
        raise ValueError("trace is missing or exceeds the size limit")
    total = 0
    with path.open("rb") as stream:
        while True:
            line = stream.readline(_MAX_RECORD_BYTES + 1)
            if not line:
                return
            total += len(line)
            if len(line) > _MAX_RECORD_BYTES or total > _MAX_TRACE_BYTES:
                raise ValueError("trace record or total size exceeds the limit")
            try:
                value = json.loads(line, object_pairs_hook=_unique_object)
            except (UnicodeError, RecursionError) as error:
                raise ValueError("invalid trace JSON encoding or nesting") from error
            if not isinstance(value, dict):
                raise ValueError("trace records must be JSON objects")
            yield value


def _fields(row, names):
    if row.keys() != set(names.split()):
        raise ValueError("unexpected or missing fields in trace record")


def _whole(value, low=0, high=_MAX_I64):
    if type(value) is not int or not low <= value <= high:
        raise ValueError("measurement integer is missing or out of range")
    return value


def _fingerprint(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value):
        raise ValueError("candidate fingerprints must be exact SHA-256 digests")
    return value


def _token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", value):
        raise ValueError("invalid observation epoch")
    return value


def _latency(values):
    ordered = sorted(values)
    def percentile(p):
        return round(ordered[(len(ordered) * p + 99) // 100 - 1] / 1e6, 3)
    return {"samples": len(ordered), "p50_ms": percentile(50), "p95_ms": percentile(95),
            "p99_ms": percentile(99), "max_ms": percentile(100)}


def assess_performance(path, expected_apk, expected_sender):
    """Check evidence completeness and thresholds, without awarding a release gate."""
    records = iter(_read_trace(path))
    header = next(records, None)
    if header is None:
        raise ValueError("trace has no header")
    _fields(header, "type schema provenance apk_sha256 sender_sha256 mode primary_feed physical")
    if header["type"] != "performance-trace" or _whole(header["schema"], 1, 1) != 1:
        raise ValueError("unknown performance trace schema")
    if header["provenance"] not in ("synthetic", "parked-operator-observed"):
        raise ValueError("unknown performance trace provenance")
    if (_fingerprint(header["apk_sha256"]) != _fingerprint(expected_apk)
            or _fingerprint(header["sender_sha256"]) != _fingerprint(expected_sender)):
        raise ValueError("trace artifacts do not match the independently supplied candidate fingerprints")
    primary = header["primary_feed"]
    if primary not in _FEEDS or header["mode"] not in ("single", "multiview"):
        raise ValueError("unknown public feed or viewing mode")
    feeds = (primary,) if header["mode"] == "single" else _FEEDS
    windows = {}
    frames = {(feed, stage): [] for feed in feeds for stage in _STAGES}
    physical_times = {feed: [] for feed in feeds}
    last_viewer_frame = {}
    limits = header["physical"]
    if limits is not None:
        if not isinstance(limits, dict):
            raise ValueError("invalid physical capture plan")
        _fields(limits, "method camera_rate_num camera_rate_den extra_uncertainty_ns events_per_feed")
        if limits["method"] != "single-calibrated-camera":
            raise ValueError("physical timing requires one calibrated camera clock")
        rate_num = _whole(limits["camera_rate_num"], 1, 1_000_000)
        rate_den = _whole(limits["camera_rate_den"], 1, 10_000)
        if not 120 * rate_den <= rate_num <= 2000 * rate_den:
            raise ValueError("physical camera rate must be calibrated within 120–2000 FPS")
        uncertainty = _whole(limits["extra_uncertainty_ns"], 0, 100_000_000)
        expected_events = _whole(limits["events_per_feed"], 30, 10_000)

    for row in records:
        kind = row.get("type")
        if kind == "physical-transition":
            _fields(row, "type feed marker source_frame viewer_frame")
            if limits is None or not isinstance(row["feed"], str) or row["feed"] not in feeds:
                raise ValueError("physical transition has no matching observation plan")
            observed = physical_times[row["feed"]]
            marker = _whole(row["marker"], 1, expected_events)
            source = _whole(row["source_frame"])
            viewer = None if row["viewer_frame"] is None else _whole(row["viewer_frame"])
            if marker != len(observed) + 1 or (observed and source <= observed[-1][0]):
                raise ValueError("physical source markers are missing, duplicated or unordered")
            if viewer is not None:
                if source > viewer or viewer <= last_viewer_frame.get(row["feed"], -1):
                    raise ValueError("physical viewer clock or matched transition order is invalid")
                last_viewer_frame[row["feed"]] = viewer
            observed.append((source, viewer))
            continue
        if kind not in ("stage-window", "stage-frame"):
            raise ValueError("unknown observation type")
        _fields(row, "type feed stage clock epoch " + ("begin_ns end_ns" if kind == "stage-window"
                                                       else "sequence observed_ns"))
        feed, stage, clock = row["feed"], row["stage"], row["clock"]
        if not isinstance(feed, str) or feed not in feeds or not isinstance(stage, str) or stage not in _STAGES:
            raise ValueError("observation contains an inactive feed or unknown stage")
        if not isinstance(clock, str) or clock not in _STAGES[stage]:
            raise ValueError("observation has the wrong host or clock domain")
        key = (feed, stage)
        epoch = _token(row["epoch"])
        if kind == "stage-window":
            begin = _whole(row["begin_ns"])
            end = _whole(row["end_ns"])
            if key in windows or not 10 * _NS <= end - begin <= 600 * _NS:
                raise ValueError("each stage requires one independent 10–600 second window")
            windows[key] = (clock, epoch, begin, end)
        else:
            if key not in windows or windows[key][:2] != (clock, epoch):
                raise ValueError("frame has no matching stage window, clock or epoch")
            _, _, begin, end = windows[key]
            observed_at = _whole(row["observed_ns"], begin, end - 1)
            sequence = _whole(row["sequence"])
            track = frames[key]
            if track and (sequence <= track[-1][0] or observed_at <= track[-1][1]):
                raise ValueError("stage reports repeated or backward frame evidence")
            track.append((sequence, observed_at))

    ok = True
    performance = {}
    for feed in feeds:
        target = 20 if feed == primary else 5
        stages = {}
        for stage in _STAGES:
            key = (feed, stage)
            if key not in windows:
                stages[stage] = {"status": "missing-window"}
                ok = False
                continue
            _, _, begin, end = windows[key]
            times = [timestamp for _, timestamp in frames[key]]
            edges = [begin, *times, end]
            gap = max(b - a for a, b in zip(edges, edges[1:]))
            one_second_counts = [0] * ((end - begin) // _NS)
            for timestamp in times:
                second = (timestamp - begin) // _NS
                if second < len(one_second_counts):
                    one_second_counts[second] += 1
            minimum_second = min(one_second_counts)
            passed = (len(times) * _NS >= target * (end - begin)
                      and gap * target <= 2 * _NS and minimum_second >= target - 1)
            ok &= passed
            stages[stage] = {"status": "pass" if passed else "below-floor-or-stalled",
                             "frames": len(times), "fps": round(len(times) * _NS / (end - begin), 3),
                             "min_frames_in_full_second": minimum_second,
                             "max_gap_ms": round(gap / 1e6, 3), "window_ns": end - begin,
                             "frame_interval": (_latency([b - a for a, b in zip(times, times[1:])])
                                                if len(times) > 1 else None)}

        parts = {}
        for start, end in (("capture", "encode"), ("receive", "display")):
            first, last = (feed, start), (feed, end)
            if first not in windows or last not in windows:
                parts[f"{start}_to_{end}"] = {"status": "missing-window"}
                ok = False
                continue
            if windows[first][:2] != windows[last][:2]:
                parts[f"{start}_to_{end}"] = {"status": "clock-or-epoch-mismatch"}
                ok = False
                continue
            source_by_seq = dict(frames[first])
            matched = [(t - source_by_seq[seq]) for seq, t in frames[last] if seq in source_by_seq]
            denominator = len(frames[last])
            if not matched or len(matched) != denominator or min(matched) < 0:
                parts[f"{start}_to_{end}"] = {"status": "missing-or-negative-frame-pairs",
                                             "matched": len(matched), "observed": denominator}
                ok = False
                continue
            parts[f"{start}_to_{end}"] = {"status": "measured", **_latency(matched)}

        encoded, received = (feed, "encode"), (feed, "receive")
        if encoded not in windows or received not in windows:
            linkage = {"status": "missing-window"}
        elif windows[encoded][1] != windows[received][1]:
            linkage = {"status": "source-epoch-mismatch"}
        else:
            sender_ids = {seq for seq, _ in frames[encoded]}
            receiver_ids = {seq for seq, _ in frames[received]}
            linkage = {"status": "matched" if receiver_ids and receiver_ids <= sender_ids else "unmatched-frame-ids",
                       "matched": len(receiver_ids & sender_ids), "observed": len(receiver_ids)}
        # Header IDs prove linkage of observations only. Capture and receiver
        # clocks belong to different devices, so this has no latency value.
        ok &= linkage["status"] == "matched"

        if limits is None:
            physical = {"status": "not-measured"}
            ok = False
        else:
            observed = physical_times[feed]
            matched = [(b - a) for a, b in observed if b is not None]
            physical = {"expected": expected_events, "observed": len(observed), "matched": len(matched)}
            if len(observed) != expected_events or len(matched) != expected_events:
                physical["status"] = "incomplete"
                ok = False
            else:
                nominal = [ticks * rate_den * _NS // rate_num for ticks in matched]
                upper = [((ticks + 1) * rate_den * _NS + rate_num - 1) // rate_num + uncertainty
                         for ticks in matched]
                passed = max(upper) <= 100_000_000
                ok &= passed
                physical.update(status="pass" if passed else "over-100ms",
                                difference=_latency(nominal), conservative_upper=_latency(upper))
        performance[feed] = {"target_fps": target, "stages": stages, "stream_intervals": parts,
                             "encoded_to_received_linkage": linkage, "physical_source_to_display": physical}

    return {"kind": "performance-observation-check", "schema": 1, "provenance": header["provenance"],
            "status": "passed" if ok else "not-passed", "hardwareAcceptance": "not-assessed",
            "releaseEligible": False, "apk_sha256": expected_apk, "sender_sha256": expected_sender,
            "mode": header["mode"], "primary_feed": primary, "feeds": performance}

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pid", type=int, help="optional process ID")
    parser.add_argument("--interface", help="optional network interface")
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--samples", type=int, default=30)
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("resource sampling requires Linux /proc")
    if (not math.isfinite(args.interval) or args.interval <= 0 or not 1 <= args.samples <= 100_000
            or (args.pid is not None and args.pid <= 0)):
        parser.error("use a finite positive interval and PID, and 1..100000 samples")
    sampler = Sampler(Path("/proc"), args.pid, args.interface)
    for index in range(args.samples):
        if index:
            time.sleep(args.interval)
        try:
            print(json.dumps(sampler.sample(), sort_keys=True), flush=True)
        except (OSError, ValueError, IndexError) as error:
            parser.exit(1, f"Resource sample unavailable: {error}\n")


if __name__ == "__main__":
    main()
