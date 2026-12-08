# 설치 안내

현재 제품은 WebRTC 전용입니다. 이전 JPEG/HTTP 앱과 송신기는 더 이상 빌드하거나 지원하지 않으며 JPEG에서의 제자리 마이그레이션이나 대체 경로는 없습니다. 과거 GitHub 릴리스는 이력 산출물로 보존합니다.

## comma four 송신기

신뢰된 main의 성공한 Actions 실행에서 검토된 `webrtc-sender-stage-unsigned` 산출물을 사용합니다. 독립적으로 검토한 출처의 아카이브 다이제스트를 확인한 뒤 [WebRTC 송신기 설치](webrtc-sender-installation.md)에 설명된 번들 `install.sh` 절차를 사용합니다. 일반 파일 배치 경로는 비활성 상태입니다. 통합 정차 시험 작업에는 별도의 정확한 계획 승인, 실제 대상 근거, 비공개 TLS 등록 및 호환성 런타임 검사가 필요합니다. 실행 중인 유닛은 systemd의 제한된 실패 재시작 정책을 사용하며 부팅 자동 시작을 활성화하지 않습니다.

설치기는 서비스 유닛을 `/run/systemd/system`에만 기록합니다. `/`를 다시 마운트하거나 `/etc`에 쓰지 않습니다. 등록 전에 `/run`이 단일 `tmpfs` 마운트인지, 유닛 디렉터리가 같은 파일시스템에 있는지 검증하며 조건을 충족하지 못하면 안전하게 거부합니다. `/run`은 휘발성이므로 현재 부팅에만 등록됩니다. 로컬 테스트는 실제 systemd 활성화, V4L2 스트림 또는 물리적 송신기 설치의 완료를 주장하지 않습니다.

재부팅 후 영속적인 승인 마커와 비공개 TLS 등록 정보는 유지되지만 휘발성 유닛은 사라집니다. 지원되는 복구 명령 `plan-restore` / `restore`는 해당 항목의 소유권과 해시를 다시 검증하고 이미 승인된 유닛을 현재 부팅에 재등록합니다. 이는 검토된 수동 복구 경로입니다. 대상의 영속 시스템 유닛 경로가 읽기 전용이고 프로젝트가 순정 부팅 훅을 설치하거나 수정하지 않으므로 현재 부팅 자동 복원은 지원하지 않습니다. 고정된 ZoomPilot 부팅 흐름과도 일치합니다. `launch_chffrplus.sh`는 AGNOS를 초기화하고 `openpilot/system/manager/manager.py`를 직접 시작합니다. `process_config.py`는 관리 대상 프로세스 목록을 소유하며 ZoomPilot의 `extend_procs`에 전달합니다. 고정된 구현은 ZoomPilot이 소유한 고정 프로세스만 추가합니다. 두 파일 모두 외부 서드파티 서비스 등록을 위한 지원 훅을 제공하지 않습니다. 순정 경로를 패치하는 것은 지원되지 않는 ZoomPilot 변경입니다. systemd가 문서화한 시스템 유닛 검색 경로에는 `/etc`, `/run`, `/usr` 유닛 디렉터리가 포함되지만 `/data`는 포함되지 않습니다. 사용자가 보고한 대상의 `/etc`는 읽기 전용 ext4이고 `/run`은 휘발성입니다. 따라서 제품은 검토된 수동 `plan-restore` / `restore` 복구를 유지하고 임의의 영속 런처나 부팅 훅을 만들지 않습니다.

근거: [고정된 ZoomPilot 런처](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/launch_chffrplus.sh), [고정된 관리자 프로세스 레지스트리](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/system/manager/process_config.py), [고정된 ZoomPilot 프로세스 목록 확장](https://github.com/zoompilot/zoompilot/blob/62258a0d7ca1cbcf2267013bf2f77319fddb3ba0/openpilot/sunnypilot/system/manager/processes.py), [systemd 유닛 검색 경로](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html#System%20Unit%20Search%20Path).

캡처 훅은 정확히 고정된 ZoomPilot 렌더러만 대상으로 하며 소유권을 확보한 RGBA 데이터를 비공개 Unix 소켓으로 보냅니다. UI 프로세스 재시작, 실제 캡처·인코딩, 녹화 공존 및 복구는 정차 상태 실기기 인수가 필요합니다. 순정 ZoomPilot 녹화 파이프라인과 차량 동작은 설치기의 범위 밖입니다.

새로운 비공개 LAN 등록에서 송신기 인증서는 명시적으로 선택한 `/24`–`/30` 서브넷의 모든 사용 가능한 주소(최대 254개)에 대한 IP SAN을 포함합니다. 이는 수천 개의 LAN 주소에서 유효한 리프 인증서 식별자를 생성하는 것을 방지합니다. DHCP가 등록된 동일 인터페이스·서브넷에서 다른 주소를 할당해도 개인 키와 고정 인증서는 기기 식별자로 유지됩니다. 최초 페어링 후 Android 뷰어는 등록된 경로·서브넷에서만, 변경되지 않은 고정 인증서가 새 IP SAN을 검증할 때에만 동일 기기를 자동으로 다시 탐색하고 연결할 수 있습니다. 다른 인터페이스, 서브넷, 인증서에 포함되지 않은 주소 및 미등록 인증서는 안전하게 거부합니다.

이는 신규 등록에 적용됩니다. 기존 단일 IP 등록을 다시 작성하지 않습니다. 원래 주소에서만 계속 작동하며 DHCP로 주소가 바뀌기 전에 별도로 검토한 재등록이 필요합니다.

## Gen5W Android 뷰어

[APK 서명](signing.md)에 설명된 보호된 서명 워크플로를 사용해 서명된 WebRTC 제품 APK와 NEMESIS Manager/USB 아카이브를 생성합니다. 미서명 Actions 후보는 설치 가능한 업데이트가 아닙니다. 기존 패키지 ID와 서명 인증서를 유지합니다. NEMESIS 설치 및 업데이트 동작은 여전히 정차 상태 Gen5W 검사가 필요합니다.

1. 아카이브 체크섬과 서명 APK 인증서를 문서화된 지문과 비교하여 검증합니다.
2. 현재 설치한 앱이 종료된 JPEG 빌드라면 먼저 NEMESIS에서 제거합니다. WebRTC 앱은 기존 런타임이나 설정을 마이그레이션하지 않습니다. 이후 기존 Manager를 통해 NEMESIS USB 패키지를 설치합니다.
3. 뷰어 설정에서 로컬 `viewer-enrollment.json` 인증서·주소를 가져와 검토한 뒤 comma MICI 패널의 **Gen5W enrollment**에서 발급한 현재 8자리 PIN을 입력합니다. Browser PIN은 사용하지 않습니다. 페어링은 독립적으로 철회 가능한 Gen5W 자격 증명을 생성합니다. 탐색은 주소만 제안하며 신뢰나 접근 권한을 등록하지 않습니다.
4. 정차 상태에서 실제 영상, 화면비 유지, 오래된 프레임 제거 및 순정 경고·후방 카메라 우선순위를 확인합니다.
5. 정기적으로 사용하기 전에 대상에서 업데이트 및 제거 롤백을 검증합니다.

이 절차는 실기기 인수 단계이며 대상 기기가 통과했다는 주장이 아닙니다.
