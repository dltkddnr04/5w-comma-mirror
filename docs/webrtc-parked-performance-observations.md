# 정차 시험의 성능 관측 기록

이 검사는 로컬 JSONL 기록의 완전성과 수치를 검토한다. 기존 호스트 검증
`run`/ `verify`와 별도로 실행하며, 결과에 `hardwareAcceptance: not-assessed`와
`releaseEligible: false`를 기록한다. 합성 로그나 운영자가 입력한 관측 기록의
출처를 독립적으로 증명하지 않는다.

## 시험 대상 확인

- 검토한 후보 APK의 파일 SHA-256, 버전·versionCode, 앱 ID
  `io.github.dltkddnr04.commamirror`, 진입점 `com.nemesis.viewer.MainActivity`를
  기록한다. 실제 Gen5W의 API·ABI와 APK에 포함된 유지보수 수신기의 API·ABI를
  대조한다. 기존 서명 인증서와 API 19의 v1 서명 연속성은 프로젝트의 기존
  릴리스 검증 절차에서 확인한다. 설치·런처·업데이트/제거와 OEM 화면 우선권은
  별도 실기기 항목이다.
- 송출기에서 사용할 정확한 `bin/mirror-integration`의 SHA-256을 기록한다.
  승인된 스테이징 트리와 소스 커밋, ZoomPilot SHA, AGNOS 버전, 계정/그룹의
  소켓·카메라 IPC·인코더 접근, FFmpeg V4L2 백엔드와 클라이언트 수를 별도로
  대조한다. 실행 파일의 SHA-256은 송출기 아카이브 전체의 SHA-256과 구분한다.
  로컬 준비 응답에서 실제 RAW UI, VisionIPC, 녹화 공존이나 성능을 추정하지 않는다.
- 각 모드와 기본 피드 선택마다 독립 기록을 만든다. `single`은 선택한 공개 피드만
  20 FPS로, `multiview`는 공개 피드 UI·Wide·Narrow 중 선택한 피드를 20 FPS,
  나머지를 각각 5 FPS로 검토한다. 기본 단일 모드와 멀티뷰는 다른 시험이다.
  Gen5W 펌웨어, AP, 시험 중 모드 전환·재접속과 측정 조건을 별도 검토 메모에 적는다.
  새로운 epoch로 바뀐 경우 새 기록을 시작하고, 장애·복구 구간도 별도 보존한다.
  주소·토큰·개인 영상·장치 식별자는 이 JSONL에 넣지 않는다.

## 관측 수집

**물리 화면 지연.** 한 대의 고속 카메라(보정된 120–2000 FPS)로 원본 가시
이벤트와 Gen5W 화면을 같은 시간축에서 촬영한다. UI는 콤마 화면의 고유한
시각 변화, 도로 피드는 원본 카메라와 측정 카메라가 모두 볼 수 있는 시험
표식을 참조한다. 동시에 촬영하거나 동일 이벤트를 구분할 수 없다면 해당
측정은 미완료다. 각 피드의 이벤트 수를 사전에 정하고, 연속된 표식마다 원본
전환이 처음 보인 프레임과 Gen5W 전환이 처음 보인 프레임의 인덱스를 남긴다.
수신 화면에서 보이지 않은 표식은 `viewer_frame: null`로 남긴다. 가변 프레임
레이트, 녹화 드롭, 롤링 셔터 등으로 공통 프레임 시간과 불확도를 정할 수 없는
촬영은 사용하지 않는다. 촬영 파일 대신 관측 숫자만 검사기에 전달한다.

**스트림 지표.** 캡처, 인코더 완료, 수신기의 완성된 프레임 수신, 실제 표시
관측을 각각 기록한다. 단순 HTTP 응답·RTP 패킷 수, 디코더 입력/출력 개수,
Surface에 넘긴 개수만으로 표시 프레임을 기록하지 않는다. 각 단계에서 실제
관측을 시작·종료한 로컬 단조 시계 시각을 기록하며, 첫/마지막 프레임에 맞춰
관측 창을 줄이지 않는다. 단계별로 원본 epoch와 프레임 시퀀스를 대조할 수 있는
관측만 사용한다. 목록의 순번이나 RTP 패킷 번호로 원본 프레임 ID를 추정하지
않는다.

