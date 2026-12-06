# WebRTC sender inactive installation transaction

## Single-download CI bundle

The trusted-main `webrtc-sender-stage-unsigned` artifact includes
`comma-mirror-webrtc-sender-installer-unsigned.tar.gz`. It bundles the
installer, its Python modules, the exact inactive ARM64 payload, hook helpers,
and this guide. The artifact-level `SHA256SUMS` covers the archive and
`BUNDLE-MANIFEST-SHA256` is the bundle's canonical-manifest digest.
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
preferred parked-test path makes one combined reviewed plan for payload, the
exact pinned capture hook, manual registration/start, and bounded local
readiness. On first use, the plan creates its private enrollment files from
the operator-selected LAN interface, bind address, and subnet. It uses the
target's fixed system OpenSSL to create a self-signed RSA-2048 certificate
whose IP SANs cover every usable host in the selected, bounded `/24`–`/30`
private subnet (at most 254 addresses). The same enrolled key and certificate
therefore remain the TLS identity if DHCP assigns another host address inside
that exact subnet. The
listener still binds to one address on the exact enrolled interface and
subnet. The owner-local MICI panel issues
short-lived one-time 8-digit PINs; the LAN pairing endpoint exchanges a valid
PIN for an independent random 256-bit viewer credential. The sender stores
only a hash for each enrolled viewer. The server configuration and key remain
in owner-only files; the public-address/certificate export is
`viewer-enrollment.json` in the private enrollment directory with mode 0600.
The private key, PIN, and viewer credentials are never included in that export.
The plan output contains only the enrollment digest,
selected non-secret network values, and export path. No credential or key is
printed or logged.

First setup is generated once at `/data/5w-comma-mirror-webrtc-enrollment`.
The directory must not already exist. Existing enrollment is read and checked
but never replaced or rotated; changed setup arguments for interface, initial
bind, or subnet are refused. Runtime DHCP movement inside the enrolled subnet
does not edit those files. An enrollment created by an older build with only
one IP SAN remains valid
only at that original address. DHCP movement of such a registration fails
closed until a separately reviewed re-enrollment; the sender never expands or
replaces an existing TLS identity automatically.
If a different enrollment location is needed, pass the same
`--enrollment-dir` path to both commands. The setup validates private IPv4
scope and address membership before creating files. It does not probe or
change network interfaces; the sender rechecks the exact interface and
subnet, binds only its single eligible current address, and verifies that the
existing certificate covers that address before offering HTTPS. On DHCP/Wi-Fi
loss it closes the previous listener and peer generation before retrying. It
does not enroll new addresses, select another interface, or trust a changed
certificate automatically. After initial pairing, Android discovery may
update the address without another prompt only after a no-credential TLS
check proves the exact enrolled certificate and hostname on the unchanged
selected interface/subnet. The existing viewer credential is sent only by
the subsequent trusted HTTPS offer. A changed pin, hostname, interface,
subnet, or session generation stops recovery and leaves enrollment unchanged.

For a clean target, the bundled `install-and-start` command presents and
approves the complete plan in one interactive invocation. It requires a real
TTY and does not accept a shortened digest or piped input. Review the printed
non-secret summary, then type the complete `approval_sha256` exactly when
prompted:

```sh
sudo ./install.sh install-and-start '<bundle-manifest SHA-256>' \
  --target-evidence /path/to/reviewed-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --version-code 1 --interface wlan0 \
  --bind 192.168.25.43 --scope 192.168.25.0/24
```

This retains the same plan digest approval, target-evidence checks and
transaction rollback as the two-command review flow below. If the approval
does not match, installation does not run; newly created first-use TLS
enrollment remains private for the exact retry and is never replaced.

For a separate review/apply workflow, first print the plan and then pass its
exact digest to the run command with the same network selection:

