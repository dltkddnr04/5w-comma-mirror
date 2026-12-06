# Product UI smoke on Android 4.4

The smoke APK compiles the maintained product Activity and its actual receiver,
decoder, and connection settings. It uses package
`io.github.dltkddnr04.commamirror.productuismoke` and a disposable v1 signer.
Its instrumentation fills the shipping dialog controls on the main thread.
The API 19 window inspection used to find the dialog is confined to this test.

Use JDK 17, SDK platforms 19 and 35, Build Tools 35.0.0, FFmpeg with libx264, and the audited
`x86` API 19 JNI library from the maintained receiver build. From the repository
root on an SDK host:

```sh
bash android/product-ui-smoke/build-android.sh /path/to/libcomma_receiver.so /tmp/comma-product-ui.apk
python3 android/product-ui-smoke/run-android.py --serial emulator-5554 \
  --sdk "$ANDROID_SDK_ROOT" --apk /tmp/comma-product-ui.apk --legacy-qemu-eth0
python3 android/product-ui-smoke/run-android.py --serial emulator-5554 \
  --sdk "$ANDROID_SDK_ROOT" --apk /tmp/comma-product-ui.apk --legacy-qemu-eth0 \
  --simultaneous-thumbnails
```

Use a disposable, already booted root-ADB API 19 x86 emulator with the reference
QEMU NAT interface for `--legacy-qemu-eth0`. On a guest supporting dummy/veth,
omit that option. The runner reuses the isolated Pion guest and provisions
temporary TLS certificates and credentials through app-private fixture files.
It accepts only the smoke package and removes the installation and guest
fixture files on exit. The default run returns `ANDROID_PRODUCT_UI_PASS`,
`ANDROID_PRODUCT_UI_THREE_FEEDS_PASS`, and `INSTRUMENTATION_CODE: -1`.

The default checks cover first launch, disabled Driver, malformed one-time PIN,
untrusted sender certificate, wrong PIN, authenticated pairing and decoded
pixels, the stale cover, reconnect, and switching UI → Wide → Narrow → UI. The
isolated sender enables media and issues its PIN only through the owner-local
MICI socket; the synthetic PIN stays in the private temporary fixture and is
never printed. Each feed is
an independently generated synthetic H.264 color (UI red, Wide green, Narrow
blue); the fixture publishes both primary and secondary quality profiles for
each feed so thumbnail sessions exercise their actual broker route.

The `webrtc-jni-validation` workflow exposes these modes as an optional manual
`workflow_dispatch` input, `run_api19_product_ui_smoke`. It runs both modes in
one disposable API 19 x86 emulator lifecycle and uses the same-run x86 receiver
library. This job does not gate product-candidate artifacts. It requires the
API 19 x86 system image and an accessible `/dev/kvm`; `emulator -accel-check`
must pass. If the KVM device node is absent, the job fails without trying to
create it. If it exists but the hosted runner lacks access, this disposable
manual job applies GitHub's documented KVM-group setup with group-only mode
`0660`, then runs the emulator under that group. It does not grant world access
or change any user's local machine. If access or `-accel-check` still fails, the
job fails with device details and never counts as a smoke pass. ARMv7 is built
and audited separately; it is not runtime-tested by this x86 smoke.

To run the additional, isolated opt-in simultaneous-thumbnail acceptance on a
disposable API 19 x86 emulator, pass `--simultaneous-thumbnails` to
`run-android.py`. It checks actual pixels on the primary and both secondary
TextureViews, retaining the old primary while a promoted thumbnail returns its
decoder, cancellation, a separate pixel queue after promotion, an unaffected
sibling tile, a per-feed pause and
recovery, the shipping **Single view** and **Try multiview** buttons,
lease release and reinitialization, and Activity background/foreground cleanup. The host only handles
fixed instrumentation signals and HOME/foreground actions. A dedicated
`ANDROID_PRODUCT_UI_SIMULTANEOUS_THREE_SURFACES_PASS` marker plus the standard
instrumentation success code is required. Failure to open three decoders is a
failed test, not evidence that the feature is supported. Neither mode verifies
camera capture, Gen5W decoder capacity, or vehicle performance.
