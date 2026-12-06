# Maintained WebRTC JNI validation

The [validation workflow](../.github/workflows/webrtc-jni-validation.yml) builds
unsigned diagnostic APKs for x86 and ARMv7 at API 19. It uses NDK
`25.2.9519653`, Android platform 35, Build Tools `35.0.0`, libdatachannel
`6b1e2e620f1e37f0eafeee702eaea0043cb305fd` and its pinned gitlinks, and OpenSSL
`c8bd5a57108599ac650bbae77fcabe3109dab2e8`. The output package ID is
`io.github.dltkddnr04.commamirror.receiversurfacesmoke`.

The x86 job also runs the host Java/JNI → Pion → FFmpeg synthetic media
check. Each ABI job checks the JNI imports against the NDK API 19 stubs,
verifies that the APK payload matches the audited library, and records the
APK metadata, SHA-256 checksums, an SPDX inventory and copies of upstream
license notices. The inventory describes linked dependencies based on the
build recipe. It is not a vulnerability scan or redistribution approval.

With pinned SDK packages installed on Linux x86_64, build either ABI from
the repository root. Both work and output paths should be fresh.

```sh
bash scripts/ci_build_webrtc_jni_validation.sh x86 /tmp/comma-jni-work /tmp/comma-jni-artifact
```

Every diagnostic artifact carries `release-status.json` with
`release_eligible: false`. The validation workflow has read-only repository
permissions and uploads only a CI artifact.

## Unsigned product build candidate

After both diagnostic ABI jobs pass, the separate `product-candidate` job
downloads the matching same-run audited native artifact, verifies its
checksums and API/ABI report, and builds the maintained product manifest and
Java receiver at package `io.github.dltkddnr04.commamirror`, version
`0.2.0-preview.2` / code `7`. It stages an **unsigned** APK beside the native
audit, SPDX inventory, license notices and a checksum list as
`webrtc-product-unsigned-api19-{x86,armeabi-v7a}`. This is a CI candidate
artifact, not an installable update or release. Its status explicitly blocks
production preflight because it has no release signer, and it contains no
hardware acceptance receipts.

The workflow has only `contents: read`; it does not use signing secrets or
publish artifacts as a GitHub Release. For a future release, a separately
protected signing job must accept only a reviewed source revision, rebuild
from that revision, use the existing pinned release key through protected
Actions secrets, then run the signed-APK and NEMESIS package preflights plus
the bound software evidence verifier. A human must still complete the parked
Gen5W/comma acceptance checklist and review its evidence before any authorized
release. This candidate workflow does none of those signing, hardware or
publication steps.

### Read-only unsigned candidate intake

The product-candidate job now runs
`scripts.intake_webrtc_product_candidate` against the staged directory before
uploading it. It receives `$GITHUB_SHA`, product version, version code and ABI
as separate workflow inputs, then checks those values against the bundle's
status/SPDX metadata, exact file inventory, checksums, API 19 ELF report, APK
contents and SDK-inspected manifest. This does not modify files, sign an APK,
create a release receipt, or make an artifact release-eligible.

For a downloaded candidate, supply the 40-character commit SHA shown by the
trusted GitHub Actions run that produced the artifact. Do not copy it from
`release-status.json`, `sbom.spdx.json` or `SHA256SUMS`; those are inside the
untrusted bundle. The version and version code must come from the reviewed
candidate build request, and the ABI must be selected from the artifact name
and independently collected Gen5W static evidence.

```sh
# Replace this with the full SHA shown by the trusted Actions run.
SOURCE_SHA='0123456789abcdef0123456789abcdef01234567'
python3 -m scripts.intake_webrtc_product_candidate \
  --bundle /path/to/extracted/webrtc-product-unsigned-api19-armeabi-v7a \
  --source-sha "$SOURCE_SHA" \
  --version 0.2.0-preview.2 --version-code 7 --abi armeabi-v7a \
  --aapt2 "$ANDROID_SDK_ROOT/build-tools/35.0.0/aapt2" \
  --apkanalyzer "$ANDROID_SDK_ROOT/cmdline-tools/latest/bin/apkanalyzer"
```

The local intake checks structural consistency, not authenticity: the checksum
list and metadata are part of the candidate bundle and can be rewritten
together. Verify that the artifact came from the trusted workflow run with the
externally supplied SHA. A future protected signer must rebuild or otherwise
independently bind the signed candidate to the reviewed source; this intake is
not a signing authorization.

## Product release evidence

Use a separate directory for reviewed receipts for the **actual product APK**
and matching HMG-API launcher metadata. Each required JSON file has schema
version `1`, a named `reviewer`, `binding` and `results` objects. Each result
has `outcome: "pass"`, a path under `receipts/` and the receipt's lowercase
SHA-256. Store sanitized command results or parked observations in the
referenced `.txt` or `.json` files. Evidence should include the tested device
or environment, the test performed and the observed outcome. Keep credentials
and actual footage out of receipts.

For exactly version `0.2.0-preview.2` / code `7`, the verifier uses the
clean-install preview matrix below. This is selected from the version and code
bound to the APK and receipts; there is no command-line switch to choose a
weaker matrix. The preview requires a clean NEMESIS install and an explicit
rejection of an unapproved install over an existing copy. The rejected attempt
must leave existing app bytes and settings unchanged; that is not an update or
migration pass. Sender private state must survive the approved reboot/recovery
check. All parked video, performance, OEM-priority, rollback, removal and
launcher-cleanup evidence remains required.

