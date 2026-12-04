# Preview installation

## Comma four test setup

Join the comma four to the vehicle's private Wi-Fi while parked. Download and extract `comma-mirror-sender.tar.gz` from the [GitHub releases](https://github.com/dltkddnr04/5w-comma-mirror/releases). From the extracted directory, run:

```sh
sudo ./comma/install.sh
```

The installer identifies the ZoomPilot checkout, checks the pinned renderer and Python dependencies, selects the addressed Wi-Fi interface, writes a private capture configuration under `/data/5w-comma-mirror`, and enables and starts the dedicated sender service. Installation prints the address to use on Gen5W or in a browser. After installing, reboot the comma four while parked to load the renderer hook. The service is enabled for subsequent boots.

The installer refuses unsupported renderers, conflicting files and ambiguous Wi-Fi interfaces. Use `--openpilot-root /path/to/openpilot` or `--interface wlan0` to disambiguate a known installation. Revert a previous manual renderer patch with its own installer first. Installation checks dependencies already available on the device. The pinned AGNOS boot script mounts `/home` on a volatile overlay, so provisioning state and capture settings live under `/data`. [AGNOS boot source](https://github.com/commaai/agnos-builder/blob/80a7ead0292c317c3df7e8eceb94e87dfafbad05/userspace/root/usr/comma/boot.sh)

On verified AGNOS ext4, setup and removal temporarily follow the AGNOS package helper's root remount pattern to write or remove the dedicated unit and enablement link, then restore the original mount state. Unsupported mounts cause setup to stop. The installer changes only its own unit, managed data and the pinned ZoomPilot capture hook. [AGNOS package setup source](https://github.com/commaai/agnos-builder/blob/80a7ead0292c317c3df7e8eceb94e87dfafbad05/userspace/root/usr/comma/apt_setup.sh)

Use the same extracted bundle for diagnostics and removal:

```sh
sudo ./comma/status.sh
sudo ./comma/uninstall.sh
```

Status checks the installation and service without printing tokens. Uninstall stops and disables the service, removes its managed files, and restores the pinned renderer bytes. Reboot while parked to unload the running capture helper. See the [capture installer guide](../zoompilot/README.md) for the source-compatibility gate.

## Update from preview.2

Extract the new sender archive into a fresh directory. On the parked comma four, run the new bundle's `sudo ./comma/install.sh` over the existing managed installation, including installations that used the temporary 0755 fix. Then reboot while parked and run `sudo ./comma/status.sh`. Open `http://<comma-ip>:8765/` on the same private network to verify capture before testing Gen5W.

Install the new Gen5W USB package through NEMESIS Manager. The project certificate is the same as preview.2.

## Test the multiview development build over preview.4

Use the sender archive and Gen5W USB package from the same development build. Run `sha256sum -c SHA256SUMS` after extraction of the GitHub Actions artifact. Park the vehicle, extract the sender archive to a new directory on comma four and run `sudo ./comma/install.sh` from that directory. Reboot comma four to load the updated helper, then run `sudo ./comma/status.sh` and open the sender address in a browser. Install the new USB package in NEMESIS Manager over the existing app to retain its address and port settings. An already-installed preview.4 launcher tile uses the same Android activity.

The development sender can display the ZoomPilot UI if capture succeeds on the device. Wide and narrow camera slots require a source adapter and show a waiting state on the stock installation. The driver slot remains private, and remote input is disabled.

## Gen5W

Download the preview artifact from the [successful build run](https://github.com/dltkddnr04/5w-comma-mirror/actions/workflows/build.yml). Extract the artifact and use `comma.mirror-usb.zip` for USB installation.

1. Park the vehicle and leave the Android head unit running. Use an existing NEMESIS 1.16.9 installation.
2. Extract the USB archive to the USB drive root. The root should contain `NEMESIS.data` and the `packages` directory.
3. Insert the drive and confirm the single APK package in NEMESIS Manager. Select **5W Comma Mirror** under **My Packages** and tap **Launch**.
4. The app uses a saved address or starts discovery. If discovery times out, enter the sender's private IPv4 address and port in **Settings**. Android Back returns from the viewer.
5. To remove the app, select its row in **My Packages** and tap **Uninstall**.

The archive contains the ordinary Android viewer and package descriptors. Distribution builds use the pinned project key. The first project-signed package may require uninstalling the previously published v0.1.0-preview.1 before reinstalling. See [signing migration](signing.md#migration-from-v010-preview1).

## Optional stock app-menu tile

Install the viewer through NEMESIS first. The optional stock-menu tile requires HMG-API 1.1.0 or newer; a working Viewer install in NEMESIS Manager by itself does not register the stock-menu tile. HMG-API 1.0.2 does not satisfy this module's declared minimum. Do not lower the requirement or replace an active HMG-API installation just to force the tile to appear. On a compatible car with a supported HMG-API version already installed, place the signed Comma Mirror launcher mod ZIP in `HMGAPI/updates/` on the USB drive. Open HMG-API, check USB updates, review the author and change plan, and apply the mod. Restart the head unit if HMG-API requests it and look for **Comma Mirror** in the stock all-apps menu. The tile targets the viewer activity directly. Remove or disable the launcher mod from HMG-API to clear the tile. The viewer remains available from NEMESIS Manager. [HMG-API launcher interface](https://github.com/Open-HMG/HMG-API/blob/v1.1.0/docs/mod-reference.md)

The viewer paints its own Activity window and video background black so
app-owned layout gaps are not white. It does not hide or draw over the Android
or vehicle system bars or other OEM windows. A visible strip outside the app
window, and the final appearance of the launcher tile, must be checked on
parked target hardware.
