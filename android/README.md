# Android WebRTC 뷰어

제품 뷰어는 네이티브 H.264 수신기와 Android `MediaCodec` Surface를 통해 인증된 HTTPS/WebRTC 영상을 수신합니다. 기존 패키지 ID `io.github.dltkddnr04.commamirror`와 런처 액티비티 `com.nemesis.viewer.MainActivity`를 유지하며 `android/webrtc-product/`에서 빌드합니다. 기존 JPEG/HTTP 폴링 앱 및 Gradle 모듈은 제거했으며 평문 통신 또는 JPEG 대체 경로는 없습니다.

유지보수 중인 소스 및 API 19 컴파일 경로는 [WebRTC 수신기 가이드](../docs/android-webrtc.md)에 설명되어 있습니다. 배포 빌드는 [APK 서명](../docs/signing.md)에 설명된 보호된 서명 워크플로와 기존 인증서를 사용해야 합니다. 미서명 후보는 업데이트 패키지가 아니며 서명된 앱 위에 설치해서는 안 됩니다.

API 19 에뮬레이터 결과는 합성 테스트 픽스처만 대상으로 합니다. Gen5W ABI, 하드웨어 디코딩, 실제 송신기 신뢰 등록, 차량 디스플레이 레이아웃, 런처 동작, 업데이트 호환성 및 순정 화면 우선순위는 정차 상태 실기기 인수 항목으로 남아 있습니다.
