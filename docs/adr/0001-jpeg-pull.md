# ADR 0001 — Latest-frame JPEG pull for the parked preview

| Option | Source and receiver cost | Compatibility and latency |
| --- | --- | --- |
| Reuse recording output | Existing screen pixels and FFmpeg, with synchronous queue writes and MP4 output | Recording snapshots precede several overlays, buffered file output adds latency |
| HTTP MJPEG | Independent JPEG decode and high bandwidth, multipart parser and persistent writes | TCP can buffer obsolete frames behind slow links |
| HTTP JPEG pull | Independent JPEG decode and high bandwidth, one request in flight | Standard Android bitmap API, one round trip per request, sequence-based freshness |
| H.264 | Better bandwidth, efficient if both hardware codecs are usable | Device encoder and Gen5W codec support need measurement, predictive frames complicate dropping and recovery |
| RTP/RTSP | A streaming stack could transport H.264 efficiently | Packet loss handling, decoder recovery, provisioning and clock semantics increase integration cost |
| Native screen sharing | Potentially avoids touching the render loop | No verified capture service matching this AGNOS and ZoomPilot render path |

Use the existing CPU screen buffer as the capture candidate and send independent JPEGs by HTTP pull. This minimizes Gen5W codec assumptions and bounds outstanding transport work. Measure the CPU buffer copy, JPEG encoder and receiver under the actual AP before revisiting H.264. A 30 FPS frame interval is about 33 ms, and request turnaround plus encoding and decode can consume that budget. The 30 FPS and 100 ms end-to-end figures are targets.

The preview uses bearer authorization over local HTTP and assumes an isolated trusted test network. HTTP leaves images and credentials visible to peers capable of intercepting traffic. Confirm AP isolation before carrying any real camera imagery and evaluate authenticated encryption before broader use.
