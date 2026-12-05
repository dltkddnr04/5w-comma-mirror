# ADR 0001 — Latest-frame JPEG pull for the parked preview

> **Status: Retired.** This ADR records the historical design of the former
> single-feed preview. Its JPEG sender, HTTP endpoint, Android poller and build
> path have been removed. No compatibility or fallback path is maintained.
> The current product decision is authenticated WebRTC; see
> [ADR 0003](0003-read-only-source-adapters.md) and
> [the architecture](../architecture.md).

| Option | Source and receiver cost | Compatibility and latency |
| --- | --- | --- |
| Reuse recording output | Existing screen pixels and FFmpeg, with synchronous queue writes and MP4 output | Recording snapshots precede several overlays, buffered file output adds latency |
| HTTP MJPEG | Independent JPEG decode and high bandwidth, multipart parser and persistent writes | TCP can buffer obsolete frames behind slow links |
| HTTP JPEG pull | Independent JPEG decode and high bandwidth, one request in flight | Standard Android bitmap API, one round trip per request, sequence-based freshness |
| H.264 | Better bandwidth, efficient if both hardware codecs are usable | Device encoder and Gen5W codec support need measurement, predictive frames complicate dropping and recovery |
| RTP/RTSP | A streaming stack could transport H.264 efficiently | Packet loss handling, decoder recovery, provisioning and clock semantics increase integration cost |
| Native screen sharing | Potentially avoids touching the render loop | No verified capture service matching this AGNOS and ZoomPilot render path |

Use the existing CPU screen buffer and send independent JPEGs by HTTP pull. This minimizes Gen5W codec assumptions and bounds outstanding transport work. The driving model's 20 Hz inference cadence motivates the default mirroring target of 20 FPS. Aim for evenly spaced captures at 50 ms intervals and end-to-end latency of 100 ms or less. ZoomPilot's inference and rendering cadence remains unchanged. These are design targets pending measurement on the target hardware.

Skip missed capture slots and favor the newest frame when the encoder or network falls behind. Keep pending work bounded and avoid catch-up bursts. Measure framebuffer copying, JPEG encoding and receiver load on the stock AP before revisiting H.264. Minimize CPU and GPU use and framebuffer memory traffic.

The sender exposes unauthenticated read-only viewing and discovery on the selected private network. The separate loopback publisher retains its internal credential. HTTP transmits images in cleartext. All peers with network access can receive them, so use a trusted private network during parked testing. The sender shares a single non-destructive latest-frame slot, independent of any individual viewer's polling rate.
