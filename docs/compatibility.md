# Compatibility

| Upstream | Ref examined | Evidence |
| --- | --- | --- |
| ZoomPilot stable branch | [62258a0d7ca1cbcf2267013bf2f77319fddb3ba0](https://github.com/zoompilot/zoompilot/commit/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0) | The [application render loop](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/ui/lib/application.py) draws the widget stack in Python/Raylib and exposes a CPU screen buffer through `rl.cpu.screen()`. The existing `RECORD` option sends the buffer through a queue to FFmpeg and writes MP4. |
| ZoomPilot development head | [9597764bc3083546b1c5c103b20f8cc57cb60838](https://github.com/zoompilot/zoompilot/commit/9597764bc3083546b1c5c103b20f8cc57cb60838) | Recorded for tracking. Compatibility must be established per source revision. |
| NEMESIS 1.16.9 | [809e966ecdda4d6483ed8188fa80e84a95a5e458](https://github.com/xwtk/hmg_nemesis/commit/809e966ecdda4d6483ed8188fa80e84a95a5e458) | The [package spec](https://github.com/xwtk/hmg_nemesis/blob/809e966ecdda4d6483ed8188fa80e84a95a5e458/05-Packages.md) shows descriptor 1.1, APK app entries, USB install and ordinary Manager launch/removal. It references KitKat for the documented unit. |
| Comma4-UI-Streamer | [4cd44f05083df45eee18c39af0d895329b07758a](https://github.com/peterclampton/Comma4-UI-Streamer/commit/4cd44f05083df45eee18c39af0d895329b07758a) | Uses Raylib texture readback and Pillow JPEG on the render callback, keeps a latest JPEG, and exposes browser/MJPEG, snapshot and telemetry endpoints. Installer modifies application and launch environment and reapplies its patch at boot. Its regex expects a render texture member absent in the examined ZoomPilot source. The documented 20 FPS patch default is a target, with no benchmark found. MIT source was consulted for comparison. |

## M2 source-adapter compatibility

The adapters reference only ZoomPilot commit
[`62258a0d7ca1cbcf2267013bf2f77319fddb3ba0`](https://github.com/zoompilot/zoompilot/commit/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0).
The exact pinned [`visionipc_py.cc`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/msgq_repo/msgq/visionipc/visionipc_py.cc)
exports `VisionBuf.data` as a memoryview and provides width, height, stride,
UV offset, and client frame ID/SOF/EOF/valid fields; it does not expose a
`VisionBuf.len` Python property. Road adapters derive byte length from the
exported memoryview and copy it before buffer reuse. The pinned
[`visionipc.py`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/visionipc.py)
maps narrow, cabin, and wide to stream IDs 0, 1, and 2.

The pinned [`timing.h`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/common/timing.h)
implements `nanos_since_boot()` with `CLOCK_BOOTTIME`. The pinned Cereal
[`messaging.new_message`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/cereal/messaging/__init__.py)
sets `logMonoTime` from Python `time.monotonic()`, a distinct clock domain.
M1 typed IPC v2 carries clock domain explicitly; freshness checks and
diagnostics must not subtract camera BOOTTIME from Cereal MONOTONIC timestamps.

The pinned [`loggerd.h`](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/loggerd/loggerd.h)
selects HEVC for ordinary device encoding and defines separate H.264
livestream topics. Those topics require the existing live-stream process
path; the project does not activate it. The actual hardware source availability
and VisionIPC reader-slot capacity have not been measured.

[comma four specifications](https://www.comma.ai/shop/comma-four) identify Snapdragon 845 MAX and Wi-Fi. The [AGNOS builder at 80a7ead0292c317c3df7e8eceb94e87dfafbad05](https://github.com/commaai/agnos-builder/tree/80a7ead0292c317c3df7e8eceb94e87dfafbad05) identifies AGNOS as Ubuntu-based and lists comma four support. ZoomPilot main defaults to AGNOS 20.6 in its pinned [launch environment](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/launch_env.sh). Confirm the installed AGNOS release, Python environment, active display backend, CPU buffer layout and actual capture resolution on the test device.

Android API 19 is a provisional compatibility floor based on the NEMESIS documentation. Gen5W firmware variants, codec enumeration, H.264 profiles and sustained decoding throughput remain unmeasured. NEMESIS package compatibility metadata uses `any` because an exact vehicle/firmware allowlist has yet to be measured. The supported test configuration is already-installed NEMESIS 1.16.9 on an Android-based Gen5W.

Verify that the stock AP allows IP traffic between the AVNT and comma four and whether it forwards discovery datagrams. The AP name alone gives no evidence of routing or isolation.
