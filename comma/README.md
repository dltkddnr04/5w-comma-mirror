# LAN sender

Use the packaged setup on the parked comma four, after connecting it to the vehicle's private Wi-Fi.

```sh
sudo ./comma/install.sh
sudo ./comma/status.sh
sudo ./comma/uninstall.sh
```

The installer prints the sender address and registers its service. Reboot while parked after install or update to load the renderer helper. On a device that can reach the same private network, open `http://<comma-ip>:8765/` for video, fullscreen and diagnostics. The default discovery port is UDP 8767. The frame and status endpoints are `/v1/frame` and `/v1/status`.

The loopback publisher uses an internally managed credential. The installer maintains the private capture configuration. Use the status command with the service journal when diagnosing startup or capture issues. See the [installation guide](../docs/installation.md).
