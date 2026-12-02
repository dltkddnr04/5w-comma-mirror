# HMG-API launcher tile

This optional HMG-API mod adds a launcher tile for the already installed 5W Comma Mirror viewer. It contains no APK and does not install or replace the app. Install the viewer through its existing package flow first, then install this mod in an independently installed HMG-API 1.1.0 or newer. The mod declares HMG-API's stock `not_while_driving` restriction for the viewer.

The manifest uses `provides.launcher` and the stock driving restriction. Removing the mod removes its tile through HMG-API. The upstream declaration and supported fields were checked against the [reference shortcut](https://github.com/Open-HMG/hmgapi-nemesis-shortcut/blob/cfd1a1e2afbe6357feea69b5da9105dad8859be4/nemesis-shortcut/mod.json) and [HMG-API 1.1.0 mod reference](https://github.com/Open-HMG/HMG-API/blob/03e6f251f9abb61b140ee46b4a29876ebd1de541/docs/mod-reference.md).

## Build and sign

Use the official HMG-API 1.1.0 mod SDK. The release asset is [`hmgapi-mod-sdk-1.1.0.zip`](https://github.com/Open-HMG/HMG-API/releases/download/v1.1.0/hmgapi-mod-sdk-1.1.0.zip), SHA-256 `2e4eba9f370b5536d1e38bdf12cba5436fdb2c784505842e1ccd6660e9d5ef8f`. Verify the SDK archive before extracting it. The checked-in PNGs are the custom day and night launcher artwork; the SVG sources are in `artwork/`.

From the repository root, set `HMGAPI_SDK` to the extracted SDK directory and `HMGAPI_AUTHOR_KEY` to the existing private HMG-API author key file, then run:

```sh
OUT=/private/tmp/comma-mirror-launcher-build \
  "$HMGAPI_SDK/bin/mkmodpkg.sh" launcher/comma-mirror "$HMGAPI_AUTHOR_KEY"
```

The signed package is written to `$OUT/packages/comma-mirror-0.1.0.zip`. Keep the author key outside the repository and package; updates must use the same key. Do not substitute a throwaway key for a distributed build. HMG-API accepts a package signed by an untrusted author with an owner warning; catalogue trust requires its separate maintainer review.

Install the signed ZIP using HMG-API's supported mod installation flow. HMG-API will check the installed app's driving restriction. This source package has not been vehicle-tested.
