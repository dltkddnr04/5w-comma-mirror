# Architecture

ZoomPilot draws the existing widget stack. The intended capture point is directly before `rl.end_drawing()`, after the final UI and debug overlays. The capture side publishes bounded snapshots for a separate encoder. The HTTP process serves only the most recent fresh JPEG. The Android viewer pulls frames asynchronously, fits them within its window without cropping and suspends displaying frames when its activity stops.

The control surface consists of locally configured connection information, bearer authorization and a read-only GET endpoint. No input events or vehicle controls are exposed. See [ADR 0001](adr/0001-jpeg-pull.md).

`GET /v1/frame` requires `Authorization: Bearer <token>`. An available frame returns HTTP 200 with `Content-Type: image/jpeg`, `Content-Length` and a positive `X-Frame-Sequence`. HTTP 204 means no fresh frame is available. The receiver uses local monotonic time and sequence advancement for freshness. Sequence gaps can indicate skipped frames. They do not measure Wi-Fi packet loss. End-to-end latency requires a separate measurement.
