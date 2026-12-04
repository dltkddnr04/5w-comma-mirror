#!/usr/bin/env python3
"""Pair local sender/CMIP observations without attributing receiver or display latency."""

import argparse
from collections import defaultdict
import json
from pathlib import Path
import re


FEEDS = ("ui", "wide", "narrow")
PROFILES = ("primary", "secondary")
EPOCH = re.compile(r"[0-9a-f]{12}4[0-9a-f]{3}[89ab][0-9a-f]{15}\Z")
STAGES = ("capture_admitted", "encoded_for_dispatch", "bridge_cmip_received")
MAX_EVENTS = 4096


def _natural(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("invalid event counter or timestamp")
    return value


def _load(path, participant):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError(f"{participant} trace missing or oversized")
    with path.open("rb") as stream:
        first = stream.readline(1025)
        if len(first) > 1024:
            raise ValueError(f"{participant} trace header oversized")
        header = json.loads(first)
        if (not isinstance(header, dict) or header.get("kind") != "local-frame-trace"
                or type(header.get("schema")) is not int or header["schema"] != 1
                or header.get("participant") != participant):
            raise ValueError(f"{participant} trace header invalid")
        expected = _natural(header.get("event_count"))
        if expected > MAX_EVENTS:
            raise ValueError(f"{participant} trace event limit exceeded")
        rows = []
        for _ in range(expected):
            line = stream.readline(1025)
            if not line or len(line) > 1024:
                raise ValueError(f"{participant} trace has missing or oversized rows")
            rows.append(json.loads(line))
        if stream.read(1):
            raise ValueError(f"{participant} trace contains undeclared rows")
    return header, rows


def _milliseconds(values):
    values.sort()
    return {f"p{p}_ms": round(values[(len(values) * p + 99) // 100 - 1] / 1e6, 3)
            for p in (50, 95, 99)}


def summarize(directory, expected=()):
    dispatcher, dispatched = _load(directory / "dispatcher.jsonl", "dispatcher")
    bridge, received = _load(directory / "bridge.jsonl", "cmip-bridge")
    if type(dispatcher.get("synthetic")) is not bool:
        raise ValueError("dispatcher provenance is missing")
    synthetic = dispatcher["synthetic"]
    sources = {"dispatcher": dispatched, "cmip-bridge": received}
    frames = defaultdict(dict)
    stage_fields = {"stage", "feed", "profile", "epoch", "sequence", "captured_ns",
                    "source_clock", "observed_ns", "observed_clock"}
    for participant, rows in sources.items():
        for row in rows:
            if not isinstance(row, dict) or set(row) != stage_fields:
                raise ValueError("unexpected frame trace fields")
            feed, profile, epoch = row["feed"], row["profile"], row["epoch"]
            stage, stamp = row["stage"], row["source_clock"]
            if (feed not in FEEDS or profile not in PROFILES or not isinstance(epoch, str) or not EPOCH.fullmatch(epoch)
                    or stage not in (STAGES[:2] if participant == "dispatcher" else STAGES[2:])
                    or stamp not in ("monotonic_ns", "boottime_ns")):
                raise ValueError("invalid frame identity, stage or source clock")
            expected_clock = ("bridge.process_elapsed_ns" if participant == "cmip-bridge"
                              else ("fixture.sender.monotonic_ns" if synthetic else "sender." + stamp))
            if row["observed_clock"] != expected_clock:
                raise ValueError("unexpected observation clock")
            seq, captured, observed = map(_natural, (row["sequence"], row["captured_ns"], row["observed_ns"]))
            if captured == 0 or (stage == STAGES[0] and observed != captured):
                raise ValueError("capture clock disagrees with the observation")
            frame = frames[(feed, profile, epoch, seq)]
            if stage in frame:
                raise ValueError("duplicate observation for one stage and frame identity")
            frame[stage] = (captured, stamp, observed)
    groups = {}
    timings = defaultdict(list)
    complete_profiles = set()
    for (feed, profile, epoch, _), frame in frames.items():
        if len({value[:2] for value in frame.values()}) != 1:
            raise ValueError("source clock or capture stamp changed across the same frame identity")
        key = feed, profile, epoch
        group = groups.setdefault(key, dict(feed=feed, profile=profile, epoch=epoch, complete=0,
                                            missing={stage: 0 for stage in STAGES}))
        for stage in STAGES:
            if stage not in frame:
                group["missing"][stage] += 1
        if len(frame) != len(STAGES):
            continue
        elapsed = frame[STAGES[1]][2] - frame[STAGES[0]][2]
        if elapsed < 0:
            raise ValueError("encoder observation precedes source capture")
        timings[key].append(elapsed)
        group["complete"] += 1
        complete_profiles.add(f"{feed}/{profile}")
    for key, group in groups.items():
        group["capture_to_encoder_packet"] = (
            {"samples": len(timings[key]), **_milliseconds(timings[key])} if timings[key] else None)
    dropped = {name: _natural(header.get("dropped")) for name, header in
               (("dispatcher", dispatcher), ("cmip-bridge", bridge))}
    if type(dispatcher.get("exit_code")) is not int:
        raise ValueError("dispatcher shutdown status is missing")
    missing_profiles = sorted(set(expected) - complete_profiles)
    usable = bool(complete_profiles) and not missing_profiles and not any(dropped.values()) and dispatcher["exit_code"] == 0
    return {
        "kind": "local-frame-observation-summary", "synthetic": synthetic,
        "status": ("incomplete" if not usable
                   else "observed-with-missing-frames" if any(any(g["missing"].values()) for g in groups.values())
                   else "observed"),
        "missing_required_feed_profiles": missing_profiles, "recorder_dropped": dropped,
        "groups": [groups[key] for key in sorted(groups)], "receiver_and_display": "not-observed",
        "hardwareAcceptance": "not-assessed", "releaseEligible": False,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--expect", action="append", default=[], choices=[
        f"{feed}/{profile}" for feed in FEEDS for profile in PROFILES])
    args = parser.parse_args()
    try:
        result = summarize(args.directory, args.expect)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Local pipeline observations rejected: {error}\n")
    print(json.dumps(result, sort_keys=True, indent=2))
    return 1 if result["status"] == "incomplete" else 0


if __name__ == "__main__":
    raise SystemExit(main())
