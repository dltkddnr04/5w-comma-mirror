# Static compatibility evidence

`python3 scripts/static_compatibility_evidence.py /path/to/export.json` reads
one existing UTF-8 JSON file and prints a checklist. It makes no network,
device, install, or filesystem-write calls. The report omits observed values.
Exit status is 0 for a complete comparison, 1 for missing/conflicting fields,
and 2 for malformed or unsafe input.

The manifest is a comparison supplied by the operator, not a trusted profile.
The following values are illustrative only and the sample is explicitly
synthetic; it must not be used as device evidence:

```json
{
  "schema_version": 1,
  "synthetic": true,
  "expected": {
    "gen5w": {"android_api_min": 19, "abi_candidates": ["armeabi-v7a"]},
    "comma4": {
      "agnos_release": "20.6",
      "architecture": "aarch64",
      "init_system": "systemd",
      "service_account": "comma",
      "openpilot_root": "/data/openpilot",
      "python_executable": "/usr/local/venv/bin/python",
      "encoder_backend": "v4l2",
      "encoder_format": "h264",
      "encoder_available": true
    }
  },
  "observed": {
    "gen5w": {"android_api": 19, "abi": "armeabi-v7a"},
    "comma4": {
      "agnos_release": "20.6",
      "architecture": "aarch64",
      "init_system": "systemd",
      "service_account": "comma",
      "openpilot_root": "/data/openpilot",
      "python_executable": "/usr/local/venv/bin/python",
      "encoder_backend": "v4l2",
      "encoder_format": "h264",
      "encoder_available": true
    }
  }
}
```

Use only a static, non-secret export. Unknown fields are rejected, including
credentials and identifiers. The CLI compares each observed value with the
explicit expected value; it does not decide that an expected profile is
authoritative or that a source is genuine. Even a complete non-synthetic match
is reported as “hardware compatibility unverified.” A synthetic manifest is
always marked `synthetic-only` and is never release-grade. Do not add device
serials, addresses, credentials, camera/driver data, or CAN data to an export.

The expected AGNOS service layout and encoder capability still need parked,
read-only target evidence. This checklist does not install, start, or test a
service or encoder.
