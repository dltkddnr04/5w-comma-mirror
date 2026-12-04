# Android release signing

Distribution APKs use the project's RSA-3072 key. Local release builds and trusted GitHub Actions builds use the same key and check the APK's signer against the committed public certificate fingerprint. The APK must support Signature Scheme v1 for Android API 19.

## Certificate

The SHA-256 fingerprint is `e432234fbeec48a539c39bc7071c7d077f0e897e73e4bfa0b324dd0a03b5302e`. The build reads it from [android/release-cert-sha256.txt](../android/release-cert-sha256.txt).

## Local release builds

Use JDK 17 and the Android SDK with platform 35 and Build Tools 35.0.0. Keep `secrets/comma-mirror-release.jks` and the credentials file `secrets/signing.env` under the ignored `secrets/` directory. The directory should have mode `0700` and both files mode `0600`.

The credentials file exports `ANDROID_SIGNING_STORE_PASSWORD`, `ANDROID_SIGNING_KEY_ALIAS` and `ANDROID_SIGNING_KEY_PASSWORD`. Load it in a subshell so the values remain scoped to that build. Set `ANDROID_SIGNING_KEYSTORE` only to use an alternate path to the same key.

```bash
(
    . ./secrets/signing.env
    bash scripts/build_preview_apk.sh
    python3 scripts/package.py android/app/build/sdk-preview/CommaMirror.apk
)
```

The build fails if credentials or the keystore are missing, the signer differs from the pinned certificate, or v1 verification fails. The Gradle debug build is for local development.

## GitHub Actions

Use repository Actions Secrets named `ANDROID_SIGNING_KEYSTORE_BASE64`, `ANDROID_SIGNING_STORE_PASSWORD`, `ANDROID_SIGNING_KEY_ALIAS` and `ANDROID_SIGNING_KEY_PASSWORD`. Base64-encode the keystore file and provide it on standard input to `gh secret set`. Provide the remaining values on standard input as well. Keep shell tracing disabled when handling these values. Base64 is an encoding and the encoded key needs the same protection as the original file.

Trusted builds restore the keystore into the runner's temporary directory for the signing step and remove it on exit. Pull requests and ordinary WebRTC candidate pushes run checks without the project key.

### Protected WebRTC parked-test signing

The [manual workflow](../.github/workflows/webrtc-signed-candidate.yml) reuses the
four existing repository Actions Secrets above. No new copy of the keystore is
needed if the current key matches the committed certificate fingerprint.

1. In **Settings → Environments**, create `android-release`, configure
   **Required reviewers**, restrict deployment branches to `main`, and turn
   off administrator bypass. If there is a separate authorized reviewer,
   enable **Prevent self-review**.
2. In **Settings → Secrets and variables → Actions → Variables**, set the
   repository variable `ANDROID_RELEASE_APPROVAL_ENABLED` to `true` after
   configuring the protection. With the variable unset or the reviewer rule
   missing, the workflow stops before the signing job is eligible.
3. Select **Protected WebRTC parked-test signing → Run workflow → main**.
   Enter the ID of a completed successful **Maintained WebRTC JNI validation**
   **push** run for that exact `main` commit and select the verified device
   ABI. The protected job waits for the environment's required approval.
   If `main` advances, obtain a successful validation run for the new commit
   rather than using a previous run.

The workflow binds the exact unsigned artifact to the repository, run,
commit, ABI and GitHub archive digest, then checks its package manifests before
the signing-only step sees the secrets. The keystore and signing diagnostics
remain temporary; step output does not print them. The existing signer checks
the pinned certificate and APK v1 compatibility before packaging the same
signed APK into Manager/USB archives. Output is a short-lived Actions artifact
for a parked trial, **not a GitHub release or evidence of physical acceptance**.
The workflow neither publishes nor installs anything.

## Key generation, backup and recovery

Initial provisioning was performed once with JDK `keytool -genkeypair`, a JKS keystore, `-keyalg RSA -keysize 3072 -sigalg SHA256withRSA -validity 10950`, and separate randomly generated store and key passwords. The provisioning command supplied passwords through `-storepass:env` and `-keypass:env`. It exported the public certificate with `keytool -exportcert` and calculated the SHA-256 fingerprint of the DER bytes.

Store an encrypted backup of the JKS in restricted team storage and keep the alias and both passwords in an approved password manager. Verify recovery by restoring the backups to a private location, loading the recovered credentials, and comparing the public certificate with the committed fingerprint:

```bash
(
    set -o pipefail
    . ./secrets/signing.env
    keytool -exportcert -storetype JKS \
        -keystore secrets/comma-mirror-release.jks \
        -storepass:env ANDROID_SIGNING_STORE_PASSWORD \
        -alias "$ANDROID_SIGNING_KEY_ALIAS" | shasum -a 256
)
```

After recovery, re-register the same four repository secrets if needed and build a signed APK to verify access to the private key. Use this key for subsequent releases. A replacement key changes the APK signing identity and can require a new install. Stop release work and recover the original backup if the key is unavailable.

## Migration from v0.1.0-preview.1

The published `v0.1.0-preview.1` used a build-generated preview key. Moving to the persistent project certificate may require removing the old app through NEMESIS Manager and reinstalling the new package. Record any connection settings you need before removal.

## WebRTC install/update preparation

The intentionally unsigned loopback Actions candidate uses a separate app ID.
It is not a product update and must not be converted into one by signing it.
After building and separately accepting the production WebRTC APK, use the
trusted signing job to invoke:

```sh
# Example version only; use the actual approved release version and Gen5W ABI.
bash scripts/sign_webrtc_release.sh /path/to/product-unsigned.apk /path/to/new-output \
  0.2.0-preview.1 6 armeabi-v7a
```

This checks the installed application ID and launcher activity, a version
code above the prior development build, API 19, and the selected native
library's ELF ABI and minimum Android API before touching signing inputs.
It then verifies the existing pinned signer and v1 signature before
creating Manager and USB archives with the same signed bytes. The wrapper
does not publish a release, install anything, or use secrets outside its
configured build step. Receipt of a signed APK is not hardware acceptance.
The previous APK-only packaging command remains available for legacy use.
