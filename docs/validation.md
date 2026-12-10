# 검증 및 인수 기준

## 소프트웨어 검사

WebRTC 후보 빌드 워크플로는 Python, ZoomPilot 훅, Go 전송, 브라우저, API 19 Java, 송신기 번들 및 가상 루트 파일시스템 트랜잭션 검사를 실행합니다. 별도의 보호된 서명 워크플로는 정확히 일치하는 미서명 후보를 검증한 뒤 기존 인증서로 서명합니다. 미서명 결과와 합성 테스트 결과는 설치 가능한 릴리스의 근거가 아닙니다.

로컬에서 저장소 검사를 실행합니다.

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s zoompilot/tests -v
(cd webrtc && go test -mod=readonly ./... && go vet -mod=readonly ./...)
```

브라우저·Android 픽스처는 합성 H.264만 사용합니다. 인증된 시그널링, 피드 라우팅, 디코딩된 실제 픽셀 표시, 전환, 오래된 화면 비우기, 재연결 및 인증서·자격 증명 오류 시 안전한 거부를 검사합니다. JPEG 런타임 엔드포인트나 폴링 클라이언트는 남아 있지 않습니다.

## 정차 상태 실기기 인수

차량과 분리한 comma four의 [2688×1520 원본 및 동시 인코딩 관측 기록](comma-four-full-resolution-bench-2026-12-10.md)은 아래 인수 기준과 별개입니다.

실기기 인수는 독립된 검증 단계이며 정확한 comma four, ZoomPilot 빌드, Gen5W, NEMESIS 버전 및 보호된 서명 패키지를 정차 상태에서 시험하기 전까지 완료되지 않습니다. 다음 항목은 소프트웨어 테스트만으로 입증할 수 없습니다.

- 런타임의 읽기 전용 V4L2 형식 및 버퍼 레이아웃, 실제 constrained baseline/CAVLC SPS, 키프레임 복구 및 지속적인 인코딩 성공.
- 지원되는 UI 생명주기 이후 UI 훅 가져오기 및 실제 최종 렌더링 캡처. 개발용 픽스처를 위해 카메라나 UI 데이터를 수집해서는 안 됩니다.
- 순정 녹화와 인코더의 동시 사용, ZoomPilot 추론·카메라 캡처·녹화·렌더링에 유의미한 성능 회귀가 없는지 확인.
- 실제 Gen5W ABI와 MediaCodec H.264 디코딩, 표시 프레임 간격, 화면비 유지 및 지속적인 세션 복구.
- 비공개 Wi-Fi TLS/ICE 도달성, DHCP 재바인딩, 제거 없는 NEMESIS 설치·업데이트, 서명 패키지 연속성, 서비스 롤백 및 제거.
- 순정 경고·후방 카메라 우선순위 및 기존 디스플레이 제한.

캡처·인코딩·수신·표시 속도를 각각 측정합니다. 주 화면 20 FPS, 보조 화면당 5 FPS, 종단 간 지연 100ms 이하는 목표일 뿐입니다. 물리적 디스플레이 또는 유효한 동기화 측정 경계를 실제 관측하지 않았다면 표시 FPS나 종단 간 지연을 보고하지 않습니다. 수동 설치 및 복구 절차는 [송신기 설치](webrtc-sender-installation.md)를 참고하세요.
