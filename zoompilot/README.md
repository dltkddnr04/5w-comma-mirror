# ZoomPilot read-only capture integration

The sender's optional UI source hook is pinned to ZoomPilot commit
`62258a0d7ca1cbcf2267013bf2f77319fddb3ba0` and renderer blob
`0b3c774c82152b03f26c207a959e5562953b5363`. It captures the final Raylib CPU
framebuffer immediately before `rl.end_drawing()` and copies bounded owned
RGBA data to the fixed private Unix socket
`/data/5w-comma-mirror-webrtc/private/ui.sock`. The callback performs no network
I/O, JPEG work, or blocking wait. The raw hook is opt-in through the exact
owner-only activation marker and is not enabled by ordinary placement.

No JPEG/HTTP publisher, Pillow dependency, or legacy capture branch is part of
this project. Removing or installing the hook only touches the exact pinned
renderer patch and the helper files owned by this package. It does not alter
ZoomPilot's renderer output, models, vehicle controls, CAN, safety behavior,
recording pipeline, or other services. The installer does not restart the UI
process; any required UI lifecycle action must use the platform's supported
parked procedure.

Use the bundled sender installation flow in
[the installation guide](../docs/webrtc-sender-installation.md). Do not apply
the hook manually or enable its marker outside an explicitly approved parked
test. Compatibility, capture, frame orientation, V4L2 encoding, recording
coexistence, and display remain target-hardware acceptance items.

The same exact-hash transaction adds one Comma Mirror tile to the pinned MICI
Settings menu. Its optional native panel reads applied sender state, issues or
issues short-lived one-time PINs separately for Gen5W or browser enrollment,
and selects or revokes enrolled viewers through a same-user private Unix
socket. The server stores only
per-device credential hashes and closes that viewer's sessions on revoke. A
missing panel import does not prevent stock Settings from loading. PINs are
shown only in the local MICI panel; credentials and private keys are never
returned by this interface.

Pinned source and adapter details are in [ROAD_FEED.md](ROAD_FEED.md).