```sh
sudo ./install.sh plan-parked-run '<bundle-manifest SHA-256>' \
  --target-evidence /path/to/reviewed-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --version-code 1 --interface wlan0 \
  --bind 192.168.25.43 --scope 192.168.25.0/24

sudo ./install.sh parked-run '<bundle-manifest SHA-256>' \
  --target-evidence /path/to/reviewed-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --version-code 1 --interface wlan0 \
  --bind 192.168.25.43 --scope 192.168.25.0/24 \
  --approve-plan-sha256 '<exact combined plan SHA-256>'
```

Import the protected `viewer-enrollment.json` using the viewer's local file
picker, review the private address and certificate, then enter the current
PIN displayed by MICI and tap **Pair and connect**. Android stores the returned
credential wrapped by its Android Keystore; the browser viewer keeps its
credential in memory for the current page session. Discovery does not enroll
trust or credentials. Transfer the export only through a protected local
method and do not paste its contents into a terminal, issue, log, or release
artifact. The first run leaves this local
owner-only enrollment directory in place for exact retries and recovery.

This combined action accepts a clean first WebRTC install or the exact
inactive schema-v2 placement above. For a clean install it places the payload;
for a reviewed placement it leaves that payload unchanged. It copies only the
three bounded owner-only server enrollment files, installs
the exact pinned hook when absent, registers the project unit for this boot
only, starts it manually, and waits at most 30 seconds for the loopback
readiness API and local CMIP publisher connection. The readiness result does
not claim camera capture, encoded frames, browser playback, or a displayed
image. Boot enablement is always false. A newly installed hook is not applied
to an already-running renderer process; the installer never restarts that
process. If needed, use the supported parked UI lifecycle separately.

The unit restarts a failed sender process after three seconds, with at most five
starts per five-minute window. This is bounded runtime recovery within the
current boot; it does not restore the volatile unit across a power cycle.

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

This preview supports a clean install only. Do not apply it over an installed
older sender or UI patch; cross-version migration is not supported. For
separately reviewed inactive placement on a fresh target, `plan-install`
and `install` require the exact plan approval digest:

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
exact pinned renderer and MICI Settings blobs and the matching owned helper
paths. The Settings patch adds one native `Comma Mirror` tile and is skipped if
its optional panel import or construction fails; stock Settings remains
available. Clean installation, removal, and failure rollback use the same
exact-hook transaction.
The explicitly approved `parked-run` transaction applies the exact panel and
capture patch as part of sender deployment and restores both on a failed
deployment; the separate hook commands below are for standalone maintenance.
The panel communicates with the already-running sender through the same-user
private `mici.sock`; it cannot start the service or change approval, boot, or
encoder policy. It shows sender-reported applied state and measured receive
metrics only (`--` when unavailable). It also issues and cancels one-time PINs
and lists, renames, or revokes individually enrolled viewers. New viewers start
with UI-only access. The owner can explicitly allow them to view the Wide and
Narrow feeds or return them to UI-only. Driver video and remote input are not
granted.
The command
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

## Prepare clean-install evidence

### Evidence requirements

The combined archive now contains the same bounded read-only collector used by
the repository. On the target, after independently checking the archive and
bundle-manifest digests, prepare **inactive-placement-only** evidence:

```sh
umask 077
./install.sh prepare-target-evidence '<bundle manifest SHA-256>' \
  --reviewed-agnos-release 20.6 > target-placement-evidence.json
sha256sum target-placement-evidence.json
```

The command reads local metadata only and writes its JSON to stdout. Shell
redirection creates the file with owner-only permissions. The AGNOS release is
an explicit operator-reviewed value because the generic Ubuntu `os-release`
does not identify the AGNOS build. Architecture, PID 1, pinned checkout,
comma UID/GID and primary group, fixed systemctl path/digest, and unit path must
be measured by the collector; if any are missing it refuses to emit evidence.
The report contains no V4L capability claim: `video_capability` is always
`unknown`.

