# ADR 0004: Isolated WebRTC H.264 server boundary

Status: implemented as an isolated development server; not connected to capture sources or product listeners.

## Decision

Add a standalone Go module under `webrtc/` using Pion WebRTC v4.2.23. It accepts an explicit SDP offer and returns an SDP answer with gathered host candidates only. Both the HTTP signaling listener and Pion's local ICE interface filter are loopback-only. The default listener is `127.0.0.1:8767`; the API rejects non-loopback binds and non-loopback signaling clients. No STUN/TURN server is configured. This is a local synthetic-test boundary, not a LAN deployment configuration.

The server exposes the fixed feed IDs in canonical order: `ui`, `wide`, `narrow`, `driver`. Producers inject encoded H.264 access units into a shared broker. The broker copies payload ownership at its boundary and fans out per-feed/profile queues of capacity two. Publisher ingress rejects codec configuration above 64 KiB and an access unit above 1 MiB before parsing or copying. Queues retain at most two units. With eight peers and four feeds, a conservative queue-reference bound is approximately 68 MiB before Pion/Go overhead (the broker shares each immutable access-unit backing array among queue references). On overflow it discards queued dependent data and waits for a validated IDR before resuming; it also ignores P frames until the first IDR after subscription. Codec configuration must include SPS and PPS; access-unit NALs are parsed as Annex-B or four-byte length-prefixed data. The producer's keyframe hint must match actual IDR presence. Each peer gets independent Pion tracks and queues; profiles assign sample durations of 50 ms (primary) and 200 ms (secondary).

Driver frames are denied unless a current in-process grant is supplied. Each access unit carries its grant ID and epoch. The send path checks both against the current grant while holding the grant read lock across `WriteSample`; revocation takes the exclusive lock, invalidates the epoch, removes the subscription, and detaches the track. This prevents a revoked generation from crossing the send boundary. This is an internal authorization contract only; there is no pairing UI, identity persistence, or remote-input channel in this stage.

Peer count is bounded (eight, including offers being negotiated), signaling bodies are limited to 256 KiB, and per-peer subscriptions are limited to four. A peer that does not connect within 15 seconds is closed and removed; the timer is canceled on connection. Failed/closed peers are removed; a disconnected peer is closed after a ten-second recovery window. There is no JPEG/MJPEG fallback, existing `webrtcd` exposure, Params or Cereal bridge, camera integration, encoder implementation, or remote input.

## Dependency evidence

- Direct dependency: `github.com/pion/webrtc/v4 v4.2.23`, pinned in `webrtc/go.mod`; verified module zip checksum `h1:AlVixhTtQmxrheSv6lAH0w2sH5qjM7OTos5Lt811nk0=` and `go.mod` checksum `h1:vzf5RQ0uMBuXAYTK2pabZUtnZyj2t3TF88eL4xzQZvI=` are recorded in `webrtc/go.sum` with the transitive checksums.
- Upstream source and license: [Pion WebRTC v4.2.23](https://github.com/pion/webrtc/tree/v4.2.23), MIT license.
- Upstream module toolchain declaration: [`go.mod` at v4.2.23](https://github.com/pion/webrtc/blob/v4.2.23/go.mod) declares Go 1.24.0. Local test toolchain is Go 1.27.1.
- Pion provides H.264 RTP packetization and DTLS-SRTP via its WebRTC implementation. No Android AAR or API 19 compatibility claim follows from using this Go server library.

## Consequences and limitations

Loopback-only ICE and signaling intentionally prevent testing peers on another device. A later LAN service requires a separate reviewed design for authenticated/authorized signaling, interface binding, privacy, network-change behavior, and deployment controls; changing only the bind address is insufficient. Current synthetic H.264 bytes validate signaling and packet arrival, not visual decoding or codec conformance. RTCP feedback is drained by the sender reader; PLI is not forwarded to a source because no source-control endpoint is integrated. After loss, recovery therefore depends on periodic source IDRs or reconnect and remains an M4 integration gate. The server does not yet connect to M1/M2 sources, and the existing JPEG viewer remains independent.

No comma four encoder, four-feed source, Android decoder, or Gen5W hardware capability is claimed as tested. No actual camera or driver imagery is used. M4 must validate this server's integration with the source coordinator, source format/clock metadata, driver-consent lifecycle, actual H.264 decode/playback, multi-client behavior, and hardware/network performance before any product deployment decision.
