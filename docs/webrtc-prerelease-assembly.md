# Maintained WebRTC preview: offline assembly preflight

This procedure prepares a reviewable asset manifest for a future preview. It
does not sign an APK, copy or upload release assets, create a tag, publish a
GitHub release, install software, or activate the sender. Its output always
sets `release_eligible` and `publication_authorized` to `false`.

The sender artifact currently produced by `Maintained WebRTC JNI validation`
includes a combined installer bundle whose ARM64 payload is **unsigned and
inactive**. The release should carry that combined bundle, not the standalone
staging tree and source fragments. No service is registered or enabled by
extracting the archive. The preflight records that
classification and must not be used to describe the full product as installable.
Target service, account, encoder, readiness, update and rollback acceptance
still need to be established on supported hardware before a normal product
release can be approved.

## Phase 1: protected signed candidate and parked acceptance

1. On the exact reviewed `main` commit, complete **Maintained WebRTC JNI
   validation** successfully. Its trusted push run must produce both the
   product unsigned artifact and the `webrtc-sender-stage-unsigned` artifact.
   Save the run JSON and its artifact-list JSON from the GitHub Actions read
   API for the same run. These records are inputs for local cross-checking;
   they do not replace a human review of the source run and artifact.
2. Use **Protected WebRTC parked-test signing** with the existing protected
   `android-release` environment and existing project signing key. Keep its
   artifact classified as a parked-test candidate. Do not copy signing
   credentials to the local machine. Check the APK's pinned certificate, v1
   compatibility, version and ABI through the existing signing/package gates.
3. Independently perform the parked Gen5W and comma four checks in
   [the parked acceptance checklist](webrtc-product-parked-acceptance.md).
   Gather receipts only from observed runs. Bind the receipts to the exact
   source SHA, signed APK, previous installed APK, launcher metadata, pinned
   signer, ABI and version. Emulator or synthetic results do not satisfy the
   hardware cases. If a fact cannot be observed, leave its gate open.
4. Keep the sender ZIP, installer-source ZIP, sender run metadata and GitHub
   artifact digest from that same exact-source Actions run. The external
   Actions artifact digest is required because the ZIP's own `SHA256SUMS` is
   an integrity list, not an authenticity proof.

## Phase 2: offline asset preflight and human-controlled publication

Run from a clean checkout whose `HEAD` equals the reviewed source SHA. Keep all
inputs read-only and place the proposal output outside the checkout and input
directories. The following is a template; replace each path/value with the
reviewed artifact and observed evidence. It makes no network or GitHub calls.

```sh
python3 -m scripts.propose_webrtc_prerelease \
  --package-dir /path/to/signed-candidate \
  --previous-apk /path/to/previous-signed-apk \
  --launcher launcher/comma-mirror \
  --tools /path/to/android-sdk/build-tools/35.0.0 \
  --apkanalyzer /path/to/android-sdk/cmdline-tools/latest/bin/apkanalyzer \
  --evidence /path/to/observed-release-evidence \
  --sender-artifact /path/to/downloaded-sender-actions-artifact.zip \
  --sender-run /path/to/source-run.json \
  --sender-artifacts /path/to/source-run-artifacts.json \
  --sender-run-id 123456789 \
  --sender-artifact-digest sha256:REPLACE_WITH_GITHUB_ARTIFACT_DIGEST \
  --source-sha REPLACE_WITH_40_CHARACTER_SOURCE_SHA \
  --tag v0.2.0-preview.2 \
  --version 0.2.0-preview.2 \
  --version-code 7 \
  --abi armeabi-v7a \
  --previous-manager-version 0.2.0.0 \
  --output /path/outside-inputs/proposed-prerelease.json
```

The command reuses the strict APK/Manager/USB signer and package validator,
checks the exact-source successful `main` push run and artifact digest, inspects
the staged ARM64 executable and Go build metadata, checks the exact sender and installer-source inventories, verifies the combined
installer using its bundled manifest digest and the same staged payload, and
runs the existing release-evidence gate. It
rejects explicit synthetic hardware evidence. The resulting JSON records the
five payload assets (APK, Manager ZIP, USB ZIP, combined sender installer
archive, and installer bundle manifest digest), their hashes, the proposed unified `SHA256SUMS`, run provenance,
and evidence receipt hashes. The HMG-API launcher metadata is validated and
bound by the existing evidence contract. Without the explicit launcher inputs
below, the proposal records `hmgapi_launcher.status=not-included` and
`product_completeness=incomplete_hmgapi_launcher_omitted`; it is not a complete
product preview. The protected parked-test workflow still uploads only the
APK, Manager, USB and checksums by default. When explicitly requested for
ARMv7, its separate [launcher job](../launcher/README.md#build-the-three-launcher-attachments)
can upload a verified, pre-signed launcher attachment after APK signing. It
does not publish a release or change this offline proposal's evidence checks.
The target remains `NEEV.KOR.` firmware `260902`, mapped but not vehicle-verified.

To prepare a proposal that includes the separate HMG launcher, explicitly add
all four inputs below to the command above. The module SHA must come from the
module supplier's independent published manifest or approved handoff, not from
the module itself. The proposal calls the existing package path, which checks
the exact module bytes and target manifest, verifies the author signature with
the pinned SDK and public author UUID, and adds the signed mod plus its NEMESIS
Manager and USB wrappers to the asset and checksum inventory. Partial inputs
or inputs without the explicit flag are rejected. The candidate workflow and
its ordinary APK-only test path remain unchanged.

```sh
  --include-hmgapi-launcher \
  --hmgapi-signed-mod /path/to/approved/comma-mirror-0.1.2.zip \
  --hmgapi-signed-mod-sha256 REPLACE_WITH_EXTERNAL_64_HEX_SHA256 \
  --hmgapi-sdk-archive /path/to/hmgapi-mod-sdk-1.1.0.zip \
  --hmgapi-author-uuid EXISTING_PUBLIC_AUTHOR_UUID
```

The direct package output can also be assembled with `scripts/package.py`
using the same four values (`--signed-launcher-mod`,
`--signed-launcher-mod-sha256`, `--hmgapi-sdk-archive`, and
`--hmgapi-author-uuid`).

No fixture or synthetic run in the test suite produces a complete proposal.
The structural receipt gate cannot establish that a human's observation is
authentic; reviewers must inspect the evidence source before considering any
publication. The manifest is an inventory proposal, not a release approval.

Only after the protected signing review, independent parked acceptance and
asset review are complete may an authorized maintainer manually assemble the
exact listed bytes and their proposed `SHA256SUMS` into one GitHub prerelease.
The release notes must state the preview status and any open acceptance gate.
This runbook does not execute that publication. In particular, do not present
the current inactive sender stage as an installable/activated sender when the
target-specific service path has not passed acceptance.
