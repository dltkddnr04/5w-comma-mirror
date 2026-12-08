# Android WebRTC 수신기

제품 앱은 `android/webrtc-product/`에서 빌드하며 패키지 ID `io.github.dltkddnr04.commamirror`와 런처 액티비티 `com.nemesis.viewer.MainActivity`를 유지합니다. 네이티브 수신 전용 H.264 피어는 JNI를 통해 libdatachannel v0.24.6, OpenSSL 3.6.5 및 저장소의 NDK 크로스 빌드 스크립트를 사용합니다. H.264 액세스 유닛은 Android MediaCodec 기반 Surface 렌더러에 전달됩니다. 탐색은 비공개 네트워크의 힌트로만 사용합니다. 로컬 `viewer-enrollment.json` 가져오기는 비공개 주소와 공개 인증서만 제공합니다. 검증된 HTTPS를 통한 명시적인 8자리 MICI PIN 교환으로 기기별 자격 증명을 등록합니다. Android는 Android Keystore의 RSA 키로 해당 자격 증명을 보호합니다. 앱은 UI, 광각 및 협각 피드를 지원하며 운전자 피드는 사용할 수 없습니다.

기존 JPEG/HTTP 앱, 폴링 구현, Gradle 모듈, 빌드 스크립트 및 CI 워크플로는 제거되었습니다. JPEG 대체 경로는 없습니다. 합성 진단 및 픽스처 대상은 제품 앱과 분리되어 있습니다.

## 재현 가능한 후보 빌드

유지보수 중인 JNI 검증 워크플로는 Android NDK r25c, libdatachannel v0.24.6, OpenSSL 3.6.5, API 19 및 제품 APK 도구 체인을 고정합니다. ARMv7 및 x86 ELF/API 속성을 검증하고 미서명 WebRTC 제품 후보를 빌드하며 API 19 소스·픽스처 검사를 수행합니다. 성공한 정확한 커밋과 ABI의 산출물만 사용하세요. 후보는 미서명 상태이므로 서명된 제품 위에 설치해서는 안 됩니다.

로컬에서 APK를 빌드하려면 워크플로에서 일치하는 검증된 ABI 라이브러리와 감사 매니페스트를 확보하고 Android 플랫폼 35 및 Build Tools 35.0.0을 사용합니다.

```sh
bash scripts/build_webrtc_product_candidate.sh \
  armeabi-v7a /path/to/libcomma_receiver.so /path/to/android-elf.json \
  0.2.0-preview.2 7 /tmp/CommaMirrorWebRtc-unsigned.apk
```

스크립트는 JNI 감사 해시, 앱 식별자, 런처 액티비티, API 수준, 권한 및 DEX 내용을 검증합니다. 서명하거나 설치하지는 않습니다. 배포는 보호된 워크플로와 기존에 고정된 APK 인증서를 사용합니다. [서명](signing.md)을 참고하세요.

## 검증 근거 및 한계

합성 API 19 x86 에뮬레이터 테스트는 인증된 TLS 오퍼 시그널링, 잘못된 자격 증명 및 신뢰 거부, 실제 디코딩된 H.264 Surface 픽셀, 오래된 화면 비우기, 재연결, 공개 피드 3개의 색상 라우팅 및 명시적으로 활성화하는 3개 Surface 레이아웃을 검사했습니다. 이는 에뮬레이터·픽스처 결과이지 Gen5W 실기기 결과가 아닙니다.

대상 기기에서 아직 필요한 검증: 실제 ABI 확인, MediaCodec 하드웨어 선택 및 성능, 차량 앱 콘텐츠 영역 내 렌더링, NEMESIS 설치·업데이트·제거, HMG-API 타일 지속성, 실제 송신기 인증서 등록, 비공개 AP 연결성, 순정 경고·후방 카메라 우선순위 및 롤백. API 19 x86 게스트 결과로 대상 기기의 동작을 추정하지 않습니다.
