# Sender transaction rehearsal

Run the offline rehearsal from the repository root:

```sh
python3 scripts/rehearse_webrtc_sender_transaction.py
python3 -m unittest tests.test_sender_transaction_rehearsal tests.test_stage_webrtc_sender -v
```

To exercise the same transaction with a locally built Linux ARM64 sender
artifact, cross-build it and compare the digest with the artifact reviewed
before running the rehearsal:

```sh
(cd webrtc && GOOS=linux GOARCH=arm64 CGO_ENABLED=0 go build -mod=readonly -trimpath \
  -o /tmp/comma-mirror-rehearsal-binary ./cmd/mirror-integration)
shasum -a 256 /tmp/comma-mirror-rehearsal-binary
python3 scripts/rehearse_webrtc_sender_transaction.py \
  --candidate-binary /tmp/comma-mirror-rehearsal-binary \
  --expected-candidate-sha256 "$REVIEWED_SENDER_SHA256"
```

The artifact mode passes the binary through the existing WebRTC sender
stager. Its Go metadata confirms the build identity, Linux ARM64 and
CGO-disabled settings. The command reads this metadata without executing the
binary. The approved SHA-256 is checked both before and after staging. The
artifact replaces only the newer synthetic version in the temporary rehearsal.
Without an artifact, both versions use non-executable fixtures.

To rehearse an already staged bundle, supply the digest of its manifest from a
separate review step and an externally selected version code:

```sh
shasum -a 256 /tmp/comma-webrtc-stage/manifest.json
python3 scripts/rehearse_webrtc_sender_transaction.py \
  --candidate-stage /tmp/comma-webrtc-stage \
  --expected-stage-manifest-sha256 "$REVIEWED_STAGE_MANIFEST_SHA256" \
  --version-code 13
```

The stager's manifest binds the fixed source, binary, unit, marker, modes and
inactive default. The externally supplied digest binds the manifest itself;
the rehearsal also rechecks the binary's Go target metadata and rejects a
populated private directory. A hash stored only inside the bundle is not
authenticity evidence. This mode copies the read-only candidate into its own
temporary fake root before running the same synthetic install/update/rollback
sequence. It still does not install, sign, or prove target compatibility.

Each plan binds the approved package's bytes and file modes, the exact current
ownership manifest, and synthetic platform prerequisites. The rehearsal
explicitly approves that exact plan, then rechecks it before switching paths.
It rejects unrelated pre-existing units or manifests, unapproved downgrades,
changed package files, and unsafe filesystem objects. Exact replays are no-ops.

The fake manager models stop, register, start and readiness. Tests cover
interrupted updates before and after the commit boundary, failure of simulated
readiness, retry, rollback to the verified previous snapshot, and removal.
Recovery validates the backup before writing. Unexpected payload, unit,
manifest or private changes block recovery and leave its journal in place for
inspection. Removal cleans the fake managed installation and keeps the
synthetic private placeholder inside the rehearsal workspace. Unrelated
files and mode bits survive the transaction. The whole workspace is temporary.

There is no target path, service account mutation, activation credential or
system manager invocation. The report always uses `offline-fake-root-only`,
`synthetic-only`, `hardware_acceptance: not-run`, and `release_eligible: false`.
A simulated interruption tests recovery logic at known boundaries. It cannot
establish durability under real AGNOS storage or power loss.

For target acceptance, separately confirm the AGNOS service UID/GID and
filesystem ownership, the installed manifest and mount behavior, staged
binary/runtime compatibility, sender and capture readiness, boot and private
LAN behavior, and actual rollback/removal without disturbing the existing
installation. This rehearsal exercises only the WebRTC project-owned paths
and its synthetic manifest. It does not migrate the installed JPEG preview
or exercise a real service manager.
