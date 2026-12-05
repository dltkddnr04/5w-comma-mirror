"""Compare a local static platform export with an explicitly supplied target.

This deliberately performs no discovery, device access, installation, or writes.
It compares declarations; it cannot authenticate where the export came from.
"""

import argparse
import json
from pathlib import Path
import re
import sys


MAX_MANIFEST_BYTES = 64 * 1024
TOP_KEYS = {"schema_version", "synthetic", "expected", "observed"}
COMMA_FIELDS = (
    "agnos_release", "architecture", "init_system", "service_account",
    "openpilot_root", "python_executable", "encoder_backend",
    "encoder_device_path", "encoder_driver", "encoder_card", "encoder_input_format",
    "encoder_output_format", "encoder_requested_profile", "encoder_requested_entropy",
    "encoder_available", "encoder_service_access", "encoder_max_sessions",
)
SAFE_TEXT = re.compile(r"[A-Za-z0-9._+/-]{1,160}\Z")
SAFE_ACCOUNT = re.compile(r"[a-z_][a-z0-9_-]{0,31}\Z")
SAFE_PATH = re.compile(r"/(?:[A-Za-z0-9._+-]+/)*[A-Za-z0-9._+-]+\Z")
ABIS = {"armeabi-v7a", "arm64-v8a", "x86", "x86_64"}
ARCHES = {"aarch64", "arm64", "armv7l", "x86_64", "i686"}
INIT_SYSTEMS = {"systemd", "upstart", "sysvinit", "openrc"}


def _object(value, label, allowed):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object")
    extra = set(value) - set(allowed)
    if extra:
        raise ValueError(f"{label} contains unsupported fields")
    return value


def _safe_string(value, label, pattern=SAFE_TEXT):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ValueError(f"{label} has invalid or unsafe format")
    return value


def _check_comma_value(field, value, label):
    if field in {"encoder_available", "encoder_service_access"}:
        if not isinstance(value, bool):
            raise ValueError(f"{label} must be boolean")
        return value
    if field == "encoder_max_sessions":
        if type(value) is not int or not 1 <= value <= 16:
            raise ValueError(f"{label} must be an observed positive bounded integer")
        return value
    if field == "architecture":
        if value not in ARCHES:
            raise ValueError(f"{label} has unsupported architecture notation")
        return value
    if field == "init_system":
        if value not in INIT_SYSTEMS:
            raise ValueError(f"{label} has unsupported init-system notation")
        return value
    if field == "service_account":
        return _safe_string(value, label, SAFE_ACCOUNT)
    if field in {"openpilot_root", "python_executable"}:
        return _safe_string(value, label, SAFE_PATH)
    if field == "encoder_device_path":
        checked = _safe_string(value, label, SAFE_PATH)
        if checked != "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1":
            raise ValueError(f"{label} is not the reviewed MSM VIDC device path")
        return checked
    expected = {
        "encoder_backend": {"msm-v4l2-helper"},
        "encoder_driver": {"msm_vidc_driver"},
        "encoder_card": {"msm_vidc_venc"},
        "encoder_input_format": {"NV12"},
        "encoder_output_format": {"H264"},
        "encoder_requested_profile": {"ConstrainedBaseline"},
        "encoder_requested_entropy": {"CAVLC"},
    }
    if field in expected:
        checked = _safe_string(value, label)
        if checked not in expected[field]:
            raise ValueError(f"{label} is incompatible with the reviewed MSM VIDC profile")
        return checked
    return _safe_string(value, label)


def evaluate(manifest):
    _object(manifest, "manifest", TOP_KEYS)
    if manifest.get("schema_version") != 1 or type(manifest.get("schema_version")) is not int:
        raise ValueError("schema_version must be integer 1")
    synthetic = manifest.get("synthetic")
    if not isinstance(synthetic, bool):
        raise ValueError("synthetic must be boolean")

    expected = _object(manifest.get("expected"), "expected", {"gen5w", "comma4"})
    observed = _object(manifest.get("observed"), "observed", {"gen5w", "comma4"})
    exp_android = _object(expected.get("gen5w", {}), "expected.gen5w", {"android_api_min", "abi_candidates"})
    obs_android = _object(observed.get("gen5w", {}), "observed.gen5w", {"android_api", "abi"})
    exp_comma = _object(expected.get("comma4", {}), "expected.comma4", set(COMMA_FIELDS))
    obs_comma = _object(observed.get("comma4", {}), "observed.comma4", set(COMMA_FIELDS))

    checks = []

    def add(name, expected_value, observed_value, present, match):
        status = "missing" if not present else ("match" if match else "incompatible")
        checks.append({"item": name, "status": status})

    api_min = exp_android.get("android_api_min")
    api = obs_android.get("android_api")
    if api_min is not None and (type(api_min) is not int or api_min < 1):
        raise ValueError("expected.gen5w.android_api_min must be a positive integer")
    if api is not None and (type(api) is not int or api < 1):
        raise ValueError("observed.gen5w.android_api must be a positive integer")
    add("Gen5W Android API", api_min, api, api_min is not None and api is not None,
        api is not None and api_min is not None and api >= api_min)

    candidates = exp_android.get("abi_candidates")
    abi = obs_android.get("abi")
    if candidates is not None:
        if (not isinstance(candidates, list) or not candidates or
                any(item not in ABIS for item in candidates) or len(candidates) != len(set(candidates))):
            raise ValueError("expected.gen5w.abi_candidates must be unique Android ABI names")
    if abi is not None and abi not in ABIS:
        raise ValueError("observed.gen5w.abi has invalid Android ABI notation")
    add("Gen5W ABI", candidates, abi, candidates is not None and abi is not None,
        abi is not None and candidates is not None and abi in candidates)

    for field in COMMA_FIELDS:
        e_present, o_present = field in exp_comma, field in obs_comma
        e_value = _check_comma_value(field, exp_comma[field], f"expected.comma4.{field}") if e_present else None
        o_value = _check_comma_value(field, obs_comma[field], f"observed.comma4.{field}") if o_present else None
        add(f"comma4 {field}", e_value, o_value, e_present and o_present,
            e_present and o_present and e_value == o_value)

    statuses = {item["status"] for item in checks}
    if "incompatible" in statuses:
        result = "incompatible"
    elif "missing" in statuses:
        result = "incomplete"
    elif synthetic:
        result = "synthetic-only"
    else:
        # Matching self-reported metadata is not independent compatibility evidence.
        result = "matches-input; hardware compatibility unverified"
    return {"result": result, "release_grade": False, "checks": checks,
            "note": "Static declarations only; provenance and runtime behavior are not verified."}


def load_manifest(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_MANIFEST_BYTES:
        raise ValueError("manifest must be a regular, non-symlink file no larger than 64 KiB")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("manifest is not valid UTF-8 JSON") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", help="pre-existing static JSON export; read only")
    args = parser.parse_args(argv)
    try:
        report = evaluate(load_manifest(args.manifest))
    except (OSError, ValueError) as exc:
        print(f"invalid evidence: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report["result"] in {"incompatible", "incomplete"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
