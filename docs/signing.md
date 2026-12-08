# Android 릴리스 서명

배포용 APK는 프로젝트의 RSA-3072 키를 사용합니다. 로컬 릴리스 빌드와 신뢰된 GitHub Actions 빌드는 동일한 키를 사용하고 APK 서명자를 커밋된 공개 인증서 지문과 비교합니다. APK는 Android API 19를 위한 Signature Scheme v1을 지원해야 합니다.

## 인증서

SHA-256 지문은 `e432234fbeec48a539c39bc7071c7d077f0e897e73e4bfa0b324dd0a03b5302e`입니다. 빌드는 [android/release-cert-sha256.txt](../android/release-cert-sha256.txt)에서 이 값을 읽습니다.

## 후보 및 릴리스 빌드

저장소는 미서명 WebRTC 후보를 빌드합니다. 후보는 배포용 APK가 아니며 서명된 제품 위에 설치해서는 안 됩니다. 임의의 로컬 서명 명령을 사용하지 마세요. 배포 서명은 아래의 보호된 워크플로에서만 수행합니다. 이 워크플로는 패키징 전에 정확한 후보 산출물, 패키지 식별자, ABI, 버전, 기존 인증서 지문 및 API 19 v1 서명 요구사항을 확인합니다.

## GitHub Actions

저장소의 Actions Secrets에는 `ANDROID_SIGNING_KEYSTORE_BASE64`, `ANDROID_SIGNING_STORE_PASSWORD`, `ANDROID_SIGNING_KEY_ALIAS`, `ANDROID_SIGNING_KEY_PASSWORD`를 사용합니다. 키스토어 파일을 Base64로 인코딩한 뒤 표준 입력으로 `gh secret set`에 전달합니다. 나머지 값도 표준 입력으로 전달합니다. 이 값을 취급할 때 셸 추적 기능은 비활성화합니다. Base64는 인코딩이며, 인코딩된 키도 원본과 동일하게 보호해야 합니다.

신뢰된 빌드는 서명 단계에서 실행기의 임시 디렉터리에 키스토어를 복원하고 종료 시 제거합니다. 풀 리퀘스트와 일반 WebRTC 후보 푸시는 프로젝트 키 없이 검사를 실행합니다.

### 보호된 WebRTC 정차 시험 서명

[수동 워크플로](../.github/workflows/webrtc-signed-candidate.yml)는 위의 기존 저장소 Actions Secrets 네 개를 재사용합니다. 현재 키가 커밋된 인증서 지문과 일치하면 키스토어를 새로 복사할 필요가 없습니다.

1. **Settings → Environments**에서 `android-release`를 생성하고 **Required reviewers**를 설정합니다. 배포 브랜치는 `main`으로 제한하고 관리자 우회를 비활성화합니다. 별도의 승인 권한을 가진 검토자가 있다면 **Prevent self-review**를 활성화합니다.
2. 보호 설정을 구성한 뒤 **Settings → Secrets and variables → Actions → Variables**에서 저장소 변수 `ANDROID_RELEASE_APPROVAL_ENABLED`를 `true`로 설정합니다. 변수가 설정되지 않았거나 검토자 규칙이 누락된 경우 워크플로는 서명 작업이 실행 자격을 얻기 전에 중단됩니다.
3. **Protected WebRTC parked-test signing → Run workflow → main**을 선택합니다. 해당 `main` 커밋의 성공적으로 완료된 **Maintained WebRTC JNI validation** **push** 실행 ID를 입력하고 검증된 기기 ABI를 선택합니다. 보호된 작업은 환경의 필수 승인을 기다립니다. `main`이 변경됐다면 이전 실행을 사용하는 대신 새 커밋의 성공한 검증 실행을 확보합니다.

워크플로는 정확한 미서명 산출물을 저장소, 실행, 커밋, ABI 및 GitHub 아카이브 다이제스트에 연결한 뒤 서명 전용 단계가 비밀 값에 접근하기 전에 패키지 매니페스트를 검사합니다. 키스토어와 서명 진단 자료는 임시 상태로 유지되며 단계 출력에 표시하지 않습니다. 기존 서명기는 동일한 서명 APK를 Manager/USB 아카이브로 패키징하기 전에 고정 인증서 및 APK v1 호환성을 확인합니다. 출력은 정차 시험을 위한 단기 Actions 산출물이며 **GitHub 릴리스 또는 실기기 인수의 증거가 아닙니다.** 워크플로는 게시하거나 설치하지 않습니다.

