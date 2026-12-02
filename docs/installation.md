# Preview installation

## Comma four test setup

Extract `comma-mirror-sender.tar.gz` into a directory owned by the AGNOS user running the UI. Follow the [capture installer guide](../zoompilot/README.md) for the exact supported renderer, environment dependencies, private configuration file and rollback. Perform this setup with the device and vehicle parked.

Provision two different random tokens. Supply the viewer and publisher tokens through `COMMA_VIEWER_TOKEN` and `COMMA_PUBLISHER_TOKEN` in the sender process environment. Set the private capture configuration to the publisher token and port 8766. Start `python3 -m comma.frame_sender --viewer-interface <wifi-interface> --discovery` from the unpacked directory. Discover the actual interface name on the sender during setup. Use `--viewer-host <comma-private-ip>` in place of `--viewer-interface` for a fixed address. The app's connection form takes the viewer token and defaults to port 8765. The source bundle can run directly with Python. Automatic AGNOS boot/service provisioning remains pending.

## Gen5W

Download the preview artifact from the [successful build run](https://github.com/dltkddnr04/5w-comma-mirror/actions/workflows/build.yml). Extract the artifact and use `comma.mirror-usb.zip` for USB installation.

1. Park the vehicle and leave the Android head unit running. Use an existing NEMESIS 1.16.9 installation.
2. Extract the USB archive to the USB drive root. The root should contain `NEMESIS.data` and the `packages` directory.
3. Insert the drive and confirm the single APK package in NEMESIS Manager. Select **5W Comma Mirror** under **My Packages** and tap **Launch**.
4. Enter the viewer token and confirm the vehicle is parked. Select **Connect** to discover the sender when the address is blank. If discovery times out, enter the sender's private IPv4 address and port manually. Android Back returns from the viewer.
5. To remove the app, select its row in **My Packages** and tap **Uninstall**.

The archive contains the ordinary Android viewer and package descriptors. Distribution builds use the pinned project key. The first project-signed package may require uninstalling the previously published v0.1.0-preview.1 before reinstalling. See [signing migration](signing.md#migration-from-v010-preview1).