Every other version, including later previews unless separately reviewed,
uses the formal update matrix and still requires a successful in-place update
and connection-settings preservation.

| Required file | Exact result IDs |
|---|---|
| `product-identity.json` (exact `0.2.0-preview.2` / code `7`) | `run_product_web_rtc`, `launch_from_hmg_api`, `clean_install_gen5w_from_nemesis`, `clean_install_sender_on_comma_four` |
| `software-acceptance.json` | `api19_native_load`, `authenticated_video_on_surface`, `invalid_bearer_denied`, `untrusted_certificate_denied`, `stale_hidden_and_reconnect`, `driver_denied` |
| `hardware-acceptance.json` | `parked_gen5w_video`, `parked_comma_four_capture`, `oem_rear_camera_priority`, `oem_warning_priority`, `performance_measurement` |
| `hardware-acceptance.json` additional cases for exact `0.2.0-preview.2` / code `7` | `parked_four_feed_playback`, `fps_and_end_to_end_latency`, `recording_and_inference_coexistence`, `resource_usage_measurement`, `parked_remote_input_safety` |
| `update-and-rollback.json` (exact `0.2.0-preview.2` / code `7`) | `unapproved_upgrade_rejected`, `original_settings_preserved_on_reject`, `sender_reboot_recovery`, `sender_reboot_auto_start`, `sender_service_failure_recovery`, `dhcp_wifi_recovery`, `fresh_install_failure_rollback`, `fresh_install_removal`, `viewer_recovery`, `launcher_cleanup` |
| Already published `0.2.0-preview.1` / code `6` and formal update versions | `update_without_uninstall`, `connection_settings_preserved`, `sender_rollback`, `viewer_recovery`, `launcher_cleanup` |

Hardware evidence also declares `environment: "parked-gen5w-and-comma-four"`.
Record actual FPS, frame intervals, throughput and the latency measurement
method in the performance receipt. Mark unmeasurable metrics explicitly.
The shared `binding` has exactly these fields: `source_commit`,
`apk_sha256`, `previous_apk_sha256`, `launcher_sha256`, `certificate_sha256`,
`abi`, `version`, and integer `version_code`. For this candidate, the previous
reference must be the already published `0.2.0-preview.1` / code `6` APK under
the same pinned signer and published asset digest. Bind its hash, the current APK and `mod.json` from the
launcher module under test. This reference does not imply that the preview
supports updating that installation.

```sh
python3 -m scripts.check_webrtc_release_evidence \
  --evidence /path/to/reviewed-evidence --apk /path/to/signed-product.apk \
  --previous-apk /path/to/installed-preview.apk --launcher /path/to/launcher/mod.json \
  --tools "$ANDROID_HOME/build-tools/35.0.0" --commit "$candidate_commit" \
  --version 0.2.0-preview.2 --version-code 7 --abi armeabi-v7a
```

Pass the APK's actual version name and code.
The verifier checks the maintained native payload, API, production app and
launcher identity, version order, v1 signatures, pinned certificate and
receipt digests. A human reviewer must independently establish that receipts
are authentic and sufficient. `WEBRTC_PRODUCT_EVIDENCE_PASS` means the
version-appropriate evidence is structurally complete and bound to the
artifacts; it does not mean the product was installed or that an update path
was tested when the clean-install preview matrix applies.
Publication remains a separate authorized action.

## Local signed package preflight

`scripts/preflight_webrtc_manager_package.py` checks an actual signed candidate,
the currently installed APK, the generated NEMESIS Manager and USB archives,
and the HMG-API module metadata before a future update is considered. It checks
the pinned project signer and v1 signature on both APKs, increasing app and
NEMESIS versions, exact archive contents, app/launcher identity, API 19/target
28, minimal permissions, no cleartext/debug/backup, product DEX and the API 19
native library. It performs no installation and does not create acceptance
receipts.

```sh
python3 scripts/preflight_webrtc_manager_package.py \
  --apk /path/to/signed-candidate/CommaMirror.apk \
  --previous-apk /path/to/currently-installed/CommaMirror.apk \
  --manager /path/to/signed-candidate/comma.mirror.zip \
  --usb /path/to/signed-candidate/comma.mirror-usb.zip \
  --previous-manager-version 0.2.0.0 \
  --launcher launcher/comma-mirror \
  --tools "$ANDROID_SDK_ROOT/build-tools/35.0.0" \
  --apkanalyzer "$ANDROID_SDK_ROOT/cmdline-tools/latest/bin/apkanalyzer" \
  --abi armeabi-v7a
```

The signer pin comes from `android/release-cert-sha256.txt`. Run the parked manual checks
in [the product acceptance checklist](webrtc-product-parked-acceptance.md)
only after preflight; package preflight is not product or hardware acceptance.

The current `scripts/stage_webrtc_sender.py` creates and removes only a staged
tree. Its unit has no `[Install]` section and requires explicit private
`approved` and `lan.json` files before systemd can start it. It does not place,
enable, or start a system service. Do not treat that staged tree as an
installable sender package; sender installation, readiness and rollback remain
an acceptance blocker.
