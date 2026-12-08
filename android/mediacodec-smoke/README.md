# API 19 MediaCodec 기본 동작 검사

JDK 17, Android SDK 플랫폼 35 및 Build Tools 35.0.0을 사용하여 미서명 진단 APK를 빌드합니다. 저장소 루트에서 명시적으로 선택한 API 19 에뮬레이터를 대상으로 실행합니다.

```sh
bash scripts/build_android_mediacodec_smoke.sh /tmp/comma-codec-smoke.apk
bash scripts/run_android_mediacodec_smoke.sh /tmp/comma-codec-smoke.apk emulator-5554
```

실행기는 `dalvikvm`을 통해 진단 진입점을 호출합니다. 에뮬레이터의 API와 QEMU 속성을 검사하고 임시 저장소를 사용하며 `ANDROID_MEDIACODEC_SMOKE_PASS 64x48`을 요구합니다. APK를 설치하거나 릴리스 서명 키를 사용하지 않습니다. 픽스처에는 어두운 절반과 밝은 절반으로 구성된 생성된 Baseline AVC 프레임 하나가 포함됩니다. SPS와 PPS는 코덱별 데이터로 전달합니다. 테스트는 디코딩된 프레임 하나, 64×48의 표시 크기 및 두 영역에 일치하는 휘도 샘플을 요구합니다. API 19의 평면 또는 반평면 YUV 바이트 버퍼 레이아웃을 허용합니다.

FFmpeg와 libx264로 픽스처를 재현할 수 있습니다.

```sh
ffmpeg -v error -f lavfi \
  -i 'color=black:size=64x48:rate=20,drawbox=x=32:y=0:w=32:h=48:color=white:t=fill' \
  -frames:v 1 -c:v libx264 -profile:v baseline -pix_fmt yuv420p \
  -x264-params 'slices=1:keyint=1' -bsf:v filter_units=remove_types=6 -f h264 fixture.h264
```

이 기본 동작 검사는 MediaCodec 바이트 버퍼를 대상으로 합니다. Gen5W 디코더 가속, Surface 렌더링 및 네이티브 WebRTC 통합에는 별도의 검사가 필요합니다.
