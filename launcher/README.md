# Gen5W Hyundai All Apps launcher tile

The NEMESIS Viewer Manager and USB archives install **only** the APK. The
stock Hyundai All Apps list is not populated by the Android
`MAIN/LAUNCHER` intent filter alone; HMG-API injects an installed Android
component from an enabled launcher mod. This separate tile-only mod does not
install, update or uninstall the viewer, patch stock apps, or change OEM
driving restrictions. To get the tile, install the viewer first, then this
mod, and apply the HMG-API changes.

## Compatibility and a missing tile

The checked Android component remains
`io.github.dltkddnr04.commamirror/com.nemesis.viewer.MainActivity`.

- The [HMG-API 1.0.2 loader](https://github.com/Open-HMG/HMG-API/blob/180185de2c57afb2cca4858d0be7828e8f1051d6/core/runtime/java/hmgapi/hook/Mods.java#L306-L326)
  understands `provides.launcher`, but that revision has no Korean Ioniq 5
  firmware map. Its package engine also rejects this mod's declared HMG-API
  `>=1.1.0` floor. Lowering that floor would not add the missing map.
- The [HMG-API 1.1.0 Korean Ioniq 5 map](https://github.com/Open-HMG/HMG-API/blob/03e6f251f9abb61b140ee46b4a29876ebd1de541/maps/hyundai/neev/kor/260902/car.json)
  explicitly maps `NEEV.KOR.` firmware `260902` and the launcher, but says
  `mapped`, not vehicle-verified. Other firmware is not implied supported.
  The mod's `system` filter uses the pinned [HMG-API product-prefix and
  firmware matching rules](https://github.com/Open-HMG/HMG-API/blob/03e6f251f9abb61b140ee46b4a29876ebd1de541/core/runtime/java/hmgapi/engine/SystemCheck.java)
  and is limited to that exact product prefix and firmware, so HMG-API does not
  offer this tile on other systems. The map entry does not prove that this
  exact module has been applied on a head unit.
  These findings explain why APK-only installation cannot add the tile, and
  why the 1.0.2 baseline is insufficient; they do not prove what is installed on
  a particular vehicle. Do not bypass car checks or recommend an HMG-API or
  NEMESIS upgrade just to make an unsupported hook run.
- On a parked unit, record only the head unit software version, HMG-API and
  NEMESIS versions, the HMG-API hook status and this mod's enabled/applied
  status. Check whether the component above is installed and whether HMG-API
  reports its launcher hook as available. This distinguishes missing package,
  rejected mod, missing stock map and disabled hook. Apply changes and restart
  the head unit only if the supported installer requests it. A working tile
  needs direct confirmation in the stock All Apps screen.
- Use only one installation route for this tile. Update the viewer over the
  same Android package; the separate tile points to the same component,
  without owning the APK. Update the tile using its same author key and ID.
  For removal, use HMG-API **Remove → Apply changes**, or uninstall just
  `hmgapi.comma-mirror` in NEMESIS Manager if installed through that route.
  Leave the viewer package installed. Confirm on the parked unit that a
  repeated update preserves one tile and a removal cleans up that tile.
  See [HMG-API's mod lifecycle](https://github.com/Open-HMG/HMG-API/blob/03e6f251f9abb61b140ee46b4a29876ebd1de541/wiki/Installing-and-removing-mods.md).

## Build the three launcher attachments

Use the official [HMG-API 1.1.0 mod SDK](https://github.com/Open-HMG/HMG-API/releases/download/v1.1.0/hmgapi-mod-sdk-1.1.0.zip)
with SHA-256 `2e4eba9f370b5536d1e38bdf12cba5436fdb2c784505842e1ccd6660e9d5ef8f`.
The [official release asset metadata](https://api.github.com/repos/Open-HMG/HMG-API/releases/tags/v1.1.0)
provides this digest. Verify the archive before extracting it separately for
signing, and build on Linux with Java, Python 3,
`zip` and `unzip`.

The package verifier pins the existing public HMG-API author UUID to
`7b506c02-cb02-89e3-888a-8ad8be151885`. This is public identity metadata, not
the Android APK certificate or a signing secret. The pinned official SDK verified this UUID on the previously published
[v0.1.0-preview.4 HMG module](https://github.com/dltkddnr04/5w-comma-mirror/releases/tag/v0.1.0-preview.4),
which contains `comma-mirror-0.1.1.zip` (published asset SHA-256
`fb6b08e1b8217fcda0b8dd31f76cfd3c0f58061b3329d47e4f215db302b87742`). That
0.1.1 digest is historical provenance only. It is not an approved digest for
the current 0.1.2 module and must never be reused as its attachment digest;
0.1.2 packaging requires the external SHA-256 of the exact current signed
module bytes.

From the repository root:

```sh
# Only the release operator with the established HMG-API author key signs.
# The Android APK keystore is unrelated.
OUT="$PWD/out/hmgapi-launcher-work" \
  "$HMGAPI_SDK/bin/mkmodpkg.sh" launcher/comma-mirror "$HMGAPI_AUTHOR_KEY"

# Use the UUID from the established author identity (not a new key).
python3 launcher/package.py \
  --sdk-archive "$HMGAPI_SDK_ZIP" \
  --signed-mod out/hmgapi-launcher-work/packages/comma-mirror-0.1.2.zip \
  --signed-mod-sha256 "$HMGAPI_SIGNED_MOD_SHA256" \
  --author-uuid "$HMGAPI_AUTHOR_UUID" \
  --out out/hmgapi-launcher-release
```

The output has the signed mod, the separate NEMESIS package, a separate
NEMESIS USB archive, and SHA-256 checksums. The wrapper verifies the official
SDK ZIP digest and extracts only the dependencies it needs before running any
SDK commands. It then checks the signature
and expected public author UUID via the official SDK and ensures both
NEMESIS archives embed the same checked tile bits, leaving the Viewer Manager
and USB ZIP formats intact. Do not sign an update with a throwaway key.
A separate signed launcher artifact has not yet been produced or tested on a
head unit by this change.

The APK release packager can include these three verified HMG-API ZIPs in the
same output directory when given the already signed mod, its externally
approved SHA-256, the pinned SDK ZIP, and the existing author's public UUID.
This never signs the mod. The same
options can be passed to `scripts/sign_webrtc_release.sh` through its child
packager using `COMMA_MIRROR_SIGNED_HMGAPI_MOD`,
`COMMA_MIRROR_HMGAPI_SDK_ARCHIVE`, `COMMA_MIRROR_HMGAPI_AUTHOR_UUID`, and
`COMMA_MIRROR_SIGNED_HMGAPI_MOD_SHA256`. The source module digest is external
to the module and is required whenever the module path is supplied.
The protected GitHub parked-test workflow now has a separate, default-off
`include_hmgapi_launcher` dispatch option. It accepts no module ID, digest or
URL from dispatch. When explicitly enabled for ARMv7, the optional job reads
the nonsecret repository variables `HMGAPI_SIGNED_MOD_ARTIFACT_ID` and
`HMGAPI_SIGNED_MOD_SHA256`, checks the GitHub artifact/run metadata and outer
archive digest, and accepts exactly one `comma-mirror-0.1.2.zip` member whose
bytes match the independently pinned module digest. The existing package
wrapper then validates the current checked-in module inventory and signature
against the pinned author UUID and official SDK. After the existing protected
APK signing job succeeds, a separate packaging job with no Android signing
secrets performs these checks and uploads the three HMG/NEMESIS ZIPs and their
checksum as a short-lived Actions artifact; it does not publish a GitHub
Release. With the option off, the existing APK/Manager/USB signing path and
artifact remain unchanged. The offline prerelease proposal records
`hmgapi_launcher.status=not-included` unless all launcher checks are supplied
locally; it never interprets the APK-only artifact as adding a tile.

No current repository workflow produces the required HMG 0.1.2 source
artifact, and no approved 0.1.2 module/digest is available yet. Keep both
variables unset until a maintainer-controlled successful same-repository main
run uploads an artifact named `hmgapi-signed-mod-0.1.2` with exactly that one
module ZIP, and its independent byte digest is reviewed. The workflow checks
the run is successful, from this repository's `main`, and not from a fork. The
published 0.1.1 digest above is historical provenance only; never configure it
for 0.1.2. A missing or partial configuration fails closed only when the
option is explicitly enabled. All four local packager inputs remain required
when using the local packager; with all omitted, output remains the viewer
APK/Manager/USB set without HMG attachments. A tile still requires a
head unit with the supported HMG-API hook/map, and the `NEEV.KOR.260902` map
has not been vehicle-verified by this project.

The protected workflow-dispatch provides the explicit opt-in, source run ID
and ABI; it does not provide signer credentials, artifact ID/digest or module
bytes, and it cannot accept a module file as an input. The artifact ID and
independently reviewed digest come only from repository variables. The
available 0.1.1 published asset is not a valid source for this module. Until
a protected main-run producer emits the exact 0.1.2 module as the bounded
named artifact above, the workflow remains APK-only and must not claim the
launcher tile was packaged.
