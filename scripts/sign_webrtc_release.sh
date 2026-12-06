#!/usr/bin/env bash
# Sign a separately built production WebRTC APK with the existing key,
# then package the verified APK and any explicitly supplied signed HMG-API tile.
# No install, push, tag or release.
set -euo pipefail
[[ $# == 5 ]] || { echo "usage: $0 PRODUCT_UNSIGNED.apk OUTDIR VERSION VERSION_CODE ABI" >&2; exit 2; }
input=$1
out=$2
version=$3
code=$4
abi=$5
[[ -f "$input" && ! -e "$out" && ! -L "$out" ]] || {
  echo 'An existing product APK and a new output directory are required' >&2; exit 2;
}
case "$input" in /*) ;; *) input="$PWD/$input";; esac
case "$out" in /*) ;; *) out="$PWD/$out";; esac
cd "$(dirname "$0")/.."
sdk="${ANDROID_SDK_ROOT:-${ANDROID_HOME:-}}"
tools="$sdk/build-tools/35.0.0"
[[ -n "$sdk" && -x "$tools/aapt2" && -x "$tools/apksigner" && -x "$tools/zipalign" ]] || {
  echo 'Android Build Tools 35.0.0 are required' >&2; exit 2;
}
args=(--tools "$tools" --version "$version" --version-code "$code" --abi "$abi")
# Reject the loopback candidate or legacy JPEG APK before consulting a key.
python3 -m scripts.verify_webrtc_release_apk "$input" "${args[@]}"
[[ -f "${ANDROID_SIGNING_KEYSTORE:-}" ]] || { echo 'Existing release keystore not configured' >&2; exit 2; }
for key in ANDROID_SIGNING_STORE_PASSWORD ANDROID_SIGNING_KEY_ALIAS ANDROID_SIGNING_KEY_PASSWORD; do
  [[ -n "${!key:-}" ]] || { echo "Missing release signing value: $key" >&2; exit 2; }
done
umask 077
parent="$(dirname "$out")"
[[ -d "$parent" ]] || { echo 'Output parent directory must already exist' >&2; exit 2; }
stage="$(mktemp -d "$parent/.commamirror-webrtc-sign.XXXXXX")"
trap 'rm -rf "$stage"' EXIT
"$tools/zipalign" -f 4 "$input" "$stage/aligned.apk"
"$tools/apksigner" sign --ks "$ANDROID_SIGNING_KEYSTORE" \
  --ks-pass env:ANDROID_SIGNING_STORE_PASSWORD --ks-key-alias "$ANDROID_SIGNING_KEY_ALIAS" \
  --key-pass env:ANDROID_SIGNING_KEY_PASSWORD --v1-signing-enabled true --min-sdk-version 19 \
  --out "$stage/signed.apk" "$stage/aligned.apk"
python3 -m scripts.verify_webrtc_release_apk "$stage/signed.apk" "${args[@]}" \
  --certificate android/release-cert-sha256.txt
bundle_version="$(python3 -c 'import sys; from scripts.verify_webrtc_release_apk import release_version; print(release_version(sys.argv[1]))' "$version")"
python3 scripts/package.py "$stage/signed.apk" --out "$stage/verified" --package-version "$bundle_version"
(cd "$stage/verified"; if command -v sha256sum >/dev/null; then sha256sum -c SHA256SUMS; else shasum -a 256 -c SHA256SUMS; fi)
[[ ! -e "$out" && ! -L "$out" ]] || { echo 'Output appeared during build; refusing to overwrite' >&2; exit 2; }
mv "$stage/verified" "$out"
printf 'Verified signed APK, Manager/USB archives, and any supplied HMG-API tile archives: %s\n' "$out"
