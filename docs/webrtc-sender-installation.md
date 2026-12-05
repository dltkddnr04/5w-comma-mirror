# WebRTC sender inactive installation transaction

## Single-download CI bundle

The trusted-main `webrtc-sender-stage-unsigned` artifact includes
`comma-mirror-webrtc-sender-installer-unsigned.tar.gz`. It bundles the
installer, its Python modules, the exact inactive ARM64 payload, hook helpers,
and this guide. The artifact-level `SHA256SUMS` covers the archive and
`SENDER-BUNDLE-MANIFEST-SHA256` is the bundle's canonical-manifest digest.
These are integrity values, not signatures. Obtain the artifact and expected
manifest digest from the reviewed CI run over a trusted channel; never accept
a digest merely because it came from the same untrusted archive.

Check the archive against its independently obtained SHA-256 **before**
extracting or executing anything. On AGNOS:

```sh
printf '%s  %s\n' '<independently reviewed archive SHA-256>' \
  comma-mirror-webrtc-sender-installer-unsigned.tar.gz | sha256sum -c -
# Continue only if the archive check reports OK.
tar -xzf comma-mirror-webrtc-sender-installer-unsigned.tar.gz
cd comma-mirror-webrtc-sender
./install.sh verify '<independently reviewed bundle manifest SHA-256>'
```

The real commands below need separately collected, reviewed target evidence.
`plan-install` remains an inactive-only placement path. Normal `install`
places the exact sender without registering or starting a service, enabling
boot, or touching the prior preview. For a clean WebRTC first install, the
preferred parked-test path below makes one combined reviewed plan for payload,
the exact pinned capture hook, manual registration/start, and bounded local
readiness. It needs a pre-created owner-only enrollment directory; the bundle
does not generate or contain a certificate, key, bearer, or LAN configuration.

Prepare this local directory without printing its contents:

```text
<enrollment-dir>/                 mode 0700; root or comma owned
└── private/                      mode 0700; same owner
    ├── lan.json                  mode 0600
    ├── cert.pem                  mode 0600
    └── key.pem                   mode 0600
```

`lan.json` must use the exact reviewed private interface/subnet and refer to
`private/cert.pem` and `private/key.pem`. The plan reports only a digest of
these files; it never prints their contents. First review the combined plan,
then pass its exact digest once to the single run command:

```sh
./install.sh plan-parked-run '<bundle-manifest SHA-256>' \
  --target-evidence /path/to/reviewed-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --version-code 1 --enrollment-dir /path/to/private-enrollment

sudo ./install.sh parked-run '<bundle-manifest SHA-256>' \
  --target-evidence /path/to/reviewed-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --version-code 1 --enrollment-dir /path/to/private-enrollment \
  --approve-plan-sha256 '<exact combined plan SHA-256>'
```

This combined action accepts only a clean first WebRTC install. It places the
payload, copies only the three bounded owner-only enrollment files, installs
the exact pinned hook when absent, registers the project unit for this boot
only, starts it manually, and waits at most 30 seconds for the loopback
readiness API and local CMIP publisher connection. The readiness result does
not claim camera capture, encoded frames, browser playback, or a displayed
image. Boot enablement is always false. A newly installed hook is not applied
to an already-running renderer process; the installer never restarts that
process. If needed, use the supported parked UI lifecycle separately.

If a phase fails, the flow stops/unregisters the exact project unit, restores
the renderer hook only when this run installed it, and removes only the fresh
project payload. It retains the private enrollment for operator recovery. If
recovery itself cannot verify ownership, the status/recovery commands leave
unknown files untouched and report the remaining state. Re-running the same
completed first-install command is a no-op only when version, bundle,
evidence, enrollment digest, hook, and active manual-only unit all match; any
other existing install is refused rather than replaced by this flow.

If a failed first run rolled the payload back but retained the private
enrollment tombstone, the exact same bundle/version/evidence may be planned
again only when the retained enrollment digest matches the prior transaction.
Review a new plan and approve its new digest; do not reuse the old plan digest
or copy credentials into the bundle. Any mismatch remains a hard refusal.

