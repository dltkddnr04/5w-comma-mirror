# naru mirror

현대차 Gen5W 인포테인먼트와 comma four를 연결하는 읽기 전용 화면 미러링 프로젝트입니다. 정차 상태에서의 검증을 대상으로 하며 WebRTC만 사용합니다. 현재 제품은 유지보수 중인 네이티브 WebRTC 수신기와 별도로 설치하는 comma 송신기로 구성됩니다. 기존 JPEG/HTTP 폴링 구현은 제거했으며, JPEG 대체 경로나 마이그레이션 모드는 제공하지 않습니다.

- [아키텍처 및 인수 검증 현황](docs/architecture.md)
- [개발 로드맵](docs/roadmap.md)
- [설치 및 업데이트](docs/webrtc-sender-installation.md)
- [검증 및 인수 기준](docs/validation.md)
- [Android WebRTC 빌드 및 호환성](docs/android-webrtc.md)
- [APK 서명 및 복구](docs/signing.md)
- [고정된 ZoomPilot 소스 근거](zoompilot/ROAD_FEED.md)
- [GitHub Actions 후보 빌드 워크플로](https://github.com/narupilot/mirror/actions/workflows/webrtc-candidate.yml)

앱은 기존 패키지 ID `io.github.dltkddnr04.commamirror`와 HMG-API 런처 액티비티 `com.nemesis.viewer.MainActivity`를 유지합니다. 이전 JPEG 버전은 WebRTC 전용 빌드와 호환되지 않으므로 교체 설치 전에 제거해야 합니다. 과거 릴리스는 이력 자료로 남지만, 현재 저장소에서는 해당 런타임을 더 이상 빌드하거나 유지보수하지 않습니다.

소프트웨어 테스트만으로 실기기 인수가 완료되지는 않습니다. 실제 comma 캡처·인코딩, Gen5W 디코딩·표시, 정차 상태 설치·업데이트·롤백, 순정 디스플레이 우선순위는 별도의 인수 기준입니다. 합성 테스트 결과를 주행 중 사용 적합성이나 실측 FPS·지연으로 해석해서는 안 됩니다.
