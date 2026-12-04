# Local WebRTC frame observations

The supervised sender records nothing by default. An operator can use
`--local-performance-dir NEW_PRIVATE_DIRECTORY` with a prebuilt integration
binary and the raw source path. The dispatcher refuses this flag with
`--lan-config`, the passive encoded road path, or probe-only modes. It
creates a new mode-0700 directory and writes two mode-0600 files on shutdown.
Only the synthetic fixture is used by the repository acceptance test.

Run this synthetic test on a host with Go, Python, FFmpeg/libx264, Node and Chrome:

```sh
COMMA_RAW_WEBRTC_MEASURE=1 bash zoompilot/tests/smoke_raw_webrtc.sh
```

The smoke checks three decoded colors through the existing WebRTC path and
requires matched metadata for UI/primary, Wide/secondary and Narrow/secondary.
It prints the observations summary before removing its temporary files. For a
separately retained local experiment, inspect its directory using:

```sh
python3 scripts/summarize_local_pipeline.py --directory /path/to/observations \
  --expect ui/primary --expect wide/secondary --expect narrow/secondary
```

The records for a frame share the actual source sequence and capture stamp,
public feed ID, selected quality profile and encoder epoch from CMIP. The
observer does not add anything to WebRTC or CMIP packets.

| Event | What was observed |
|---|---|
| `capture_admitted` | Source timestamp for a raw frame submitted to the selected encoder queue. It does not count samples discarded before admission. |
| `encoded_for_dispatch` | The encoder worker received and validated a complete framed H.264 packet. The dispatcher records it only if it drains that packet while the epoch and age are still accepted. |
| `bridge_cmip_received` | The sender's Go bridge read a complete CMIP envelope from its loopback publisher. This does not establish broker delivery, viewer receipt, or display. |

Each producer retains at most 4,096 metadata rows. Recording does not write
files during streaming. Both files contain identifiers and timestamps without
frame bytes, credentials, IPs, or Driver events. The bridge accepts only
public feed/profile values and producer UUIDv4 epochs in the measurement
files. It drops observations rather than waiting on recorder contention.
An abrupt shutdown can leave incomplete or missing trace files.

The summary pairs identical feed/profile/epoch/sequence values and reports
missing observations separately. It computes capture-to-encoder packet
time using only the same sender clock, either MONOTONIC or BOOTTIME. The
synthetic VisionIPC clock comes from the local test monotonic clock and is
labeled as such. Go bridge arrival uses process-relative elapsed time, so it
is used for linkage only. A matched trace with some pending or dropped
pipeline frames is reported as `observed-with-missing-frames`. An absent
required feed, trace recording overflow, or invalid evidence cannot satisfy
the check.

These files are not the `assess-parked` display observation format. The
current WebRTC receiver does not have a trusted mapping from RTP timestamps
to original capture sequence/epoch at its decoder queue. A browser picture
in the synthetic smoke verifies playback, but supplies no physical display
timestamp for a particular source frame. Actual Gen5W receiver and display
observations, physical source-to-screen latency and hardware acceptance
remain separate.
