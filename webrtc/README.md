# Local H.264/WebRTC development

This Go module contains the loopback development server. Run its regression
tests from this directory with `go test -mod=readonly ./...` (the Pion tests
open local TCP and UDP sockets). Use `go test -race -mod=readonly ./...` for
the concurrency tests and `go vet -mod=readonly ./...` for static checks.

`go run ./cmd/annexb-dev --listen 127.0.0.1:8767` serves the development
viewer with the read-only WebRTC API. The development POST endpoint accepts
one complete Annex-B H.264 access unit for one of `ui`, `wide`, or `narrow`.
The first access unit for each feed and profile must contain SPS and PPS.
The ICE candidates and HTTP listener stay on loopback.

Use `sh ../scripts/webrtc_browser_smoke.sh` with FFmpeg (libx264), Node and
Chrome to exercise synthetic encoding, WebRTC and browser presentation.
The fixture contains no camera or vehicle data. The optional
`--stdin-cmip` mode accepts bounded CMIP v3 records from a local producer.
The v3 envelope carries feed/profile, source epoch, sequence, capture
timestamp and clock domain. Driver records are rejected by this development
entry point. For a target source, the passive Wide/Narrow adapter accepts
only an H.264 stream that already exists. It does not start an encoder or
request a profile by dropping dependent frames.

The development command is not wired into the installer or systemd.
A qualified AGNOS encoder, authorized LAN serving, and a verified Gen5W
receiver are required for a product candidate. See
[Android WebRTC feasibility](../docs/android-webrtc.md) and
[validation gates](../docs/validation.md).

## Supervised sender integration

The integration publisher is built separately from `annexb-dev`. It accepts
only CMIP records at its loopback publisher socket. The supervisor coordinates
local subscriber demand with source leases and forwards encoded access units.
For raw ZoomPilot UI and road demand, the dispatcher runs one persistent FFmpeg
process per admitted feed/profile. The global cap of three includes processes
being reaped. Its
one-frame latest-input slot and one-AU output slot are bounded. FFmpeg tee
writes packet length, order and Adler-32 metadata to a separate pipe before
writing the matching Annex-B packet. The sender verifies both before mapping
the packet to the original source sequence and timestamp.
The process requests periodic IDRs and disables B-frame reordering. If the
encoded output slot overruns, the subscriber is held until a fresh IDR with
cached SPS/PPS restores its decoder chain. Demand removal, source epoch reset,
staleness, and shutdown retire that process. Production remains explicitly
`h264_v4l2m2m`; there is no software-encoder fallback. Synthetic checks opt in
to `libx264` and do not establish V4L2 availability or device performance.
Wide and Narrow use read-only VisionIPC NV12 by default. The sender packs
visible luma and UV rows using the source stride and UV offset. Road primary
requests 20 FPS at source size and secondary requests 5 FPS at roughly one
third of each dimension. The nearest smaller even dimensions retain the
exact source ratio. If none exist, secondary retains the source size at 5 FPS.
Use `--road-source passive-h264` to select the independent primary-only Cereal
path. It requires a stream that is already running.

Run `bash zoompilot/tests/smoke_raw_webrtc.sh` from the repository root to
exercise the same coordinator, encoder and CMIP paths with synthetic raw
input. The smoke checks three decoded browser colors and dimensions. A separate
5 FPS test decodes frames emitted before the next raw input is sent. This removes
the parser's extra frame interval. The 100 ms end-to-end target requires device
measurement. The Android candidate starts in single view. Its
**Try multiview** button enables the public thumbnails for the current Activity.

To build the host integration bundle:

```sh
bash scripts/package_webrtc_integration.sh --integration-only out/webrtc-integration
```

The output is intentionally named `comma-mirror-webrtc-integration.tar.gz`
and includes Go executable build metadata. It is not a NEMESIS or systemd
install bundle. Do not use it to update a preview installation. Run the
software-only encoder/publisher/browser check with
`bash scripts/webrtc_sender_smoke.sh` from the repository root. libx264 in that
check is a local synthetic test dependency. The target hardware encoder path
requires an explicit V4L2-backed capability check on AGNOS, including
coexistence with existing recordings, before any service integration.

After extracting the integration archive, run from its root:

```sh
python3 -m zoompilot.feed_dispatcher --synthetic --encoder libx264 \
  --go-binary "$PWD/bin/webrtc-integration" --go-workdir "$PWD"
```

Open `http://127.0.0.1:8767/` on the same host. The included binary targets
the build host unless an alternate Go target was explicitly set and checked.
