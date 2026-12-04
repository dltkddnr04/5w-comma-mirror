# WebRTC sender inactive installation transaction

This is a target-side placement tool for the optional WebRTC sender. It is
separate from `comma/provision.py` and does not modify the installed JPEG
preview, ZoomPilot checkout, renderer hook, account database, or OEM files.
It places an exact payload and its unit template under
`/data/5w-comma-mirror-webrtc`; it does **not** copy the unit to systemd's unit
directory, reload systemd, enable boot startup, or start a service. The sender
therefore remains inactive.

## Current readiness

No comma four target evidence has been collected for this installer. AGNOS
release `20.6`, `aarch64`, `/usr/local/venv/bin/python`, the `comma` UID,
primary GID/group and supplemental groups, `/data` filesystem behavior, unit
search path, ZoomPilot imports, and
the service account's V4L2 H.264 access are installer preconditions encoded
from the current proposed stage. They are **not verified device facts**. The
production CLI rejects synthetic evidence and mismatches. It must remain
unused until sanitized read-only target facts have been collected and reviewed.

The stage manifest is an unsigned integrity inventory. A digest supplied
independently can bind an install plan to exact bytes, but it is not a code
signature or proof of publisher identity. Obtain and review the expected
manifest and target-evidence digests over a trusted channel. The apply command
also requires the exact plan digest printed by the plan command. Neither hash
is a substitute for review or a protected release signature.

## Required target evidence

The JSON evidence input has a strict schema. It must be created from read-only
inspection of the intended, parked comma four and include the exact AGNOS
release and architecture, init system, ZoomPilot path and pinned commit,
service account UID, primary GID/group and supplemental groups, Python version
and imports, the canonical root-owned `systemctl` executable path and
SHA-256, `/data` filesystem and same-filesystem atomic rename result, systemd
unit search directory, and read-only H.264 V4L2 format/access probe under the
intended service account. The CLI checks that the running OS is Linux ARM64
and the local `comma` account UID/GID and groups match the reviewed evidence.
It resolves `systemctl` only from `/usr/bin/systemctl` or `/bin/systemctl`,
verifies the root-owned non-writable binary against the evidence digest, and
invokes it by absolute path with a minimal environment; it never resolves the
command through inherited `PATH`.
Do not include tokens, private keys, LAN IP addresses, camera data, or DM data.
The SHA-256 must be reviewed separately from the JSON file.

The code currently admits only the schema values listed in
`scripts/install_webrtc_sender.py`; a missing or changed target fact fails
closed. In particular, an AGNOS version or identity value should not be guessed
to make a plan pass. Update the compatibility contract only after collecting
target evidence and reviewing the systemd/runtime assumptions.

## Offline transaction tests

The real filesystem transaction implementation is shared with tests using a
temporary directory, synthetic bundle and an in-memory service boundary. The
tests cover first placement, update, preservation of private state and the
legacy JPEG tree, plan approval mismatch, unknown destination ownership,
tampered inputs, registered-service refusal, interruption and rollback,
and removal that retains private configuration. Tests replace subprocess
execution; they do not execute systemctl.

Recovery validates the journal and every active, backup, and candidate tree
against the recorded state digests, exact owned-file inventory, modes, and
owners before its first rename or unlink. The private directory must also
match its recorded UID/GID and mode; cleanup only removes the enumerated
project-owned files and empty directories. Unknown content or a partial
transaction without a trustworthy journal is left untouched for review.
An interruption during cleanup itself can leave an incomplete inventory;
automatic recovery then refuses further changes rather than deleting an
unverified tree. This case requires operator review, not an automatic retry.
Install, removal, and recovery take a non-blocking exclusive lock on the
`/data` directory descriptor, so a concurrent transaction fails closed
instead of racing filesystem state.

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_webrtc_sender_install -v
```

These are filesystem/software tests. They do not show that installation,
systemd, the service account, the capture hook, V4L2, or WebRTC works on AGNOS.

## Future operator sequence (not run here)

Once all target evidence and release provenance are reviewed, an operator can
stage the reviewed ARM64 sender, independently record the stage manifest
digest and evidence-file digest, select the next increasing version code, and
request an inactive plan:

```sh
python3 scripts/install_webrtc_sender.py plan \
  --stage /path/to/reviewed-stage \
  --manifest-sha256 '<independently reviewed manifest SHA-256>' \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --version-code 1
```

Only after reviewing the exact plan and its `approval_sha256`, the operator
would repeat the same inputs with `apply` and
`--approve-plan-sha256 '<exact plan approval SHA-256>'`. `recover` accepts the
reviewed evidence file and recovers an interrupted inactive transaction.
`plan-remove` and `remove` remove only the owned sender payload; they retain
`private/` as a mode-0700 tombstone so configuration is not silently erased.
There is intentionally no private-data purge operation in this tool.

All real CLI operations require Linux, a real `/data` directory with safe
ownership/mode, matching target evidence, a non-symlink bundle, and an
inactive/unregistered sender unit. `plan` and `plan-remove` are read-only;
`apply`, `remove` and `recover` require root and never invoke `sudo`. The
systemd check is read-only. An existing
or unknown destination, active/registered unit, symlink, unreviewed digest,
unsupported target, or unrecognized tree is refused before placement. No
real CLI operation was run during this change.

## Still required before activation or release

- Collect and review real target evidence while parked; confirm the `comma`
  account and its access to the existing UI socket and camera/encoder nodes.
- Verify the staged Python imports and target FFmpeg/V4L2 H.264 profile on the
  exact AGNOS build without starting ZoomPilot or affecting recordings.
- Review a trusted signed release bundle and maintain the production signing
  continuity; the current local stage is unsigned.
- Separately implement and review unit registration, enable/start readiness,
  DHCP rebinding and service health only after the target facts support them.
- Perform parked install/update/interruption rollback/removal and then Gen5W
  LAN, OEM overlay priority, decoder, resource and freshness acceptance.

Until those gates pass, this is an offline-tested inactive placement mechanism,
not a deployable or hardware-accepted installer.