## 키 생성, 백업 및 복구

최초 프로비저닝은 JDK `keytool -genkeypair`, JKS 키스토어, `-keyalg RSA -keysize 3072 -sigalg SHA256withRSA -validity 10950` 및 별도로 무작위 생성한 저장소·키 비밀번호를 사용하여 한 번 수행했습니다. 프로비저닝 명령은 `-storepass:env`와 `-keypass:env`를 통해 비밀번호를 전달했습니다. `keytool -exportcert`로 공개 인증서를 내보낸 뒤 DER 바이트의 SHA-256 지문을 계산했습니다.

JKS의 암호화된 백업은 접근이 제한된 팀 저장소에 보관하고 별칭과 두 비밀번호는 승인된 비밀번호 관리자에 보관합니다. 백업을 비공개 위치에 복원하고 복구한 자격 증명을 불러온 뒤 공개 인증서를 커밋된 지문과 비교하여 복구 가능성을 확인합니다.

```bash
(
    set -o pipefail
    . ./secrets/signing.env
    keytool -exportcert -storetype JKS \
        -keystore secrets/comma-mirror-release.jks \
        -storepass:env ANDROID_SIGNING_STORE_PASSWORD \
        -alias "$ANDROID_SIGNING_KEY_ALIAS" | shasum -a 256
)
```

복구 후 필요하면 동일한 네 개의 저장소 비밀 값을 다시 등록하고 서명된 APK를 빌드하여 개인 키 접근을 확인합니다. 이후 릴리스에도 이 키를 사용합니다. 대체 키는 APK 서명 식별자를 변경하며 새 설치가 필요할 수 있습니다. 키를 사용할 수 없다면 릴리스 작업을 중단하고 원래 백업을 복구하세요.

## v0.1.0-preview.1에서의 마이그레이션

게시된 `v0.1.0-preview.1`은 빌드 시 생성된 프리뷰 키를 사용했습니다. 영구 프로젝트 인증서로 전환하려면 NEMESIS Manager를 통해 이전 앱을 제거하고 새 패키지를 재설치해야 할 수 있습니다. 제거 전에 필요한 연결 설정을 기록하세요.

## WebRTC 설치·업데이트 준비

의도적으로 서명하지 않은 루프백 Actions 후보는 별도의 앱 ID를 사용합니다. 이는 제품 업데이트가 아니며 서명하여 제품 업데이트로 변환해서는 안 됩니다. 제품 WebRTC APK를 빌드하고 별도로 인수한 뒤 신뢰된 서명 작업에서 다음 명령을 실행합니다.

```sh
# 버전 예시입니다. 실제 승인된 릴리스 버전과 Gen5W ABI를 사용하세요.
bash scripts/sign_webrtc_release.sh /path/to/product-unsigned.apk /path/to/new-output \
  0.2.0-preview.2 7 armeabi-v7a
```

이 명령은 서명 입력에 접근하기 전에 설치된 앱 ID와 런처 액티비티, 이전 개발 빌드보다 높은 버전 코드, API 19 및 선택한 네이티브 라이브러리의 ELF ABI와 최소 Android API를 검사합니다. 이후 기존 고정 서명자와 v1 서명을 확인하고 동일한 서명 바이트로 Manager 및 USB 아카이브를 생성합니다. 래퍼는 릴리스를 게시하거나 설치하지 않으며 구성된 빌드 단계 외부에서 비밀 값을 사용하지 않습니다. 서명 APK를 확보했다고 실기기 인수가 완료되는 것은 아닙니다. 기존 JPEG APK 빌드 경로 및 APK 전용 패키징 명령은 제거했습니다. 게시된 JPEG 릴리스는 과거 산출물이며 업데이트 또는 런타임 대체 경로로 지원하지 않습니다.
