# Native WebRTC receive probe

The host probe negotiates a receive-only H.264 track with the project's Pion
development sender on IPv4 loopback. libdatachannel terminates ICE and
DTLS-SRTP and depacketizes the received media into Annex B. FFmpeg checks the
decoded fixture dimensions and pixels. SDP crosses a process pipe and the
Python harness calls the local development HTTP signaling endpoint.

Use CMake 3.21 or later, Ninja, Go, Python 3, FFmpeg with libx264, and OpenSSL
3.6.5. Run these commands from the repository root.

```sh
git clone --branch v0.24.6 --recurse-submodules \
  https://github.com/paullouisageneau/libdatachannel.git /tmp/comma-libdatachannel
bash android/native-receiver-probe/run-host.sh \
  /tmp/comma-libdatachannel /tmp/comma-native-probe-build /path/to/openssl-3.6.5
```

The harness checks the upstream commit
`6b1e2e620f1e37f0eafeee702eaea0043cb305fd`, the pinned submodule gitlinks,
and the OpenSSL version. libdatachannel is MPL-2.0. Inspect each upstream
dependency's license before distributing an integrated binary.

| Submodule | Commit |
|---|---|
| json | `55f93686c01528224f448c19128836e7df245f72` |
| libjuice | `b89c792e3612faf2f12cf35bcc56857313a06be3` |
| libsrtp | `24b3bf8f19b6f5ab4cd2bcceb4f4064efca86fd5` |
| plog | `94899e0b926ac1b0f4750bfbd495167b4a6ae9ef` |
| usrsctp | `fec583d54493f879d2ae44a743423bf8a04371ab` |

## Android cross-build

Use Linux x86_64 with CMake, Ninja, Make, Perl, Python 3, and the official
NDK r25c package (`ndk;25.2.9519653`). This is the final NDK release family
with Android API 19 support. [NDK r25 changelog](https://github.com/android/ndk/wiki/Changelog-r25)

With the libdatachannel tree from the host build steps, run from the repository
root. The output directory must be new and its parent must exist.

```sh
sdkmanager 'ndk;25.2.9519653'
git clone --depth 1 --branch openssl-3.6.5 https://github.com/openssl/openssl.git /tmp/comma-openssl
bash android/native-receiver-probe/build-android.sh \
  "$ANDROID_HOME/ndk/25.2.9519653" /tmp/comma-libdatachannel /tmp/comma-openssl \
  /tmp/comma-receiver-api19
```

OpenSSL is pinned to commit `c8bd5a57108599ac650bbae77fcabe3109dab2e8`
(Apache-2.0). It is built as PIC static libraries per ABI. The script links
standalone PIE executables with static libc++ and validates their ELF class,
machine, interpreter, Android API note, shared dependencies and imported
symbols against the NDK API 19 library stubs before copying either output.
[OpenSSL 3.6.5 release](https://github.com/openssl/openssl/releases/tag/openssl-3.6.5)

An Android loader and media run is still required after the ELF checks. The
intended Java integration is a
`ViewerSession.Peer` adapter that exchanges complete SDP through
`LanOfferClient`, owns the native peer per attempt, and feeds bounded Annex B
access units to MediaCodec. That adapter, Android decode, and performance
are outside this standalone probe.
