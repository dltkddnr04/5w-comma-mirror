# API 19 MediaCodec smoke

Build the unsigned diagnostic APK with JDK 17 and Android SDK platform 35
and Build Tools 35.0.0. From the repository root, run it against an explicitly
selected API 19 emulator.

```sh
bash scripts/build_android_mediacodec_smoke.sh /tmp/comma-codec-smoke.apk
bash scripts/run_android_mediacodec_smoke.sh /tmp/comma-codec-smoke.apk emulator-5554
```

The runner invokes the diagnostic entry point through `dalvikvm`. It checks
the emulator's API and QEMU properties, uses temporary storage, and requires
`ANDROID_MEDIACODEC_SMOKE_PASS 64x48`. This does not install an APK or use
release signing keys. The fixture contains one generated Baseline AVC frame
with dark and bright halves. Its SPS and PPS are passed as codec-specific
data. The test requires one decoded frame, visible dimensions of 64×48, and
luma samples consistent with the two halves. It accepts the API 19 planar or
semi-planar YUV byte-buffer layouts.

The fixture can be reproduced with FFmpeg and libx264.

```sh
ffmpeg -v error -f lavfi \
  -i 'color=black:size=64x48:rate=20,drawbox=x=32:y=0:w=32:h=48:color=white:t=fill' \
  -frames:v 1 -c:v libx264 -profile:v baseline -pix_fmt yuv420p \
  -x264-params 'slices=1:keyint=1' -bsf:v filter_units=remove_types=6 -f h264 fixture.h264
```

The smoke exercises MediaCodec byte buffers. Gen5W decoder acceleration,
Surface rendering, and native WebRTC integration require separate checks.
