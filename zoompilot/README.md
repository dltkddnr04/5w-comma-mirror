# Experimental ZoomPilot renderer capture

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

The packaged installer automates initial provisioning and registers a dedicated sender service. It uses `/data/5w-comma-mirror/capture.json` for persistent configuration on AGNOS. The helper checks that location before falling back to the private per-user file. An explicit `ZOOMPILOT_CAPTURE_CONFIG` path overrides both locations. See the [installation guide](../docs/installation.md) for the normal setup, diagnostics and removal commands.