현재 배포 경로에는 이 형식의 네 단계 관측을 자동으로 내보내는 인터페이스가
확인되지 않았다. 필요한 표시 관측 또는 프레임 ID를 확보하지 못하면 해당
단계를 누락으로 남긴다. 송출기의 로컬 readiness, 합성 RTP 소요 시간, 다른
장치의 단조 시계 값을 빼서 채우지 않는다.

**자원 지표.** 승인된 Linux 쪽에서 기존 스크립트를 동일한 조건의 비활성·활성
구간에 별도로 사용한다.

```sh
python3 scripts/measure_resources.py --pid PID --interface wlan0 --samples 30 --interval 1
```

CPU·RSS·인터페이스 바이트는 호스트 자원 관측이다. 같은 PID가 재사용되거나
카운터가 리셋되면 샘플링은 오류로 끝난다. 인터페이스 수치에는 다른 트래픽이
포함된다. GPU·온도·녹화·추론 변화는 적합한 독립 관측이 필요하며, 자원 샘플로
종단 지연을 판정하지 않는다.

## JSONL 및 검사 명령

아래 줄은 형식 예시다. 테스트 데이터의 전체 관측을 생성하는 코드는
`tests/test_webrtc_performance_observation.py`에 있다.

```jsonl
{"type":"performance-trace","schema":1,"provenance":"synthetic","apk_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","sender_sha256":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","mode":"single","primary_feed":"ui","physical":{"method":"single-calibrated-camera","camera_rate_num":240,"camera_rate_den":1,"extra_uncertainty_ns":2000000,"events_per_feed":30}}
{"type":"stage-window","feed":"ui","stage":"capture","clock":"sender.monotonic_ns","epoch":"ui-run-a","begin_ns":1000000000,"end_ns":11000000000}
{"type":"stage-frame","feed":"ui","stage":"capture","clock":"sender.monotonic_ns","epoch":"ui-run-a","sequence":10,"observed_ns":1001000000}
{"type":"physical-transition","feed":"ui","marker":1,"source_frame":40,"viewer_frame":52}
```

- 현장 관측의 `provenance`는 `parked-operator-observed`다. 물리 관측이 없으면
  `physical: null`로 둔다. `events_per_feed`는 피드당 30–10,000개다.
- 각 피드의 `capture`, `encode`, `receive`, `display`에 독립적으로 잰
  10–600초의 관측 창을 한 개씩 먼저 기록한다. `begin_ns`는 포함하고
  `end_ns`는 제외한다. 프레임은 단계별로 시퀀스와 관측 시각이 증가해야 한다.
  송출기는 `sender.monotonic_ns` 또는 `sender.boottime_ns`, 수신기는
  `viewer.monotonic_ns`를 실제 계측에 맞게 지정한다. 동일 피드의 원본 epoch를
  모든 단계에 기록한다.
- 검사 결과는 단계마다 실효 FPS, 프레임 간격 분포와 시작/종료를 포함한 최대
  공백을 구분한다. 전체 관측 FPS가 목표를 충족하고, 최대 공백은 목표 간격의
  두 배 이하, 완전한 1초 창에는 최소 목표 FPS에서 한 프레임을 뺀 수 이상의
  관측이 있어야 한다. 모두 같은 시계로 대조 가능한 경우에만
  캡처→인코드와 수신→표시 구간을 계산한다. 인코드→수신은 프레임 ID 포함
  관계만 보고하며, 두 장치 시계를 빼지 않는다.
- 물리 지연은 `(viewer_frame - source_frame) / camera_fps`다. 카메라의 한
  프레임 양자화 오차와 별도로 계측한 추가 불확도를 더한 보수적 상한도 보고한다.
  누락 없는 관측의 최대 상한이 100 ms 이하여야 물리 지표가 통과한다.

검사기에 제공하는 기대 해시는 JSONL에서 복사하지 않고 검토한 아티팩트에서
독립적으로 계산한다.

```sh
python3 scripts/webrtc_host_acceptance.py assess-parked \
  --trace observations.jsonl \
  --expected-apk-sha256 "$REVIEWED_APK_SHA256" \
  --expected-sender-sha256 "$REVIEWED_SENDER_SHA256"
```

종료 코드 0은 기록·수치 조건 충족, 1은 조건 미충족 또는 잘못된 입력이다.
이 결과와 원본 관측의 검토는 별도 실기기 승인 절차에 제출하는 성능 증거다.
기존 보호된 서명, NEMESIS 설치, HMG-API 런처, 정차 상태의 OEM 우선권, 장치
권한, 장시간 안정성 및 원복 게이트를 대신하지 않는다.