For separately reviewed inactive placement or later updates, `plan-install`
and `install` remain available. Their plan approval digest must match the
exact plan output:

```sh
sudo ./install.sh plan-install '<bundle SHA-256>' \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --version-code 1
sudo ./install.sh install '<bundle SHA-256>' \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --version-code 1 --approve-plan-sha256 '<exact install plan SHA-256>'
```

The capture hook has its own dry-run and approval digest. It changes only the
exact pinned renderer blob and the three matching helper paths. The command
rechecks the target evidence and running AGNOS identity; repeating an install
on the already-correct hook is a no-op:

```sh
./install.sh hook-status '<bundle SHA-256>' \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>'
sudo ./install.sh hook-plan-install '<bundle SHA-256>' \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>'
sudo ./install.sh hook-install '<bundle SHA-256>' \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --approve-plan-sha256 '<exact hook plan SHA-256>'
```

The hook command does not restart the UI process. Use only the normal supported
parked UI lifecycle. To restore the original renderer, review
`hook-plan-remove` and apply `hook-remove` with that exact plan digest. A
changed renderer/helper, symlink, or unknown content blocks both paths.

Manual start is a separate parked-test decision. Review its plan and explicitly
approve only after compatibility and operator preconditions are met:

```sh
sudo ./install.sh plan-start '<bundle SHA-256>' \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>'
sudo ./install.sh start '<bundle SHA-256>' \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --approve-plan-sha256 '<exact activation plan SHA-256>'
```

`status`, `plan-stop`/`stop`, `plan-uninstall`/`uninstall`, and `recover` use the
same bundle digest and evidence arguments. Stop and removal remain scoped to
the exact project-owned unit and payload. The entry point does not invoke
`sudo`; the operator supplies it only for target-side mutation. There is no
boot-enable command. CI runs the same bundled installer transaction code
against a temporary fake root and in-memory service boundary; that rehearsal
is synthetic software evidence and never target acceptance.

