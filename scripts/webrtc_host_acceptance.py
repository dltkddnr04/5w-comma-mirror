#!/usr/bin/env python3
"""Verify source-only host evidence or assess a separately collected parked trace."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

if __package__:
    from .measure_resources import assess_performance
else:
    from measure_resources import assess_performance


ROOT = Path(__file__).resolve().parents[1]
LIFECYCLE_MARKERS = (
    "FeedSelectorModelTest: PASS",
    "ProductPaneGeometryTest: PASS",
    "DiscoveryLifecycleTest: PASS",
    "ProductConnectionTest: PASS",
    "ThumbnailPlanTest: PASS",
    "ViewerSessionTest: PASS",
)
PIXEL_MARKER = "THREE_FEED_H264_PIXELS_PASS feed_profiles=6 colors=red,green,blue"
EVIDENCE_MARKER = "HOST_ACCEPTANCE_EVIDENCE_PASS"
LIFECYCLE_MARKER = "HOST_LIFECYCLE_PASS"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def command_result(command, cwd, env=None):
    result = subprocess.run(command, cwd=cwd, env=env, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, check=False)
    return result.returncode, result.stdout


def check_ffmpeg():
    executable = shutil.which("ffmpeg")
    if not executable:
        raise ValueError("ffmpeg is required for the decoded-pixel acceptance test")
    status, output = command_result([executable, "-hide_banner", "-encoders"], ROOT)
    if status != 0 or not re.search(r"(?m)^\s*[A-Z.]{6}\s+libx264(?:\s|$)", output):
        raise ValueError("FFmpeg with the libx264 encoder is required; this lane never skips")
    version_status, version = command_result([executable, "-version"], ROOT)
    if version_status != 0:
        raise ValueError("Could not read the FFmpeg version")
    return executable, version.splitlines()[0]


def require_tests_ran(output, require_marker=False):
    matches = re.findall(r"(?m)^Ran (\d+) tests? in [^\n]+$", output)
    if len(matches) != 1 or int(matches[0]) != 1 or "skipped=" in output:
        raise ValueError("Decoded-pixel test did not execute exactly once without skips")
    if not re.search(r"(?m)^OK$", output):
        raise ValueError("Decoded-pixel test did not report an unskipped success")
    if require_marker and PIXEL_MARKER not in output:
        raise ValueError("Decoded-pixel success marker is missing")


def run(output_dir, android_jar):
    output_dir = Path(output_dir).resolve()
    android_jar = Path(android_jar).resolve()
    if output_dir.exists():
        raise ValueError("Evidence output directory must not already exist")
    if not android_jar.is_file():
        raise ValueError(f"Android platform jar not found: {android_jar}")
    ffmpeg, ffmpeg_version = check_ffmpeg()
    output_dir.mkdir(parents=True)
    try:
        lifecycle_cmd = ["bash", "android/webrtc-product/run-host.sh", str(android_jar)]
        lifecycle_code, lifecycle_output = command_result(lifecycle_cmd, ROOT)
        print(lifecycle_output, end="")
        if lifecycle_code != 0 or any(marker not in lifecycle_output for marker in LIFECYCLE_MARKERS):
            raise ValueError("Android 19 source lifecycle tests failed or omitted a required marker")
        lifecycle_output += LIFECYCLE_MARKER + "\n"
        (output_dir / "host-lifecycle.log").write_text(lifecycle_output, encoding="utf-8")
        print(LIFECYCLE_MARKER)

        pixels_cmd = [sys.executable, "-m", "unittest",
                      "android.product-ui-smoke.test_simultaneous_fixture", "-v"]
        pixels_code, pixels_output = command_result(pixels_cmd, ROOT)
        print(pixels_output, end="")
        if pixels_code != 0:
            raise ValueError("Three-feed H.264 fixture test failed")
        require_tests_ran(pixels_output)
        pixels_output += PIXEL_MARKER + "\n"
        (output_dir / "decoded-pixels.log").write_text(pixels_output, encoding="utf-8")
        print(PIXEL_MARKER)

        logs = {
            name: sha256((output_dir / name).read_bytes())
            for name in ("host-lifecycle.log", "decoded-pixels.log")
        }
        evidence = {
            "schemaVersion": 1,
            "kind": "source-host-acceptance",
            "status": "passed",
            "marker": EVIDENCE_MARKER,
            "lifecycleMarker": LIFECYCLE_MARKER,
            "releaseEligible": False,
            "hardwareAcceptance": "not-run",
            "ffmpeg": {"executable": ffmpeg, "version": ffmpeg_version, "encoder": "libx264"},
            "lifecycle": {"command": lifecycle_cmd, "exitCode": lifecycle_code,
                          "requiredMarkers": list(LIFECYCLE_MARKERS), "log": "host-lifecycle.log"},
            "decodedPixels": {"command": pixels_cmd, "exitCode": pixels_code, "testsRun": 1,
                              "testsSkipped": 0, "fixtureMarker": PIXEL_MARKER,
                              "feedProfiles": [f"{feed}/{profile}" for feed in ("ui", "wide", "narrow")
                                               for profile in ("primary", "secondary")],
                              "log": "decoded-pixels.log"},
            "logSha256": logs,
        }
        (output_dir / "host-acceptance.json").write_text(
            json.dumps(evidence, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        verify(output_dir / "host-acceptance.json")
        return evidence
    except Exception:
        shutil.rmtree(output_dir, ignore_errors=True)
        raise


def verify(evidence_path):
    evidence_path = Path(evidence_path).resolve()
    if not evidence_path.is_file() or evidence_path.stat().st_size > 65536:
        raise ValueError("Host acceptance evidence is missing or oversized")
    evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
    if (evidence.get("schemaVersion") != 1 or evidence.get("kind") != "source-host-acceptance"
            or evidence.get("status") != "passed" or evidence.get("marker") != EVIDENCE_MARKER
            or evidence.get("lifecycleMarker") != LIFECYCLE_MARKER
            or evidence.get("releaseEligible") is not False
            or evidence.get("hardwareAcceptance") != "not-run"):
        raise ValueError("Host acceptance evidence has an invalid identity or status")
    lifecycle = evidence.get("lifecycle", {})
    if (lifecycle.get("exitCode") != 0 or lifecycle.get("requiredMarkers") != list(LIFECYCLE_MARKERS)
            or lifecycle.get("log") != "host-lifecycle.log"):
        raise ValueError("Host lifecycle evidence is incomplete")
    pixels = evidence.get("decodedPixels", {})
    expected_profiles = [f"{feed}/{profile}" for feed in ("ui", "wide", "narrow")
                         for profile in ("primary", "secondary")]
    if (pixels.get("exitCode") != 0 or pixels.get("testsRun") != 1 or pixels.get("testsSkipped") != 0
            or pixels.get("fixtureMarker") != PIXEL_MARKER
            or pixels.get("feedProfiles") != expected_profiles or pixels.get("log") != "decoded-pixels.log"):
        raise ValueError("Three-feed pixel evidence is incomplete or was skipped")
    ffmpeg = evidence.get("ffmpeg", {})
    if ffmpeg.get("encoder") != "libx264" or not ffmpeg.get("version"):
        raise ValueError("FFmpeg/libx264 capability evidence is missing")
    hashes = evidence.get("logSha256", {})
    base = evidence_path.parent
    for name in ("host-lifecycle.log", "decoded-pixels.log"):
        path = base / name
        if not path.is_file() or path.stat().st_size == 0 or hashes.get(name) != sha256(path.read_bytes()):
            raise ValueError(f"Host acceptance log is missing or has changed: {name}")
    lifecycle_log = (base / "host-lifecycle.log").read_text(encoding="utf-8")
    if any(marker not in lifecycle_log for marker in LIFECYCLE_MARKERS):
        raise ValueError("Host lifecycle success markers are missing from the recorded output")
    if LIFECYCLE_MARKER not in lifecycle_log:
        raise ValueError("Host lifecycle evidence marker is missing from its recorded output")
    pixel_log = (base / "decoded-pixels.log").read_text(encoding="utf-8")
    require_tests_ran(pixel_log, require_marker=True)
    print(EVIDENCE_MARKER)
    return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    run_parser = sub.add_parser("run", help="run required host tests and write evidence")
    run_parser.add_argument("--android-jar", required=True)
    run_parser.add_argument("--output", required=True)
    verify_parser = sub.add_parser("verify", help="verify previously recorded host evidence")
    verify_parser.add_argument("--evidence", required=True)
    parked = sub.add_parser("assess-parked", help="check an offline performance JSONL trace")
    parked.add_argument("--trace", type=Path, required=True)
    parked.add_argument("--expected-apk-sha256", required=True)
    parked.add_argument("--expected-sender-sha256", required=True)
    args = parser.parse_args()
    try:
        if args.action == "run":
            run(args.output, args.android_jar)
        elif args.action == "verify":
            verify(args.evidence)
        else:
            result = assess_performance(args.trace, args.expected_apk_sha256, args.expected_sender_sha256)
            print(json.dumps(result, sort_keys=True, indent=2))
            return 0 if result["status"] == "passed" else 1
    except (OSError, ValueError, subprocess.SubprocessError, json.JSONDecodeError) as error:
        label = "Performance observation check" if args.action == "assess-parked" else "Host acceptance"
        parser.exit(1, f"{label} failed: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
