# 5W Comma Mirror

Read-only, WebRTC-only mirroring for parked evaluation on Hyundai Gen5W and comma four. The current product path uses a maintained native WebRTC receiver and a separately installed comma sender. The former JPEG/HTTP polling implementation has been removed; there is no JPEG fallback or migration mode.

- [Architecture and acceptance status](docs/architecture.md)
- [Development roadmap](docs/roadmap.md)
- [Installation and update](docs/webrtc-sender-installation.md)
- [Validation gates](docs/validation.md)
- [Android WebRTC build and compatibility](docs/android-webrtc.md)
- [APK signing and recovery](docs/signing.md)
- [Pinned ZoomPilot source evidence](zoompilot/ROAD_FEED.md)
- [Actions candidate workflow](https://github.com/dltkddnr04/5w-comma-mirror/actions/workflows/webrtc-candidate.yml)

The app retains package ID `io.github.dltkddnr04.commamirror` and HMG-API launcher activity `com.nemesis.viewer.MainActivity`. A previously installed JPEG edition is not compatible with the WebRTC-only build and must be removed before installing the replacement. Historical releases remain available as historical artifacts; this repository no longer builds or maintains their runtime.

Software tests do not establish hardware acceptance. Actual comma capture/encoding, Gen5W decode/display, parked installation/update/rollback and OEM display priority remain separate acceptance gates. Do not infer road-use suitability or measured FPS/latency from synthetic tests.
