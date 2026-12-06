#!/bin/sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
PRODUCT=5w-comma-mirror-webrtc
STAGE="$ROOT/payload/$PRODUCT"

usage() {
  cat >&2 <<'EOF'
usage:
  ./install.sh verify <bundle-manifest-sha256>
  ./install.sh collect-target <bundle-manifest-sha256>
  ./install.sh prepare-target-evidence <bundle-manifest-sha256> --reviewed-agnos-release 20.6
  ./install.sh probe-encoder-once <bundle-manifest-sha256> --reviewed-agnos-release 20.6 --confirm-parked-synthetic-session --confirm-no-other-encoder-session
  ./install.sh prepare-activation-evidence <bundle-manifest-sha256> --reviewed-agnos-release 20.6 --encoder-observation FILE
  ./install.sh plan-install <bundle-manifest-sha256> --target-evidence FILE --target-evidence-sha256 SHA --version-code N
  ./install.sh install <bundle-manifest-sha256> --target-evidence FILE --target-evidence-sha256 SHA --version-code N --approve-plan-sha256 SHA
  ./install.sh status <bundle-manifest-sha256> --target-evidence FILE --target-evidence-sha256 SHA
  ./install.sh hook-status|hook-plan-install|hook-install|hook-plan-remove|hook-remove <bundle-manifest-sha256> [target evidence options]
  ./install.sh plan-start|start|plan-restore|restore|plan-stop|stop|plan-uninstall|uninstall|recover <bundle-manifest-sha256> [target evidence options]
  sudo ./install.sh plan-parked-run <bundle-manifest-sha256> --target-evidence FILE --target-evidence-sha256 SHA --version-code N --interface IFACE --bind IPV4 --scope CIDR [--enrollment-dir DIR]
  sudo ./install.sh parked-run <bundle-manifest-sha256> --target-evidence FILE --target-evidence-sha256 SHA --version-code N --interface IFACE --bind IPV4 --scope CIDR [--enrollment-dir DIR] --approve-plan-sha256 SHA
  sudo ./install.sh install-and-start <bundle-manifest-sha256> --target-evidence FILE --target-evidence-sha256 SHA --version-code N --interface IFACE --bind IPV4 --scope CIDR [--enrollment-dir DIR]

Install only places the sender inactive. Start is a separate, manually
approved action and never enables boot startup. After reboot, `plan-restore`
and `restore` can re-register a still-approved sender unit for the current boot
without replacing enrollment or the approval marker. `install-and-start` is a
single interactive clean-install command: it prints the complete plan and
continues only after the operator types the exact plan digest. The separate
plan/run commands remain available for review workflows. First-use TLS
enrollment is created only when its private directory is absent; existing
enrollment is never rotated. This script never calls sudo.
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
python3 -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' || {
  echo "Python 3.9 or newer is required" >&2
  exit 2
}
python3 -I -B "$ROOT/scripts/verify_webrtc_sender_bundle.py" \
  --root "$ROOT" --expected-manifest-sha256 "$EXPECTED_BUNDLE_SHA" >/dev/null

if [ "$COMMAND" = verify ]; then
  [ "$#" -eq 0 ] || usage
  printf 'SENDER_BUNDLE_INTEGRITY_PASS source_bundle=%s\n' "$EXPECTED_BUNDLE_SHA"
  exit 0
fi

STAGE_SHA=$(sha256sum "$STAGE/manifest.json" | awk '{print $1}')
cd "$ROOT"

case "$COMMAND" in
  collect-target)
    [ "$#" -eq 0 ] || usage
    exec python3 -I -B "$ROOT/scripts/collect_webrtc_target_evidence.py" ;;
  prepare-target-evidence)
    exec python3 -I -B "$ROOT/scripts/collect_webrtc_target_evidence.py" \
      --prepare-inactive-placement "$@" ;;
  probe-encoder-once)
    exec python3 -I -B "$ROOT/scripts/collect_webrtc_target_evidence.py" \
      --probe-encoder-once --expected-bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  prepare-activation-evidence)
    exec python3 -I -B "$ROOT/scripts/collect_webrtc_target_evidence.py" \
      --prepare-activation-evidence "$@" ;;
  plan-install)
    exec python3 -E -s -B -m scripts.install_webrtc_sender plan --stage "$STAGE" \
      --manifest-sha256 "$STAGE_SHA" "$@" ;;
  install)
    exec python3 -E -s -B -m scripts.install_webrtc_sender apply --stage "$STAGE" \
      --manifest-sha256 "$STAGE_SHA" "$@" ;;
  status)
    exec python3 -E -s -B -m scripts.install_webrtc_sender status-service "$@" ;;
  hook-status)
    exec python3 -E -s -B -m scripts.capture_hook_transaction status \
      --bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  hook-plan-install)
    exec python3 -E -s -B -m scripts.capture_hook_transaction plan-install \
      --bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  hook-install)
    exec python3 -E -s -B -m scripts.capture_hook_transaction install \
      --bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  hook-plan-remove)
    exec python3 -E -s -B -m scripts.capture_hook_transaction plan-remove \
      --bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  hook-remove)
    exec python3 -E -s -B -m scripts.capture_hook_transaction remove \
      --bundle-manifest-sha256 "$EXPECTED_BUNDLE_SHA" "$@" ;;
  plan-start)
    exec python3 -E -s -B -m scripts.install_webrtc_sender plan-activate "$@" ;;
  start)
    exec python3 -E -s -B -m scripts.install_webrtc_sender activate "$@" ;;
  plan-restore)
    exec python3 -E -s -B -m scripts.install_webrtc_sender plan-restore-service "$@" ;;
  restore)
    exec python3 -E -s -B -m scripts.install_webrtc_sender restore-service "$@" ;;
  plan-stop)
    exec python3 -E -s -B -m scripts.install_webrtc_sender plan-deactivate "$@" ;;
  stop)
    exec python3 -E -s -B -m scripts.install_webrtc_sender deactivate "$@" ;;
  plan-uninstall)
    exec python3 -E -s -B -m scripts.install_webrtc_sender plan-remove "$@" ;;
  uninstall)
    exec python3 -E -s -B -m scripts.install_webrtc_sender remove "$@" ;;
  recover)
    exec python3 -E -s -B -m scripts.install_webrtc_sender recover "$@" ;;
  plan-parked-run)
    exec python3 -E -s -B -m scripts.parked_sender_flow plan "$EXPECTED_BUNDLE_SHA" "$@" ;;
  parked-run)
    exec python3 -E -s -B -m scripts.parked_sender_flow run "$EXPECTED_BUNDLE_SHA" "$@" ;;
  install-and-start)
    exec python3 -E -s -B -m scripts.parked_sender_flow install-and-start "$EXPECTED_BUNDLE_SHA" "$@" ;;
  *) usage ;;
esac
