# Preview installation

## Comma four test setup

Join the comma four to the vehicle's private Wi-Fi while parked. Download and extract `comma-mirror-sender.tar.gz` from the [GitHub releases](https://github.com/dltkddnr04/5w-comma-mirror/releases). From the extracted directory, run:

```sh
sudo ./comma/install.sh
```

The installer identifies the ZoomPilot checkout, checks the pinned renderer and Python dependencies, selects the addressed Wi-Fi interface, writes a private capture configuration under `/data/5w-comma-mirror`, and enables and starts the dedicated sender service. Installation prints the viewer token and address to enter on Gen5W. Keep that output private. After installing, reboot the comma four while parked to load the renderer hook. The service is enabled for subsequent boots.

The installer refuses unsupported renderers, conflicting files and ambiguous Wi-Fi interfaces. Use `--openpilot-root /path/to/openpilot` or `--interface wlan0` to disambiguate a known installation. Revert a previous manual renderer patch with its own installer first. Installation checks dependencies already available on the device. The pinned AGNOS boot script mounts `/home` on a volatile overlay, so provisioning state and capture settings live under `/data`. [AGNOS boot source](https://github.com/commaai/agnos-builder/blob/80a7ead0292c317c3df7e8eceb94e87dfafbad05/userspace/root/usr/comma/boot.sh)

On verified AGNOS ext4, setup and removal temporarily follow the AGNOS package helper's root remount pattern to write or remove the dedicated unit and enablement link, then restore the original mount state. Unsupported mounts cause setup to stop. The installer changes only its own unit, managed data and the pinned ZoomPilot capture hook. [AGNOS package setup source](https://github.com/commaai/agnos-builder/blob/80a7ead0292c317c3df7e8eceb94e87dfafbad05/userspace/root/usr/comma/apt_setup.sh)

Use the same extracted bundle for diagnostics and removal:

```sh
sudo ./comma/status.sh
sudo ./comma/uninstall.sh
```

Status checks the installation and service without printing tokens. Uninstall stops and disables the service, removes its managed files, and restores the pinned renderer bytes. Reboot while parked to unload the running capture helper. See the [capture installer guide](../zoompilot/README.md) for the source-compatibility gate.

## Gen5W

Download the preview artifact from the [successful build run](https://github.com/dltkddnr04/5w-comma-mirror/actions/workflows/build.yml). Extract the artifact and use `comma.mirror-usb.zip` for USB installation.

1. Park the vehicle and leave the Android head unit running. Use an existing NEMESIS 1.16.9 installation.
2. Extract the USB archive to the USB drive root. The root should contain `NEMESIS.data` and the `packages` directory.
3. Insert the drive and confirm the single APK package in NEMESIS Manager. Select **5W Comma Mirror** under **My Packages** and tap **Launch**.
4. Enter the viewer token and confirm the vehicle is parked. Select **Connect** to discover the sender when the address is blank. If discovery times out, enter the sender's private IPv4 address and port manually. Android Back returns from the viewer.
5. To remove the app, select its row in **My Packages** and tap **Uninstall**.

The archive contains the ordinary Android viewer and package descriptors. Distribution builds use the pinned project key. The first project-signed package may require uninstalling the previously published v0.1.0-preview.1 before reinstalling. See [signing migration](signing.md#migration-from-v010-preview1).
