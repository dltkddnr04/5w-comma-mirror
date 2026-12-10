# Sender resource admission and install gates

## Encoder admission (software policy)

The dispatcher combines per-client demand by canonical `(feed, profile)` key.
Identical subscriptions therefore share one capture lease and one encoder
session. The explicitly synthetic FFmpeg path admits at most three persistent
encoder processes for host fixtures only. The production native V4L2 path
admits one encoder session as a software policy, not as a physical hardware
limit. The [detached comma four benchmark](comma-four-full-resolution-bench-2026-12-10.md)
measures a different workload on Sunnypilot and does not validate sustained
UI/Wide/Narrow encoding on the supported ZoomPilot target or raise the product
ceiling. Admission ranks all requested primary profiles before any secondary
profile, then ranks secondaries by subscriber count and breaks ties in canonical
`ui, wide, narrow` order. This makes admission independent of demand row order
and keeps a newly selected primary from losing a slot to a thumbnail.

A profile rejected by the process budget is reported as
`capacity_deferred` (with the underlying `capacity_exhausted` decision) in the
dispatcher admission snapshot and system journal.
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

Three unique profiles fit the synthetic host-test limit. With two clients whose
primary feeds differ, their union can contain five `(feed, profile)` pairs.
On synthetic fixtures, both primaries are admitted; only one of the three
secondary demands can fit.
The secondary with the most subscribers wins, then canonical feed order breaks
a tie. Other thumbnails are unavailable until demand changes. Time-slicing is
not used because it would violate the requested 5 FPS profile and repeatedly
restart reference-dependent encoders. On the production native path, only one
requested profile can be admitted and the others are logged as
`capacity_deferred`; the sender does not open extra V4L2 sessions, time-slice,
or claim 20/5 FPS.

Each native session has one-slot latest-frame input and output mailboxes. The
dispatcher reads source adapters nonblocking/conflated and isolates a source or
encoder fault to that feed. These per-feed queue bounds and failure paths do
not establish simultaneous hardware throughput.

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

The current `install.sh` bundle contains the WebRTC sender and its transaction
code. It verifies an externally reviewed bundle manifest digest, exact target
evidence, compatible enrollment, and a fresh plan before writing only
`/data/5w-comma-mirror-webrtc` and the project's unit in
`/run/systemd/system`. Normal placement stays inactive. Explicit parked
activation is manual-only and never enables boot startup.

The real systemd adapter refuses `/etc` and any unit directory other than the
fixed runtime path. It also checks that `/run` is a single `tmpfs` mount and
that `/run/systemd/system` shares its device before registering the unit. A
read-only root therefore needs no remount; if the runtime mount is not volatile
or writable, activation must fail closed. The installer does not alter other
units, accounts, ZoomPilot recording, or OEM files. Unknown paths are preserved
or rejected; the transaction does not migrate an older JPEG installation.

Fake-root tests cover stage intake, installation, update, exact pinned hook
transaction, explicit service lifecycle, readiness failure rollback,
retry with the exact retained enrollment digest, removal and preservation of
unowned data. The rehearsal never invokes a real service manager, and its
results are synthetic only.

Before target use, the operator must collect exact AGNOS/ABI/account/Python and
filesystem evidence, validate `/run/systemd/system` mount and write behavior,
verify pinned hook loading and raw UI capture, confirm the native V4L2
constrained-baseline/CAVLC stream and recording coexistence, then test
installation/update/rollback on parked hardware. Gen5W package compatibility,
actual playback, resource impact, OEM priority and all performance goals remain
separate hardware gates. No JPEG rollback or compatibility mode exists.
