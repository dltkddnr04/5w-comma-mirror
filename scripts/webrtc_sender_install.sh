#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
PRODUCT=5w-comma-mirror-webrtc
STAGE="$ROOT/payload/$PRODUCT"

usage() {
  cat >&2 <<'EOF'
usage:
  ./install.sh verify <bundle-manifest-sha256>
  ./install.sh plan-install <bundle-manifest-sha256> --target-evidence FILE --target-evidence-sha256 SHA --version-code N
  ./install.sh install <bundle-manifest-sha256> --target-evidence FILE --target-evidence-sha256 SHA --version-code N --approve-plan-sha256 SHA
  ./install.sh status <bundle-manifest-sha256> --target-evidence FILE --target-evidence-sha256 SHA
  ./install.sh hook-status|hook-plan-install|hook-install|hook-plan-remove|hook-remove <bundle-manifest-sha256> [target evidence options]
  ./install.sh plan-start|start|plan-stop|stop|plan-uninstall|uninstall|recover <bundle-manifest-sha256> [target evidence options]

Install only places the sender inactive. Start is a separate, manually
approved action and never enables boot startup. This script never calls sudo.
EOF
  exit 2
}

[ "$#" -ge 2 ] || usage
COMMAND=$1
EXPECTED_BUNDLE_SHA=$2
shift 2
case "$EXPECTED_BUNDLE_SHA" in
  *[!0-9a-f]*|'') usage ;;
esac
[ "${#EXPECTED_BUNDLE_SHA}" -eq 64 ] || usage

command -v python3 >/dev/null 2>&1 || { echo "python3 is required" >&2; exit 2; }
command -v sha256sum >/dev/null 2>&1 || { echo "sha256sum is required" >&2; exit 2; }
command -v awk >/dev/null 2>&1 || { echo "awk is required" >&2; exit 2; }
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || {
  echo "Python 3.9 or newer is required" >&2
  exit 2
}
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$ROOT${PYTHONPATH+:$PYTHONPATH}" \
  python3 "$ROOT/scripts/verify_webrtc_sender_bundle.py" \
  --root "$ROOT" --expected-manifest-sha256 "$EXPECTED_BUNDLE_SHA" >/dev/null

if [ "$COMMAND" = verify ]; then
  [ "$#" -eq 0 ] || usage
  printf 'SENDER_BUNDLE_INTEGRITY_PASS source_bundle=%s\n' "$EXPECTED_BUNDLE_SHA"
  exit 0
fi

STAGE_SHA=$(sha256sum "$STAGE/manifest.json" | awk '{print $1}')
export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$ROOT${PYTHONPATH+:$PYTHONPATH}"
cd "$ROOT"

case "$COMMAND" in
  plan-install)
    exec python3 -m scripts.install_webrtc_sender plan --stage "$STAGE" \
      --manifest-sha256 "$STAGE_SHA" "$@" ;;
  install)
    exec python3 -m scripts.install_webrtc_sender apply --stage "$STAGE" \
      --manifest-sha256 "$STAGE_SHA" "$@" ;;
  status)
    exec python3 -m scripts.install_webrtc_sender status-service "$@" ;;
  hook-status)
    exec python3 -m scripts.capture_hook_transaction status \
      --bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  hook-plan-install)
    exec python3 -m scripts.capture_hook_transaction plan-install \
      --bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  hook-install)
    exec python3 -m scripts.capture_hook_transaction install \
      --bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  hook-plan-remove)
    exec python3 -m scripts.capture_hook_transaction plan-remove \
      --bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  hook-remove)
    exec python3 -m scripts.capture_hook_transaction remove \
      --bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  plan-start)
    exec python3 -m scripts.install_webrtc_sender plan-activate "$@" ;;
  start)
    exec python3 -m scripts.install_webrtc_sender activate "$@" ;;
  plan-stop)
    exec python3 -m scripts.install_webrtc_sender plan-deactivate "$@" ;;
  stop)
    exec python3 -m scripts.install_webrtc_sender deactivate "$@" ;;
  plan-uninstall)
    exec python3 -m scripts.install_webrtc_sender plan-remove "$@" ;;
  uninstall)
    exec python3 -m scripts.install_webrtc_sender remove "$@" ;;
  recover)
    exec python3 -m scripts.install_webrtc_sender recover "$@" ;;
  *) usage ;;
esac
