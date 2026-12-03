# 5W Comma Mirror

Read-only mirroring for parked tests on a Hyundai Gen5W and comma four. The Android viewer displays ZoomPilot's rendered pixels with their original aspect ratio and clears stale frames when the stream stalls.

- [Architecture](docs/architecture.md)
- [Read-only multiview development build](docs/adr/0002-read-only-multiview.md)
- [Upstream compatibility](docs/compatibility.md)
- [Installation](docs/installation.md)
- [Acceptance gates](docs/validation.md)
- [APK signing and recovery](docs/signing.md)
- [Builds](https://github.com/dltkddnr04/5w-comma-mirror/actions/workflows/build.yml)

The preview targets an existing NEMESIS 1.16.9 installation. Hardware acceptance is pending. Confirm the vehicle is parked and use an isolated local network for any test with actual camera imagery.