Schema-v2 evidence can authorize only inactive payload placement and its
removal. Review the evidence file and its SHA-256, then use the ordinary
`plan-install` / `install` commands below. The plan binds both digests and the
exact approval remains required. The unit is not registered or started. This
is a staged installation, not a compatible-video or first-frame acceptance.
Later service operations still require the complete schema-v1 target evidence
described below, including the approved encoder/session facts. Schema-v2 is
rejected by every service, hook, LAN, and video operation. An install made
using schema v2 can later be bound to schema-v1 evidence only when the stable
target identity is unchanged; the installer state remains tied to that
identity and each activation plan binds the full evidence digest. Once full
evidence exists, the same `plan-parked-run` / `parked-run` flow can complete
this exact inactive placement: it prepares enrollment and the pinned hook,
then uses the separately gated manual start without replacing the payload.
Approval binds the bundle, full evidence, network selection, hook, and service
plan. A mismatched version, bundle, target identity, or existing enrollment
fails closed.

### Prepare complete activation evidence

After the v2 inactive placement above, a separately approved parked run can
use the existing native helper for a short synthetic UI sequence. This is a separate
explicit action; it does not start the service or ZoomPilot. Run as `comma`:

```sh
umask 077
./install.sh probe-encoder-once '<bundle manifest SHA-256>' \
  --reviewed-agnos-release 20.6 \
  --confirm-parked-synthetic-session \
  --confirm-no-other-encoder-session > encoder-observation.json
```

The command re-verifies the bundle, the installed helper digest, the target
Python imports, `/data` same-directory rename, and read-only V4L2 capabilities
before it starts one helper process. The helper receives at most three generated
536×240 RGBA color-bar frames stamped 50 ms apart in the primary 20 FPS profile.
This allows hardware that emits CODECCONFIG separately from the first IDR to
complete initialization in the same session. It opens the pinned V4L2 encoder,
requests Constrained Baseline/CAVLC, and stops after that bounded sequence. There is no
camera/DM source, sender service, HTTP/WebRTC listener, systemd call, or stock
configuration change. The process has an eight-second deadline; open/busy,
unsupported controls, timeout, or invalid output returns failure and no JSON.
The output must contain one validated SPS/PPS config followed by a matching
complete IDR access unit; any additional output must correspond to one of the
submitted frames. The helper verifies the requested CAVLC control by readback;
this probe does not independently decode the IDR or prove recorder coexistence.

The probe refuses an already registered or approved Sender and takes a local
lock to prevent a second copy of this probe. The
`--confirm-no-other-encoder-session` flag is still an operator attestation for
other software, not a kernel-wide lock. The current MSM VIDC interface has no verified exclusive-open
contract, and a read-only capability query cannot reveal other sessions. Only
run this action when the operator can establish that no other process is using
the encoder; if that cannot be established, stop here. An `EBUSY` response is
fail-closed, but successful open does not prove recorder coexistence.

The emitted JSON deliberately contains `"operator_reviewed": false`. Inspect
the returned target identity and one-session result, then change that single
field to `true` only after review. Keep the file owner-only. The collector
rejects it until that explicit review is recorded; tests and synthetic
fixtures can never satisfy production validation.

The same bundled command then assembles the existing strict schema-v1 evidence
used by `plan-parked-run`:

```sh
umask 077
./install.sh prepare-activation-evidence '<bundle manifest SHA-256>' \
  --reviewed-agnos-release 20.6 \
  --encoder-observation encoder-observation.json \
  > target-activation-evidence.json
sha256sum target-activation-evidence.json
```

Run this command as the `comma` account, without `sudo`. It performs bounded
local checks of the service Python version and required imports, creates and
removes one temporary directory inside the staged sender’s private directory on
`/data` to verify same-directory rename, and opens only the pinned V4L2 node read-only for QUERYCAP and bounded
NV12/H264 format enumeration. It does not start ZoomPilot, systemd, the sender,
or a camera stream. The inactive payload must already be staged so the exact
service working directory and `zoompilot.feed_dispatcher` import are checked.
Missing or mismatched facts produce no evidence output.
The AGNOS release remains an explicitly reviewed operator input because the
generic Ubuntu release file does not identify the AGNOS build.

