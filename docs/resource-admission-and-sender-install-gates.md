# Sender resource admission and install gates

## Encoder admission (software policy)

The dispatcher combines per-client demand by canonical `(feed, profile)` key.
Identical subscriptions therefore share one capture lease and one encoder
session. The raw-source path admits at most three persistent encoder processes.
It ranks all requested primary profiles before any secondary profile, then
ranks secondaries by subscriber count and breaks ties in canonical
`ui, wide, narrow` order. This makes admission independent of demand row order
and keeps a newly selected primary from losing a slot to a thumbnail.

A profile rejected by the process budget is reported as
`capacity_exhausted` in the dispatcher admission snapshot and system journal.
It is excluded before source acquisition, so it has no capture/encode retry
loop. A selected profile waiting for an older process to exit reports
`waiting_for_reap`. A selected secondary which would consume a slot reserved
for a not-yet-running primary reports `waiting_for_primary`. Retiring processes
count until actually reaped; then dispatch picks up the reserved primary slot.
Passive H.264 road input has a primary profile only: the
dispatcher does not drop reference-dependent H.264 pictures to manufacture a
secondary rate. `target_fps` is always accompanied by
`fps_status: target_not_measured`.

The authenticated LAN browser always requests Comma UI as its primary. Wide
and Narrow are optional secondary previews and cannot be promoted in the
web viewer. This does not change native Gen5W feed selection.

Three unique profiles fit the configured process limit. With two clients whose
primary feeds differ, their union can contain five `(feed, profile)` pairs.
Both primaries are admitted; only one of the three secondary demands can fit.
The secondary with the most subscribers wins, then canonical feed order breaks
a tie. Other thumbnails are unavailable until demand changes. Time-slicing is
not used because it would violate the requested 5 FPS profile and repeatedly
restart reference-dependent encoders. This policy bounds process count and
prevents secondary demand from starving a primary; it does not prove that the
target encoder can sustain three concurrent sessions or meet 20/5 FPS.

Implementation and local tests:

- `zoompilot/feed_dispatcher.py`: `_plan_admission`, `reconcile`,
  `admission_snapshot`, and the supervised dispatch loop.
- `webrtc/cmd/mirror-integration/main_test.go`: two divergent-primary
  subscriptions and their shared Narrow demand are checked through the same
  loopback `/local/v1/demand` response shape consumed by the dispatcher.
- `zoompilot/tests/test_feed_dispatcher.py`: reversed-demand determinism,
  divergent primaries, denied-source non-acquisition, recovery when demand
  falls, the process cap, and the real synthetic FFmpeg three-profile path.

The FFmpeg integration test uses synthetic UI/NV12 inputs and `libx264`; it
checks IDR plus interframes, profile pacing, and decoded pixel identity. It is
software evidence only. The production package now selects the separate
`msm-v4l2-helper` backend, with the reported device path
`/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1`. Target driver
formats/controls, constrained-baseline/CAVLC output, concurrent encoder
capacity, recording coexistence, CPU/GPU load, and actual 20/5 FPS remain
hardware acceptance gates.

## Sender install/update integration (not target acceptance)

The current WebRTC bundle is a staging package, not an installed service:

- `scripts/stage_webrtc_sender.py:14-40` defines a separate data path and
  `5w-comma-mirror-webrtc.service`; its unit currently assumes
  `User=comma`, `/usr/local/venv/bin/python`, and pre-created private approval
  and LAN configuration files.
- `scripts/stage_webrtc_sender.py` validates a Linux ARM64 sender and copies
  the pinned source/binary/unit into a new local stage. `manifest.json` hashes
  each fixed project-owned file and mode; it states `activation_default:false`
  and `unsigned-stage-untrusted`. Private operator data is deliberately
  excluded from its inventory. The manifest is an integrity inventory, not a
  signature or authenticity proof.
- The staging `status` command rechecks its exact inventory, modes and
  canonical manifest. `remove` accepts only that exact staged tree and an
  empty private directory. Neither command invokes systemd or writes an AGNOS
  target.
- The transaction rehearsal's separate `install-state.json` is generated
  only inside its disposable fake root. The rehearsal can now intake a staged
  tree only when a reviewer supplies the exact `manifest.json` SHA-256 from
  outside the bundle; it revalidates the binary as Linux ARM64 and keeps
  activation disabled. This remains synthetic and is not an AGNOS installer.
- `scripts/rehearse_webrtc_sender_transaction.py` tests an independent
  temporary fake-root transaction and fake service manager. Its output is
  always synthetic and `release_eligible: false`.

The existing `comma/install.sh:4` entry point calls `comma.provision install`.
That provisioner owns the existing JPEG service identity
`5w-comma-mirror.service`, state `/data/5w-comma-mirror`, manifest versions
1–3, and its renderer capture hook (`comma/provision.py:31-44, 765-908`). It
performs systemd registration, readiness, and rollback (`comma/provision.py:
828-907`); uninstall validates ownership and restores/removes its own hook and
service (`comma/provision.py:958-1054`). It is not yet a transaction for the
separate WebRTC stage. Reusing it unchanged would conflate the two service
identities and capture lifecycles.

The smallest safe integration is a separate, explicitly approved sender
install operation which consumes the verified staged tree and writes only
`/data/5w-comma-mirror-webrtc` plus its exact unit and ownership manifest. It
must resolve the real non-root UI service account instead of assuming the
stager's `comma` name, validate the exact target Python/imports, AGNOS ABI,
systemd unit path and mount behavior, UI socket/capture hook contract, FFmpeg
V4L2 encoder and device permissions, and enrolled private address/certificate
before activation. Its readiness check must verify the child-owned authorized
HTTPS listener and frame path without exposing credentials. Install/update,
rollback, status and removal must be scoped to this new manifest; preserve the
existing JPEG service and renderer state until a separately accepted cutover.
If any fact is unknown or incompatible, leave the WebRTC tree staged and
inactive. Do not create accounts, alter global system policy, or edit unrelated
system files.

Before that installer can be enabled on a parked comma four, collect the
read-only target facts listed in `docs/webrtc-sender-stage.md` (AGNOS/ABI,
actual service UID/GID and groups, Python imports, unit/data mounts, UI socket,
VisionIPC layout, V4L2 capabilities, and certificate/address match). Then run
the same install/readiness/rollback checks on that device while parked and
confirm the JPEG preview can still be restored. None of the facts or tests in
this document assert real AGNOS installation, target performance, Gen5W
reception, OEM screen priority, or vehicle safety acceptance.
