# Validation and acceptance

## Software checks

The WebRTC candidate workflow runs the Python, ZoomPilot hook, Go transport,
browser, API 19 Java, sender bundle, and fake-root transaction checks. The
separate protected signing workflow verifies an exact unsigned candidate
before signing with the existing certificate. Unsigned and synthetic results
are not installable release evidence.

Run the repository checks locally:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s zoompilot/tests -v
(cd webrtc && go test -mod=readonly ./... && go vet -mod=readonly ./...)
```

The browser/Android fixtures use synthetic H.264 only. They test authenticated
signaling, feed routing, visible decoded pixels, switching, stale blanking,
reconnect, and fail-closed certificate/credential errors. No JPEG runtime
endpoint or polling client remains.

## Parked hardware acceptance

Hardware Acceptance is independent and remains incomplete until the exact
comma four, ZoomPilot build, Gen5W, NEMESIS version, and protected signed
package are tested while parked. A software test cannot prove these items:

- Read-only V4L2 format and buffer layout at runtime; a real constrained
  baseline/CAVLC SPS, keyframe recovery, and persistent encode success.
- UI hook import and actual final-render capture after the supported UI
  lifecycle; no camera or UI data may be collected for development fixtures.
- Encoder concurrency with stock recording and no meaningful regression to
  ZoomPilot inference, camera capture, recording or rendering.
- The real Gen5W ABI and MediaCodec H.264 decode, visible frame pacing,
  aspect-fit geometry and sustained session recovery.
- Private Wi-Fi TLS/ICE reachability, DHCP rebinding, NEMESIS installation and
  update without uninstall, signed package continuity, service rollback and
  removal.
- OEM warning/rear-camera priority and existing display restrictions.

Measure capture, encode, receive and display rates separately. The goals of
20 FPS primary, 5 FPS per secondary and at most 100 ms end-to-end latency are
targets only. Do not report display FPS or end-to-end latency unless the
physical display or a valid synchronized measurement boundary was actually
observed. See [sender installation](webrtc-sender-installation.md) for the
manual-only setup and recovery flow.
