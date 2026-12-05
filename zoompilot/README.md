# Experimental ZoomPilot renderer capture

> **Lifecycle note:** this page describes the legacy preview hook and its
> loopback JPEG publisher. Raw RGBA `AF_UNIX` remains off by default. An
> explicitly activated WebRTC sender uses its mode-0600 `private/approved`
> marker to select the fixed `private/ui.sock`; no renderer environment edit
> is needed. The sender installer refuses activation unless the exact pinned
> renderer patch and helper bytes are present. Creating or removing that marker
> takes effect when the ZoomPilot UI process next imports the hook. The legacy
> JPEG service and its files are left installed and unchanged. The road/driver
> adapters remain software-only; Driver stays unavailable by default.
> Do not treat this experimental hook or the adapter unit tests as a verified
> 4-feed/WebRTC product path. See [architecture status](../docs/architecture.md)
> and [source evidence](ROAD_FEED.md).

This optional patch captures the final raylib CPU framebuffer after widgets and
debug overlays have drawn, immediately before `rl.end_drawing()`. It does not
modify control, driving, or vehicle code. Nothing is installed or activated by
default.

## Compatibility gate

`install_capture.py` is pinned to `zoompilot/zoompilot` commit
`62258a0d7ca1cbcf2267013bf2f77319fddb3ba0`, renderer Git blob
`0b3c774c82152b03f26c207a959e5562953b5363`. Installation requires the target
`openpilot/system/ui/lib/application.py` to hash to that exact Git blob and
requires the helper destination not to exist. Uninstall verifies that the
renderer changes exactly restore the pinned blob and that the helper is
unchanged. The installer is reversible and intentionally refuses modified
targets.

## Install manually (not activated here)

From this repository, point at an OpenPilot checkout:

```sh
python3 zoompilot/install_capture.py install /path/to/openpilot
```

Set `ZOOMPILOT_CAPTURE_URL` to the loopback publisher base URL and
`ZOOMPILOT_CAPTURE_TOKEN` to its distinct publisher token in the UI process
environment. The hook accepts only plain HTTP to `localhost` or a loopback IP;
it uses a direct connection that bypasses proxies and does not follow redirects.
With either unset (or a non-loopback URL), the hook is a no-op. For persistent
configuration, the capture worker reads `~/.config/zoompilot/capture.json` once
after its first renderer callback; config file I/O and all network work stay
off the UI thread. The file must be a regular file with no group/other
permission bits. Create it with mode `0600` and this shape:

```json
{"url":"http://127.0.0.1:8766","token":"<publisher-token>"}
```

Environment variables override matching file values. While no authenticated
receiver has declared interest, the render thread only consults a cached flag.
During an active request it takes at most one pending framebuffer copy;
encoding and upload run on a daemon thread, and stale queued frames are
replaced. The bridge contract is `GET /v1/capture/interest` with
publisher-token-authenticated JSON `{"interested": true}` and
`POST /v1/capture` with authenticated `image/jpeg` bytes. The publisher token
and viewer token are separate; the viewer service may bind to an RFC1918
interface, while this hook only talks to the loopback publisher. Frame
dimensions are capped at 3840×2160 and 8,294,400 pixels, and capture is capped
at five frames per second while a viewer is active.

The worker posts a fixed, redacted v1 diagnostics snapshot to the authenticated
loopback publisher at `POST /v1/capture/diagnostics` every five seconds. It
contains bounded counters for helper loads/calls, interest checks, captures,
queue drops, encoding and uploads; recent copy/interest/encode/upload timings;
frame dimensions, JPEG size and capture FPS; and a fixed error code. It never
includes the token, URL, file paths, exception text or traceback. Errors are
also written to the sender service log as a rate-limited enum-only line. The
renderer callback does no logging, HTTP, configuration reads or JPEG work.

To revert:

```sh
python3 zoompilot/install_capture.py uninstall /path/to/openpilot
```

This implementation uses a background thread for JPEG encoding. A separate
process would require serializing the full framebuffer across a process
boundary, adding a second full-frame copy to this low-frequency on-demand path.
The renderer thread copies at most one bounded frame during an active request;
it never waits for encoding or network I/O, and hook exceptions are contained
before returning to the UI loop. Pillow and NumPy must be available in the
OpenPilot UI environment for JPEG uploads. The pinned source documents that the
CPU screen rows are bottom-up; the encoder flips them for normal image display.
The pinned recorder reads this screen as four-channel RGBA (`-pix_fmt rgba`);
the hook rejects other dtypes/layouts and removes alpha only after flipping.

The packaged installer automates initial provisioning and registers a dedicated sender service. It uses `/data/5w-comma-mirror/capture.json` for persistent configuration on AGNOS. The helper checks that location before falling back to the private per-user file. An explicit `ZOOMPILOT_CAPTURE_CONFIG` path overrides both locations. See the [installation guide](../docs/installation.md) for the normal setup, diagnostics and removal commands.

The separate road-camera stream adapter is not enabled because the pinned
VisionIPC buffer ownership and reader-slot contracts are unavailable. See
[`ROAD_FEED.md`](ROAD_FEED.md) for the upstream evidence and limits.