The owner-only observation JSON is a distinct prior hardware observation, not a
value inferred from QUERYCAP. The `probe-encoder-once` command emits this exact
schema with `operator_reviewed` false; review the result before setting it true:

```json
{
  "schema": "com.dltkddnr04.webrtc-encoder-observation/v1",
  "operator_reviewed": false,
  "observed_at_utc": "2026-12-06T00:00:00Z",
  "method": "parked-synthetic-frame-one-session",
  "target": {
    "agnos_release": "20.6",
    "architecture": "aarch64",
    "openpilot_root": "/data/openpilot",
    "zoompilot_commit": "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0",
    "service_uid": 1000,
    "service_gid": 44
  },
  "encoder": {
    "driver": "msm_vidc_driver",
    "card": "msm_vidc_venc",
    "input_format": "NV12",
    "output_format": "H264",
    "sps_profile": "ConstrainedBaseline",
    "entropy": "CAVLC",
    "one_session_output_verified": true
  }
}
```

The observation must come from the bundled probe on the exact target, using
synthetic pixels only, with emitted SPS/PPS and a complete IDR from the same
bounded helper session reviewed. Do not create or accept it from QUERYCAP alone,
CI, or a fixture. The
installer schema has a `max_sessions` field; this path sets it to **one** only
after that one-session output was observed, and the product remains capped at
one hardware encode session. It does not claim the driver maximum or prove
recorder coexistence. The observation does not authorize installation by
itself: independently review the generated evidence and digest, and retain the
observation file alongside that review. The normal exact bundle/evidence/plan
approval and stock-service guards still apply. This probe was not run on
hardware as part of this change.

The read-only report mode is also available through the same bundled entry
point with `./install.sh collect-target` only if explicitly requested; no
separate collector package or synthetic report is accepted as target
authorization.

## Full target evidence for service activation

The schema-v1 evidence object remains required before registering or starting
the service. It must be independently reviewed and contain no unknown values.

The JSON evidence input has a strict schema. It must be created from inspection
of the intended comma four and include the exact AGNOS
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

The code admits the exact schema values listed in
`scripts/install_webrtc_sender.py`; a missing or changed target fact fails
closed. Do not infer encoder formats, profile, service access, or concurrent
session capacity from a device node or software build. The inactive placement
path does not waive those activation requirements.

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
with a trusted TLS certificate/key and a specifically approved private
interface, should the operator review `plan-activate`:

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

Activation checks `/data/openpilot` for the pinned renderer and MICI Settings
patches and exact installed helper bytes before writing the approval marker. The updated hook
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

After reboot, `status` reports `recovery-required` and
`recovery_action=plan-restore-service` when the installed tree and persistent
approval marker remain intact but the `/run` unit is absent. Review and apply
the restore action with the same evidence and bundle digests:

```sh
sudo ./install.sh plan-restore '<bundle-manifest SHA-256>' \
  --target-evidence /path/to/reviewed-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>'

sudo ./install.sh restore '<bundle-manifest SHA-256>' \
  --target-evidence /path/to/reviewed-target-evidence.json \
  --target-evidence-sha256 '<reviewed evidence file SHA-256>' \
  --approve-plan-sha256 '<exact restore plan SHA-256>'
```

Restore rechecks the installed inventory, exact unit, approval marker, capture
hook and private enrollment before registering or starting anything. It
preserves the existing approval marker and TLS enrollment byte-for-byte if
readiness fails, so the operator can review and retry after fixing the cause.
This is a manual current-boot recovery command. Automatic boot restoration is
not supported by this package: `/run` is volatile, `/etc` is read-only on the
reported target, and this project does not install or alter a stock boot hook.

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
