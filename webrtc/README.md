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

## H.264 mode levels

Constrained Baseline Level 3.1 remains the default for UI, secondary feeds,
and older receivers. For each road-primary feed, the server selects Level 3.2
only when that feed's exact `recvonly` SDP m-line offers it; otherwise the
answer stays at Level 3.1. The sender's mode selector emits Level 3.2 only for
1344×760 at 20 FPS, and its actual SPS must fit the negotiated maximum. A
Level 3.2-capable receiver may receive a smaller Level 3.1 source; a Level
3.1-only receiver does not get a downscaled or re-labeled fallback for a
Level 3.2 source. This is a software negotiation path. Gen5W decoding and
display of Level 3.2 still require a separate device check.

## Capture-clock RTP timestamps

For versioned CMIP media, each peer track maps capture timestamps from its
feed, profile, source epoch and clock domain to a 90 kHz RTP offset. The
offset is applied to the current packet fragments. It uses the capture clock's
elapsed time without retaining a frame to calculate the next interval.
Track identity, the random RTP origin and sequence, and negotiated payload type
and SSRC remain independent of capture clock resets. A new epoch or a valid gap
over one second restarts at an IDR, one nominal profile interval after the
last transmitted timestamp. Unstamped development fixtures use nominal pacing.

The subscriber discards queued media after 250 ms. It rejects clock jumps when
capture and broker arrival deltas differ by more than 400 ms, and resumes with
an eligible IDR. This relative bound cannot establish the absolute capture age
of a new epoch's first frame. The production dispatcher checks that age before
publishing using the source frame's declared clock.

`go test -mod=readonly -run TestThreePublicFeedsRouteAndDecodeDistinctH264Pixels -v .`
prints `CAPTURE_CLOCK_RTP_PASS` when decoded tracks preserve unequal capture
intervals and independent epoch transitions. Its local timing sample spans
synthetic encoded input handoff, CMIP framing and parsing, and receipt of the
RTP marker. It excludes capture, encoding, decoding, and display time.

## Supervised sender integration

The integration publisher is built separately from `annexb-dev`. It accepts
only CMIP records at its loopback publisher socket. Each public feed/profile
uses its own persistent producer connection, bounded to the three public feeds
and two quality profiles (six lanes total, plus one short-lived startup probe).
A connection claims its identity
with its first IDR; later records cannot change feed or profile. This keeps a
stalled producer from blocking sibling feeds while retaining per-lane sequence,
epoch, and decoder-recovery checks. The supervisor coordinates local subscriber
demand with source leases and forwards encoded access units.
For raw ZoomPilot UI and road demand, the production dispatcher uses the
persistent native Qualcomm V4L2 helper. Its default hardware session cap is
one, including processes still being reaped; host fixtures may exercise a
larger synthetic budget. Input/output queues are bounded, and a stream is
held until a fresh IDR with verified SPS/PPS restores its decoder chain after
loss. Demand removal, source epoch reset, staleness, and shutdown retire the
native helper. The staged sender includes shared H.264 parsing/profile code
but does not include or import the FFmpeg test backend. The checkout retains
an explicit `--synthetic --encoder libx264` path for host-only decoded-pixel
and lifecycle tests; it is not a product encoder or fallback.

The pinned upstream Qualcomm encoder requests High/CABAC while the viewer
offer is Constrained Baseline. See
[`ADR 0003`](../docs/adr/0003-native-v4l2-profile-and-buffer-gates.md) for the
specific profile, USERPTR/fd lifetime, node-path, and parked verification gates.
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

## Optional private LAN browser viewer

With an existing, working private HTTPS configuration, set
`"browser_viewer": true` in the JSON supplied to `--lan-config`, then restart
the sender through its usual authorized procedure. Open the configured private
HTTPS address with a browser that trusts the sender's certificate chain and
verifies its IP SAN. An operator must enroll the sender's certificate or issuer
through the browser's normal trust mechanism. If the browser rejects the
certificate, correct trust enrollment before opening the viewer.

Enter the same canonical Base64URL code used by the LAN offer API. For a
32-byte sender credential it is a 43-character string without padding.
The page clears the input on submission and keeps the active code only in
memory. Disconnect or leaving the page forgets it. One public feed opens by
default. Live previews explicitly request one secondary peer per other public
feed, keeping at most three peers per page. Focus switches change only the
affected profiles. A stalled feed is covered until fresh video arrives, and
transport retries are bounded. An HTTP 401 or 403 clears all active peers.

`node webrtc/lan_viewer_test.mjs` verifies the browser lifecycle with controlled
peers. On a disposable Linux runner with noninteractive sudo, Node 22 or newer,
Chrome with H.264 support, OpenSSL, NSS `certutil`, FFmpeg with libx264, and
iproute2, run `bash webrtc/lan-browser-smoke.sh` from the repository root.
The harness uses two private network namespaces and a temporary trust store
in a private mount namespace. Chrome runs unprivileged with its normal
sandbox and certificate validation. It must report
`LAN_BROWSER_UNTRUSTED_CERT_REJECTED` before the certificate is enrolled and
`LAN_BROWSER_RTP_PIXELS_AUTH_PASS` after verifying authentication, actual
decoded pixels, feed switching, isolated staleness, recovery and disconnect.


## HTTPS address discovery

In the Android WebRTC connection dialog, choose **Discover on local network**,
then select the listed IPv4 interface and prefix. The app sends a directed
broadcast from that address, up to three times at 800 ms per attempt, with a
fresh nonce each time. It cancels the socket when the dialog or Activity closes.
Routes on distinct interfaces with an overlapping subnet are omitted because
API 19 cannot bind the socket to a particular network handle. If there are no
eligible routes or the AP filters broadcasts, enter the address manually.

Select **Use suggested address** to copy a valid reply into the address fields.
Discovery sends no credentials and neither trusts the responder nor initiates
a connection. The independent certificate and credential checks at **Connect**
are still required.

| Viewer | Discovery | Offered endpoint |
|---|---|---|
| WebRTC product | C5WD v2, UDP 8770 | Existing HTTPS 8769 |

The sender responds to v2 only on the enrolled subnet and interface. A sender
configured with a different HTTPS port is available through manual entry.
The Android product accepts only the authenticated WebRTC discovery hint and
HTTPS offer endpoint. The retired JPEG viewer and sender are not supported.

Run `bash webrtc/lan-smoke.sh --discovery` on a disposable Linux runner with
network namespace support. It configures both veth broadcast addresses and
puts the client in its own namespace. The route checks must show `smoke1` as
the broadcast egress and `smoke0` as the route back to the client. It checks
v1 rejection on the v2 port and requires the scoped v2 reply to arrive on
the client veth with its nonce, sender address and HTTPS port intact.
The same client then checks authenticated H.264, with the fixture publisher
still confined to sender loopback. Look for `LAN_DIRECTED_DISCOVERY_PASS`,
`LAN_AUTHENTICATED_H264_PASS`, and `LAN_LOOPBACK_PUBLISHER_PASS`. The Android host tests separately exercise multi-route selection,
same-route retry, cancellation and malformed responses.
