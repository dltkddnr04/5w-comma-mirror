# Nemesis Viewer for Android

A standard user-launched Android app for viewing an authorized private-network frame service. It requires an explicit manual parked confirmation before connecting; the app cannot verify the vehicle's hardware park state.

## Build

Requirements: JDK 17, Gradle 8.9, and Android SDK Platform 35.

```sh
gradle -p android assembleDebug
```

The development APK is written to `android/app/build/outputs/apk/debug/app-debug.apk`. Use the [project signing procedure](../docs/signing.md) for local distribution builds.

Application ID: `io.github.dltkddnr04.commamirror`
Launcher activity: `com.nemesis.viewer.MainActivity`

The host accepts RFC1918 IPv4 addresses and `127.0.0.1`. For the Android emulator, `10.0.2.2` points to the host machine. Enter the bearer token and use **Discover server** (authenticated UDP broadcast on port 8767) or manually enter a private IPv4 and port. Discovery fills and persists the address and port; manual entry and **Save settings** remain available.

## Frame protocol

The app sends `GET /v1/frame` with `Authorization: Bearer <token>`. It displays `200 image/jpeg` responses with a positive, strictly increasing `X-Frame-Sequence`; optional `X-Frame-Epoch` lets a restarted sender begin a new sequence. `204` increments the gap diagnostic and preserves the last image until the 1.5 second stale deadline. Image payloads are capped at 8 MiB, decoded to at most roughly four megapixels, and shown with `FIT_CENTER`. Frames expire after 1.5 seconds without an update, even if a network read is blocked. Successful reads poll at up to about 30 Hz; empty and error responses use a short backoff. Leaving the foreground hides the last frame immediately. A connected-only full-screen mode keeps Back, Settings, and Diagnostics controls available.

Stable view IDs are provided for UI automation: `server_host`, `server_port`, `bearer_token`, `parked_confirmation`, `save_settings`, `connect_toggle`, `frame_image`, `frame_placeholder`, `diagnostics`, `discover_server`, `fullscreen_toggle`, `fullscreen_back`, `fullscreen_settings`, and `fullscreen_diagnostics`.
