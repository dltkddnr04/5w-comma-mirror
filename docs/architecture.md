# Architecture

ZoomPilot draws its widget stack. The capture hook runs directly before `rl.end_drawing()`, after the final UI and debug overlays. It makes a bounded copy of the existing CPU buffer when an authenticated viewer is polling. A background thread encodes JPEG and sends it to a separate loopback publisher process. The publisher serves the newest fresh JPEG to the Android viewer. The viewer pulls asynchronously, fits frames within its window without cropping and hides them when its activity stops.

The control surface consists of locally configured connection information, bearer authorization and a read-only GET endpoint. No input events or vehicle controls are exposed. See [ADR 0001](adr/0001-jpeg-pull.md).

`GET /v1/frame` requires the viewer bearer token. An available frame returns HTTP 200 with `Content-Type: image/jpeg`, `Content-Length`, a positive `X-Frame-Sequence` and `X-Frame-Epoch`, a per-process identifier used to detect sender restarts. HTTP 204 means no fresh frame is available. The receiver uses local monotonic time and sequence advancement for freshness. Sequence gaps count skipped published frames. Wi-Fi packet loss and end-to-end latency require separate measurements.

The publisher and interest endpoints listen on loopback and use a distinct token. The read-only viewer endpoint can be bound to an explicit private IPv4 address. The renderer copies pixels and the encoder thread shares the UI process, so CPU contention and process-level isolation remain hardware acceptance concerns.