This is the target-side installation tool for the WebRTC-only sender. Normal
placement does not modify ZoomPilot source, existing system accounts, or OEM
files. The separately approved hook action changes only the exact pinned
renderer hook and its owned helpers. It does not discover or remove files from
another application or older installation; unowned paths are preserved or
cause a collision refusal.
Normal placement only puts an exact payload and disabled-by-default unit
template under `/data/5w-comma-mirror-webrtc`; it does not register, reload,
enable, or start a service. The project unit is written only to
`/run/systemd/system`, which systemd documents as a system-unit search path
([`systemd.unit`](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html#System%20Unit%20Search%20Path)).
Before any registration, the runtime adapter requires one writable `/run`
`tmpfs` mount and a writable effective mount for `/run/systemd/system` on the
same filesystem. This fails closed if the target does not provide the volatile
path; it does not remount `/` or write `/etc`. The unit does not persist across
reboot. Explicit activation remains manual-only and never enables boot
startup. No real activation was performed here.

## Current readiness

Owner-provided read-only target observations for the named comma four report
AGNOS 20.6 / Ubuntu 24.04.5, Linux 4.9.103, AArch64, Python 3.12.3, ZoomPilot
commit `62258a0d7ca1cbcf2267013bf2f77319fddb3ba0`, `comma` UID 1000, and video
GID 44. As UID 1000, `O_RDONLY` V4L2 `QUERYCAP` and `ENUM_FMT` reportedly
succeeded on `/dev/video33` (`msm_vidc_driver` / `msm_vidc_venc`) and listed
raw NV12 plus encoded H.264. The same report says glibc 2.39, `/data` ext4
read/write, and `/etc` on a read-only ext4 root. The renderer matched the
pristine pinned blob and the three capture-hook helpers were absent. These are
operator-supplied observations; this code change did not access the target.

They do not prove `/data` write/atomic-rename behavior, the effective service
supplementary groups, systemd binary/path identity, exact service Python
imports, `/run/systemd/system` runtime ownership/writability, negotiated V4L2
formats/controls, emitted constrained-baseline/CAVLC SPS, encoder session
capacity, or coexistence with recording. No actual encode or stream was
reported. The production CLI still requires the full strict evidence object
and rejects synthetic evidence. Do not promote an owner observation into an
unmeasured field or treat listed `ENUM_FMT` formats as proof of a working
stream.

The stage manifest is an unsigned integrity inventory. A digest supplied
independently can bind an install plan to exact bytes, but it is not a code
signature or proof of publisher identity. Obtain and review the expected
manifest and target-evidence digests over a trusted channel. The apply command
also requires the exact plan digest printed by the plan command. Neither hash
is a substitute for review or a protected release signature.

## Required target evidence

### Read-only collection report

The bundled `scripts/collect_webrtc_target_evidence.py` prints a diagnostic
JSON report to stdout; it does not create an installer evidence file. Run it
on the intended target from the reviewed bundle when convenient:

```sh
python3 scripts/collect_webrtc_target_evidence.py
```

The report identifies every field in the installer's strict target-evidence
schema and labels it `measured`, `unknown`, or `missing`, with a short reason.
Its outer schema is deliberately different from the installer's schema and
always states `installer_evidence_eligible: false`; passing the report to the
installer must fail. It does not invoke subprocesses or access the network,
open a V4L device, import or run ZoomPilot modules, query/change systemd, probe
writability, or write a file. It does not print local network addresses,
private configuration, keys, frames, or logs.

Read-only facts such as OS distribution release/architecture, local account
records, executable metadata/digest, and filesystem type may be measured. An
Ubuntu `VERSION_ID` is not treated as the AGNOS release, and local group-file
memberships are not treated as proof of the running service's effective
supplementary groups. The collector does not execute the service Python or
import ZoomPilot modules; interpreter version and runtime importability remain
unknown. `/data` writability and same-filesystem rename behavior require writes,
so they stay `unknown`. MSM VIDC availability, `QUERYCAP`, negotiated NV12/H.264 formats, constrained
baseline/CAVLC output, service-account access and session capacity require a
separately approved parked device check; they also stay `unknown`. The
collector does not turn expected values or path existence into observed
hardware evidence.

Use this report to identify what remains to be collected, not as the file
passed to `--target-evidence`. A real evidence file must be assembled from
independently reviewed observations using the exact schema below, with no
unknown fields. The target-evidence SHA-256 and each approval plan digest must
then be reviewed separately. Do not fill unknowns with the owner-reported
values or the synthetic CI fixture.

The JSON evidence input has a strict schema. It must be created from read-only
inspection of the intended, parked comma four and include the exact AGNOS
release and architecture, init system, ZoomPilot path and pinned commit,
service account UID, primary GID/group and supplemental groups, Python version
and imports, the canonical root-owned `systemctl` executable path and
SHA-256, `/data` filesystem and same-filesystem atomic rename result, systemd
runtime unit directory `/run/systemd/system`, and read-only H.264 V4L2 format/access probe under the
intended service account. For encoding, the contract requires the exact
`msm-v4l2-helper` backend and `/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1`,
`msm_vidc_driver` / `msm_vidc_venc`, NV12 input, H264 output, and requested
Constrained Baseline/CAVLC settings. This declaration is a compatibility
precondition only; it does not prove that the kernel accepted controls or
produced a compliant stream. The helper must recheck the opened node,
capabilities, negotiated formats, and emitted SPS at every runtime start and
fail closed before publishing if any check differs. The CLI checks that the running OS is Linux ARM64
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
tests cover first placement, update, preservation of private state and
unowned data, plan approval mismatch, unknown destination ownership,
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

## Explicit manual activation sequence (not run here)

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

Only after an inactive placement has been independently reviewed, the operator
has collected real target evidence, and private enrollment has been created
with a trusted TLS certificate/key, a 32-byte token and a specifically
approved private interface, should the operator review `plan-activate`:

```sh
python3 scripts/install_webrtc_sender.py plan-activate \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>'
```

After reviewing the complete plan, its exact installed manifest/unit/evidence
digests, and the parked test preconditions, activation requires the exact
printed approval digest:

```sh
python3 scripts/install_webrtc_sender.py activate \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --approve-plan-sha256 '<exact activation plan SHA-256>'
```

Activation checks `/data/openpilot` for the pinned renderer hook and exact
installed helper bytes before writing the approval marker. The updated hook
reads that mode-0600 marker once when the UI process imports it and then sends
owned RGBA frames only to the fixed `/data/5w-comma-mirror-webrtc/private/ui.sock`.
It does not use the sender's network endpoint, alter ZoomPilot's systemd
environment, or edit a capture configuration. A missing or changed hook
blocks activation. After a successful activation, the UI process must be
restarted through the normal supported UI lifecycle for the hook to observe
the new marker. After deactivation, restart it again to stop the optional raw
capture hook. The UI restart behavior itself still needs parked AGNOS
validation. If the process cannot be restarted through the normal supported
path, leave the sender inactive.

The activation action writes the canonical private `approved` marker required
by the sender, registers only the exact project unit, and starts it manually.
There is no `systemctl enable` path and the unit has no `[Install]` section.
The marker schema is `{schema, product, activation_plan_sha256,
target_evidence_sha256, unit_sha256, boot_enable}` with `schema=1`, the fixed
product ID, all hashes as lowercase SHA-256 hex, and `boot_enable=false`. It is
canonical compact sorted JSON plus a newline, mode 0600 and service-owned. Its
parent `private/` must be mode 0700 and service-owned. This is the same marker
validated by the runtime supervisor. Activation refuses missing/stale target
facts, an uninstalled or changing bundle, missing/invalid LAN enrollment or
TLS files, unsafe file modes, fewer than one measured native V4L2 encoder
session, an existing marker, or any non-exact/unknown systemd registration.
It never changes stock system files, camera recording or vehicle controls.

Status is read-only:

```sh
python3 scripts/install_webrtc_sender.py status-service \
  --target-evidence /path/to/sanitized-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>'
```

For normal shutdown/reversal, review `plan-deactivate`, then apply `deactivate`
with its exact approval digest. An interrupted activation or deactivation
reports recovery-required; review `plan-recover-service`, then run
`recover-service` with that exact digest. Recovery stops and unregisters only
the exact project-owned unit, and removes only the matching approval marker.
If the unit, marker, digest, ownership or mode is unexpected, it refuses and
leaves state for operator review. No boot enablement is ever undone or
modified. The existing `recover` action is only for interrupted payload
placement. `plan-remove` and `remove` remove only the owned sender payload;
they retain `private/` as a mode-0700 tombstone so configuration is not
silently erased. There is intentionally no private-data purge operation.

All real CLI operations require Linux ARM64, a real `/data` directory with safe
ownership/mode, matching target evidence, a non-symlink bundle, and an
inactive/unregistered sender unit for placement. Plan actions are read-only;
placement, service activation/deactivation and recovery require root and never
invoke `sudo`. The real systemd boundary resolves and verifies the fixed,
root-owned `/usr/bin/systemctl` or `/bin/systemctl` against target evidence,
uses an explicit minimal environment, and accepts only the exact project unit.
Service actions are not executed by the tests or on this Mac. Unknown units,
symlinks, unreviewed digests, missing capacity evidence, unsupported targets,
or unrecognized trees are refused.

## Still required before activation or release

- Collect and review real target evidence while parked; confirm the `comma`
  account and its access to the existing UI socket and camera/encoder nodes.
- Verify the staged Python imports and target MSM VIDC H.264 profile on the
  exact AGNOS build without starting ZoomPilot or affecting recordings.
- Review a trusted signed release bundle and maintain the production signing
  continuity; the current local stage is unsigned.
- Verify systemd registration/start readiness, DHCP rebinding and service
  health on the exact parked target; software fakes do not establish AGNOS
  behavior.
- Perform parked install/update/interruption rollback/removal and then Gen5W
  LAN, OEM overlay priority, decoder, resource and freshness acceptance.

Until those gates pass, the activation lifecycle is only fake-boundary tested;
this is not a deployable or hardware-accepted installer. No target service,
network listener, capture hook, or V4L2 session has been started in this work.
