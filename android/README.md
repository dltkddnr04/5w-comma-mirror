# Android viewer

5W Comma Mirror opens to a video surface and connects to the saved server or discovers one over the private LAN. Use **Settings** to enter a private IPv4 address and port manually, and **Info** to inspect receiver diagnostics. Fullscreen places the controls vertically on the left and fits the image to its maximum uncropped size. Use while parked.

The app pulls JPEG frames from `/v1/frame`. It treats repeated sequence numbers as ordinary polls and uses new sequence numbers to refresh its stale-frame timer. The sender epoch lets the receiver accept a new sequence after a server restart.

The app uses package `io.github.dltkddnr04.commamirror` and activity `com.nemesis.viewer.MainActivity`. The Gradle debug build is for development. Use the [project signing procedure](../docs/signing.md) for distribution.
