# Sender transaction rehearsal

Run the offline rehearsal from the repository root:

```sh
python3 scripts/rehearse_webrtc_sender_transaction.py
python3 -m unittest tests.test_sender_transaction_rehearsal tests.test_stage_webrtc_sender -v
```

The rehearsal creates a sentinel-guarded temporary fake root and accepts no target path. It uses synthetic compatibility metadata and a non-executable fixture payload, then exercises initial staging, an update, recovery after interruption between payload and unit activation, a later successful update, and explicit rollback to the retained prior package. It checks the project-owned files and unit independently, preserves unrelated user files and a private-directory placeholder, and patches subprocess execution to fail if attempted. Its JSON result is always marked `offline-fake-root-only`, `synthetic-only`, and `release_eligible: false`.

This is a filesystem transaction rehearsal only. It does not establish AGNOS path, ownership, mount, rename durability, service-manager, boot, encoder, network, or ZoomPilot compatibility. It does not install or start a service and is not evidence of installation or hardware acceptance. A real deployment still needs read-only target compatibility evidence followed by a separately authorized parked-device acceptance and rollback.
