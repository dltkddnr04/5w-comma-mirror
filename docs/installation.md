# Installation

The current product is WebRTC-only. The previous JPEG/HTTP application and
sender are no longer built or supported; there is no in-place JPEG migration
or fallback. Historical GitHub releases are retained as historical artifacts.

## comma four sender

Use the reviewed `webrtc-sender-stage-unsigned` artifact from a successful
trusted-main Actions run. Verify its archive digest from an independently
reviewed source, then use the bundled `install.sh` flow documented in
[WebRTC sender installation](webrtc-sender-installation.md). The ordinary
placement path is inactive. The combined parked test action requires a
separate exact plan approval, real target evidence, private TLS enrollment,
and compatible runtime checks. A running unit uses systemd's bounded
failure-restart policy; it does not enable boot startup.

The installer writes its service unit only to `/run/systemd/system`. It never
remounts `/` or writes `/etc`. Before registration it verifies that `/run` is
a single `tmpfs` mount and that the unit directory is on that same filesystem;
otherwise it fails closed. Because `/run` is volatile, registration is for
the current boot only. No real systemd activation, V4L2 stream, or physical
sender installation is claimed by the local tests.

After a reboot, the persistent approval marker and private TLS enrollment are
preserved, but the volatile unit is absent. The supported recovery command
`plan-restore` / `restore` revalidates their ownership and hashes, then
re-registers the already-approved unit for the current boot. This is a
reviewed manual recovery path; automatic restoration at boot is not currently
supported because the target's persistent system-unit path is read-only and
the project does not install or modify a stock boot hook. This is also
consistent with the pinned ZoomPilot boot flow: `launch_chffrplus.sh` performs
AGNOS initialization and directly starts `openpilot/system/manager/manager.py`;
`process_config.py` owns the managed process list and passes it through
ZoomPilot's `extend_procs`, whose pinned implementation adds only fixed
ZoomPilot-owned processes. Neither file exposes a supported external
third-party service registration hook. Patching either stock path would be an
unsupported change to ZoomPilot. Systemd's documented system-unit search path
includes `/etc`, `/run`, and `/usr` unit directories, not `/data`; the
owner-reported target has `/etc` on read-only ext4 and `/run` is volatile. The product
therefore keeps reviewed manual `plan-restore` / `restore` recovery and does
not invent a persistent launcher or boot hook.

Evidence: [pinned ZoomPilot launcher](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/launch_chffrplus.sh),
[pinned manager process registry](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/manager/process_config.py),
[pinned ZoomPilot process-list extension](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/sunnypilot/system/manager/processes.py),
and the [systemd unit search path](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html#System%20Unit%20Search%20Path).

The capture hook targets only the exact pinned ZoomPilot renderer and emits
owned RGBA data over a private Unix socket. UI process restart, actual
capture/encoding, recorder coexistence, and recovery require parked hardware
acceptance. The stock ZoomPilot recording pipeline and vehicle behavior are
outside this installer.

For new private LAN enrollment, the sender certificate carries IP SANs for
every usable address in the explicitly selected `/24`–`/30` subnet (at most 254
addresses). This avoids creating a leaf identity valid for thousands of LAN
addresses. The private key and pinned certificate stay the device identity
when DHCP assigns another address on that same enrolled interface/subnet.
After initial pairing, the Android viewer may rediscover and reconnect to that
same device automatically only on the enrolled route and subnet, and only when
the unchanged pinned certificate verifies the new IP SAN. Different
interfaces, subnets, uncertified addresses, and unregistered certificates
fail closed.
This applies to new enrollments. An existing single-IP enrollment is not
rewritten; it continues only at its original address and requires a separately
reviewed re-enrollment before DHCP movement.

## Gen5W Android viewer

Use the protected signing workflow described in [APK signing](signing.md) to
produce a signed WebRTC product APK and NEMESIS Manager/USB archives. The
unsigned Actions candidate is not an installable update. Keep the existing
package ID and signing certificate; NEMESIS installation and update behavior
still require a parked Gen5W check.

1. Verify the archive checksums and the signed APK certificate against the
   documented fingerprint.
2. If the currently installed app is from the retired JPEG build, uninstall
   that app in NEMESIS first; the WebRTC app does not migrate its runtime or
   settings. Then install the NEMESIS USB package through the existing Manager.
3. Import the local `viewer-enrollment.json` certificate/address in viewer
   settings, review it, then enter the current eight-digit PIN issued by the
   comma MICI panel's **Gen5W enrollment** control. Do not use a Browser PIN.
   Pairing creates an independent revocable Gen5W credential;
   discovery only suggests an address and does not enroll trust or access.
4. Confirm actual video, aspect fit, stale-frame clearing, and OEM warning /
   rear-camera priority while parked.
5. Verify update and removal rollback on the target before regular use.

These are hardware acceptance steps, not claims that the target has passed.
