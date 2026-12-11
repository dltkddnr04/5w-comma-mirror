# Native receiver integration probe

An isolated JNI receiver owns one receive-only H.264 peer per attempt. Its
native callbacks never call Java. They enqueue at most two complete Annex B
access units for the worker that owns and destroys the peer. Overflow closes
the attempt so a new decode session can start from a fresh random access point.

`DiagnosticPeer` adapts this worker to `ViewerSession.Peer` in the product
viewer. It sends SDP over `LanOfferClient` with enrolled TLS trust, accepts
only the enrolled private IPv4 sender's UDP host candidates, and offers UI,
wide, or narrow. Wide/Narrow primary offers use Constrained Baseline Level
3.2 only when API 19's `MediaCodecList` reports a matching decoder; the
attempt pins that decoder name to the Surface and uses the matching H.264 SDP
payload (103 for Level 3.2; 102 for Level 3.1). Otherwise the offer stays at
Level 3.1, and the Surface parser rejects a 3.2 SPS (including 1344×760)
before creating a decoder. Other feeds/profiles keep Level 3.1. The host
harness decodes synthetic fixture media; neither API reporting nor host
decoding proves Gen5W playback or performance.

## Host media check

Use the pinned checkout and OpenSSL from the [standalone probe](../native-receiver-probe/README.md).
Set `JAVA_HOME` to the full JDK home containing `include/jni.h` and the platform
JNI headers. Run from the repository root.

```sh
bash android/native-receiver/run-host.sh /tmp/comma-libdatachannel \
  /tmp/comma-jni-build /path/to/openssl-3.6.5
```

The smoke reuses the loopback Pion fixture. It checks JNI close and stale
handle rejection before negotiating media. Passing requires
`ViewerSessionTest: PASS` and `NATIVE_RECEIVER_PROBE_PASS 64x48`.

## Android JNI build and loader check

Use official NDK r25c, platform 35, Build Tools 35.0.0, JDK, and the pinned
OpenSSL 3.6.5 static PIC archives built for the selected ABI and API 19.
Prepare the x86 archives on Linux x86_64 with the following commands.
For ARMv7, use `android-arm` and a separate build directory and prefix.

```sh
git clone --depth 1 --branch openssl-3.6.5 https://github.com/openssl/openssl.git /tmp/comma-openssl
test "$(git -C /tmp/comma-openssl rev-parse HEAD)" = c8bd5a57108599ac650bbae77fcabe3109dab2e8
mkdir /tmp/openssl-build-x86
(
  cd /tmp/openssl-build-x86
  export ANDROID_NDK_ROOT="$ANDROID_HOME/ndk/25.2.9519653"
  export PATH="$ANDROID_NDK_ROOT/toolchains/llvm/prebuilt/linux-x86_64/bin:$PATH"
  perl /tmp/comma-openssl/Configure android-x86 -D__ANDROID_API__=19 -fPIC \
    no-shared no-module no-tests no-apps no-asm no-zstd no-zlib \
    --prefix=/tmp/openssl-api19-x86 --libdir=lib
  make -j4 build_libs
  make install_dev
)
```

```sh
bash android/native-receiver/build-android.sh /tmp/comma-libdatachannel \
  "$ANDROID_HOME/ndk/25.2.9519653" x86 /tmp/openssl-api19-x86 /tmp/comma-jni-x86
bash android/native-receiver/run-android-probe.sh /tmp/comma-jni-x86 emulator-5554
```

The same build command accepts `armeabi-v7a` and the corresponding OpenSSL
prefix. The APK has a distinct diagnostic identity. The emulator command
loads the JNI library through Dalvik and checks H.264 receive-only SDP and
handle disposal. It requires `ANDROID_JNI_RECEIVER_PROBE_PASS`.

The host media test covers JNI transport and actual fixture pixels. The
Android loader check covers JNI compatibility and offer generation. An
official API 19 compile/runtime check and Gen5W Level 3.2 decode/display and
performance remain separate acceptance checks.
