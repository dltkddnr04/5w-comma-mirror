# 5W Comma Mirror

Read-only mirroring for parked evaluation on a Hyundai Gen5W and comma four. The released single-feed viewer remains the legacy preview path. M2 now contains source-adapter modules for ZoomPilot UI, road-camera VisionIPC, and consent-gated driver data, but they are not connected to a sender, WebRTC transport, Android decoder, or display yet. See [current architecture status](docs/architecture.md).

- [Architecture](docs/architecture.md)
- [M2 source-adapter decision](docs/adr/0003-read-only-source-adapters.md)
- [Superseded M1 transport exploration](docs/adr/0002-read-only-multiview.md)
- [Upstream compatibility](docs/compatibility.md)
- [Installation](docs/installation.md)
- [Acceptance gates](docs/validation.md)
- [APK signing and recovery](docs/signing.md)
- [Builds](https://github.com/dltkddnr04/5w-comma-mirror/actions/workflows/build.yml)

The preview targets an existing NEMESIS 1.16.9 installation. Hardware acceptance is pending. Confirm the vehicle is parked and use an isolated local network for any test with actual camera imagery.
