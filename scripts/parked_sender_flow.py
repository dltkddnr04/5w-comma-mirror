"""Plan and run one explicitly approved, manual-only fresh sender deployment.

The command is fail-closed and never enables boot. Enrollment is supplied in a
private local directory; it is copied only after the exact deployment plan is
approved. All rollback is limited to this project's exact service, pinned hook,
and owned payload. Private enrollment is retained for recovery.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import stat
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import capture_hook_transaction as hook
from scripts import install_webrtc_sender as sender
from scripts import stage_webrtc_sender as stager
from scripts import verify_webrtc_sender_bundle as bundle_verifier


MAX_CONFIG_BYTES = 16 * 1024
MAX_CERT_KEY_BYTES = 128 * 1024
ENROLLMENT_FILES = {"private/lan.json", "private/cert.pem", "private/key.pem"}


def _openpilot_root(installer: sender.SenderInstaller, evidence: dict) -> Path:
    # Synthetic rehearsals map the fixed target path into the isolated fake root.
    # The real CLI rejects synthetic evidence and always uses the collected path.
    if installer.allow_synthetic:
        return installer.fs.path / "openpilot"
    return Path(evidence["openpilot_root"])


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _read_enrollment(directory: Path, *, expected_uid: int, expected_gid: int) -> tuple[dict[str, bytes], str]:
    directory = Path(directory)
    if directory.is_symlink() or not directory.is_dir() or directory.resolve(strict=True) != directory.absolute():
        raise sender.InstallError("private enrollment input directory is missing or unsafe")
    root_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    private_fd = -1
    try:
        root_info = os.fstat(root_fd)
        if (stat.S_IMODE(root_info.st_mode) != 0o700
                or (root_info.st_uid, root_info.st_gid) not in {(0, 0), (expected_uid, expected_gid)}):
            raise sender.InstallError("private enrollment input directory must be owner-only and locally owned")
        private_fd = os.open("private", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                             | getattr(os, "O_NOFOLLOW", 0), dir_fd=root_fd)
        private_info = os.fstat(private_fd)
        if (stat.S_IMODE(private_info.st_mode) != 0o700
                or (private_info.st_uid, private_info.st_gid) not in {(0, 0), (expected_uid, expected_gid)}):
            raise sender.InstallError("private enrollment input must contain an owner-only private directory")
        observed = set(os.listdir(private_fd))
        if observed != {"lan.json", "cert.pem", "key.pem"}:
            raise sender.InstallError("private enrollment requires exactly lan.json, cert.pem, and key.pem")
        payload = {}
        for name in sorted(observed):
            relative = f"private/{name}"
            maximum = MAX_CONFIG_BYTES if name == "lan.json" else MAX_CERT_KEY_BYTES
            fd = os.open(name, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                         | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0), dir_fd=private_fd)
            try:
                info = os.fstat(fd)
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > maximum
                        or (info.st_uid, info.st_gid) not in {(0, 0), (expected_uid, expected_gid)}):
                    raise sender.InstallError("private enrollment files must be bounded, private, regular, and owner-only")
                chunks, remaining = [], maximum + 1
                while remaining:
                    chunk = os.read(fd, min(16 * 1024, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                data = b"".join(chunks)
                if len(data) != info.st_size or len(data) > maximum:
                    raise sender.InstallError("private enrollment file changed or exceeded its bound")
                payload[relative] = data
            finally:
                os.close(fd)
    finally:
        if private_fd >= 0:
            os.close(private_fd)
        os.close(root_fd)
    config = sender._strict_json(payload["private/lan.json"], "private LAN enrollment")
    if (set(config) != {"bind", "scope", "interface", "certificate", "private_key", "token", "browser_viewer"}
            or config.get("certificate") != "private/cert.pem"
            or config.get("private_key") != "private/key.pem"):
        raise sender.InstallError("private LAN enrollment must reference the fixed local certificate and key")
    # Validate all non-secret enrollment semantics without creating a socket,
    # reading back target files, or echoing the bearer/certificate/private key.
    try:
        raw_ip, raw_port = config["bind"].rsplit(":", 1)
        address = ipaddress.IPv4Address(raw_ip)
        port = int(raw_port)
        network = ipaddress.IPv4Network(config["scope"])
        private_networks = (ipaddress.IPv4Network("10.0.0.0/8"),
                            ipaddress.IPv4Network("172.16.0.0/12"),
                            ipaddress.IPv4Network("192.168.0.0/16"))
        if (not 1 <= port <= 65535 or str(port) != raw_port or address not in network
                or not any(network.subnet_of(scope) for scope in private_networks)
                or not isinstance(config["interface"], str)
                or re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}", config["interface"]) is None
                or not isinstance(config["token"], str) or len(config["token"].encode("utf-8")) != 32
                or type(config["browser_viewer"]) is not bool
                or not payload["private/cert.pem"] or not payload["private/key.pem"]):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise sender.InstallError("private LAN enrollment failed its bounded startup preflight") from exc
    digest = _sha(_canonical({name: _sha(data) for name, data in sorted(payload.items())}))
    return payload, digest


def _installed_enrollment_digest(installer: sender.SenderInstaller, uid: int, gid: int) -> str:
    payload = {}
    for relative in sorted(ENROLLMENT_FILES):
        data, info = installer.fs.read_file(f"{sender.DEST}/{relative}",
                                            MAX_CONFIG_BYTES if relative.endswith("lan.json") else MAX_CERT_KEY_BYTES)
        if (stat.S_IMODE(info.st_mode) != 0o600 or (info.st_uid, info.st_gid) != (uid, gid)):
            raise sender.InstallError("installed private enrollment has unsafe owner or mode")
        payload[relative] = data
    digest = _sha(_canonical({name: _sha(data) for name, data in sorted(payload.items())}))
    return digest


def _candidate_state_sha(installer, bundle, evidence, evidence_sha, install_plan_sha, version_code) -> str:
    state = installer._candidate_state(bundle, evidence, evidence_sha, install_plan_sha, version_code)
    return _sha(sender._target_state_bytes(state))


def plan_deploy(installer: sender.SenderInstaller, bundle_root: Path, bundle_sha: str,
                evidence: dict, evidence_sha: str, version_code: int,
                enrollment_dir: Path) -> tuple[dict, str, dict]:
    verified = bundle_verifier.verify(bundle_root, bundle_sha)
    stage = Path(bundle_root) / "payload" / sender.PRODUCT
    stage_manifest_sha = _sha((stage / stager.MANIFEST).read_bytes())
    supplied, enrollment_sha = _read_enrollment(
        enrollment_dir, expected_uid=evidence["service_uid"], expected_gid=evidence["service_gid"])
    current, current_sha = installer._current(evidence)
    if current is not None:
        stage_manifest_sha = _sha((stage / stager.MANIFEST).read_bytes())
        if (current.get("status") == "removed-private-retained"
                and current.get("version_code") == version_code
                and current.get("source_manifest_sha256") == stage_manifest_sha
                and _installed_enrollment_digest(installer, evidence["service_uid"], evidence["service_gid"])
                    == enrollment_sha):
            service_state = installer.service_boundary.inspect(stager.UNIT.encode("utf-8"))
            if service_state["registered"] or service_state["active"] or service_state["boot_enabled"]:
                raise sender.InstallError("rolled-back sender still has service state; recover before retry")
            hook_plan, hook_sha = hook.make_plan(
                _openpilot_root(installer, evidence), "install", bundle_manifest_sha256=bundle_sha,
                target_evidence_sha256=evidence_sha)
            if hook_plan["state"] not in {"absent", "installed"}:
                raise sender.InstallError("rolled-back capture hook state is not recognized")
            install_plan, install_sha, bundle = installer.plan_install(
                stage, stage_manifest_sha, evidence, evidence_sha, version_code)
            if (install_plan["operation"] != "install"
                    or install_plan["current_manifest_sha256"] != current_sha):
                raise sender.InstallError("rolled-back package state changed before explicit retry")
            candidate_sha = _candidate_state_sha(
                installer, bundle, evidence, evidence_sha, install_sha, version_code)
            activation_plan = installer._service_plan(
                "activate", candidate_sha, evidence_sha, stager.UNIT.encode("utf-8"), service_state)
            activation_sha = _sha(_canonical(activation_plan))
            plan = {
                "schema": 1, "product": sender.PRODUCT,
                "operation": "retry-exact-rolled-back-first-install",
                "bundle_manifest_sha256": bundle_sha,
                "stage_manifest_sha256": verified["stage_manifest_sha256"],
                "target_evidence_sha256": evidence_sha, "version_code": version_code,
                "current_manifest_sha256": current_sha,
                "install_plan_sha256": install_sha,
                "capture_hook_plan_sha256": hook_sha,
                "activation_plan_sha256": activation_sha,
                "enrollment_sha256": enrollment_sha,
                "unit_sha256": _sha(stager.UNIT.encode("utf-8")),
                "readiness_timeout_seconds": sender.SENDER_READY_TIMEOUT_SECONDS,
                "boot_enable": False,
                "ui_process_restart": "never; use the supported parked UI lifecycle if the exact hook was newly installed",
                "private_enrollment_copied": False,
            }
            return plan, _sha(_canonical(plan)), {
                "stage": stage, "stage_manifest_sha256": stage_manifest_sha,
                "install_plan_sha256": install_sha, "supplied": supplied,
                "enrollment_sha256": enrollment_sha, "hook_plan": hook_plan,
                "hook_plan_sha256": hook_sha, "activation_plan_sha256": activation_sha,
                "retry": True,
            }
        service = installer.service_status(evidence, evidence_sha)
        if (current.get("status") == "installed" and current.get("version_code") == version_code
                and current.get("source_manifest_sha256") == stage_manifest_sha
                and service.get("service") == "active" and service.get("boot_enabled") is False
                and _installed_enrollment_digest(installer, evidence["service_uid"], evidence["service_gid"])
                    == enrollment_sha
                and hook._inspect(_openpilot_root(installer, evidence))[0] == "installed"):
            plan = {
                "schema": 1, "product": sender.PRODUCT, "operation": "already-active-no-op",
                "bundle_manifest_sha256": bundle_sha, "target_evidence_sha256": evidence_sha,
                "current_manifest_sha256": current_sha, "version_code": version_code,
                "enrollment_sha256": enrollment_sha, "activation": "manual-only",
                "boot_enable": False, "mutates_target": False,
            }
            return plan, _sha(_canonical(plan)), {"no_op": True}
        raise sender.InstallError("an existing sender install differs or is inactive; first-install flow refuses mutation")
    install_plan, install_sha, bundle = installer.plan_install(
        stage, stage_manifest_sha, evidence, evidence_sha, version_code)
    if install_plan["operation"] != "install" or install_plan["current_manifest_sha256"] is not None:
        raise sender.InstallError("combined parked flow accepts only a clean first WebRTC install; updates stay inactive")

    hook_plan, hook_sha = hook.make_plan(
        _openpilot_root(installer, evidence), "install", bundle_manifest_sha256=bundle_sha,
        target_evidence_sha256=evidence_sha)
    service_state = installer.service_boundary.inspect(stager.UNIT.encode("utf-8"))
    if service_state["registered"] or service_state["active"] or service_state["boot_enabled"]:
        raise sender.InstallError("sender service already exists; combined first-install flow refused")
    candidate_sha = _candidate_state_sha(installer, bundle, evidence, evidence_sha, install_sha, version_code)
    activation_plan = installer._service_plan(
        "activate", candidate_sha, evidence_sha, stager.UNIT.encode("utf-8"), service_state)
    activation_sha = _sha(_canonical(activation_plan))
    plan = {
        "schema": 1,
        "product": sender.PRODUCT,
        "operation": "fresh-parked-install-start",
        "bundle_manifest_sha256": bundle_sha,
        "stage_manifest_sha256": verified["stage_manifest_sha256"],
        "target_evidence_sha256": evidence_sha,
        "version_code": version_code,
        "install_plan_sha256": install_sha,
        "capture_hook_plan_sha256": hook_sha,
        "activation_plan_sha256": activation_sha,
        "enrollment_sha256": enrollment_sha,
        "unit_sha256": _sha(stager.UNIT.encode("utf-8")),
        "readiness_timeout_seconds": sender.SENDER_READY_TIMEOUT_SECONDS,
        "boot_enable": False,
        "ui_process_restart": "never; use the supported parked UI lifecycle if the exact hook was newly installed",
        "private_enrollment_copied": True,
    }
    return plan, _sha(_canonical(plan)), {"stage": stage, "stage_manifest_sha256": stage_manifest_sha,
                                          "install_plan_sha256": install_sha, "supplied": supplied,
                                          "enrollment_sha256": enrollment_sha, "hook_plan": hook_plan,
                                          "hook_plan_sha256": hook_sha, "activation_plan_sha256": activation_sha}


def _rollback_fresh_install(installer, evidence, evidence_sha, openpilot_root, bundle_sha,
                            hook_was_absent: bool, installed: bool) -> list[str]:
    completed = []
    state = installer.service_boundary.inspect(stager.UNIT.encode("utf-8"))
    if state["registered"] or state["active"] or state["boot_enabled"]:
        return ["service-recovery-required; payload and hook retained"]
    if hook_was_absent:
        hook_state, _ = hook._inspect(Path(openpilot_root))
        if hook_state == "installed":
            hook_plan, hook_sha = hook.make_plan(
                Path(openpilot_root), "remove", bundle_manifest_sha256=bundle_sha,
                target_evidence_sha256=evidence_sha)
            hook.apply(Path(openpilot_root), "remove", hook_sha,
                       bundle_manifest_sha256=bundle_sha, target_evidence_sha256=evidence_sha)
            completed.append("pinned-hook-restored")
    if installed:
        remove_plan, remove_sha = installer.plan_remove(evidence, evidence_sha)
        installer.apply_remove(evidence, evidence_sha, remove_sha)
        completed.append("owned-payload-removed-private-state-retained")
    return completed


def run_deploy(installer: sender.SenderInstaller, bundle_root: Path, bundle_sha: str,
               evidence: dict, evidence_sha: str, version_code: int, enrollment_dir: Path,
               approved_plan_sha: str) -> dict:
    plan, plan_sha, context = plan_deploy(installer, bundle_root, bundle_sha, evidence,
                                          evidence_sha, version_code, enrollment_dir)
    if approved_plan_sha != plan_sha:
        raise sender.InstallError("approval digest does not match the complete install-hook-start plan")
    if context.get("no_op"):
        return {"result": "already-active-no-op", "mutations": False, "boot_enabled": False,
                "readiness": "previously-verified-loopback-process-and-CMIP"}
    if installer.fs.stat(sender.DEST) is not None and not context.get("retry"):
        raise sender.InstallError("sender destination changed after review; no deployment mutation made")
    installed = False
    openpilot_root = _openpilot_root(installer, evidence)
    hook_was_absent = context["hook_plan"].get("state") == "absent"
    phase = "inactive-package-placement"
    try:
        installer.apply_install(context["stage"], context["stage_manifest_sha256"], evidence,
                                evidence_sha, version_code, context["install_plan_sha256"])
        installed = True
        phase = "private-enrollment-placement"
        if not context.get("retry"):
            for relative, data in sorted(context["supplied"].items()):
                installer.fs.write_new(f"{sender.DEST}/{relative}", data, 0o600,
                                       evidence["service_uid"], evidence["service_gid"])
        phase = "exact-capture-hook"
        if context["hook_plan"].get("operation") != "no-op":
            hook.apply(openpilot_root, "install", context["hook_plan_sha256"],
                       bundle_manifest_sha256=bundle_sha, target_evidence_sha256=evidence_sha)
        phase = "manual-service-start-and-readiness"
        _activation, activation_sha = installer.plan_activate(evidence, evidence_sha)
        if activation_sha != context["activation_plan_sha256"]:
            raise sender.InstallError("post-install activation plan changed after the combined review")
        result = installer.activate_service(evidence, evidence_sha, activation_sha)
        if result != "active-manual-only":
            raise sender.InstallError("sender did not reach the reviewed manual-only active state")
        return {"result": "active-manual-only", "readiness": "loopback-process-and-CMIP-only",
                "boot_enabled": False, "private_enrollment": "preserved-owner-only",
                "capture_hook": "installed" if hook_was_absent else "already-installed",
                "ui_process_restart_required": hook_was_absent,
                "ui_process_restarted": False, "media_frames_verified": False}
    except Exception as exc:
        try:
            rollback = _rollback_fresh_install(
                installer, evidence, evidence_sha, openpilot_root, bundle_sha,
                hook_was_absent, installed)
        except Exception as rollback_exc:
            rollback = [f"recovery-required:{type(rollback_exc).__name__}"]
        raise sender.InstallError(
            f"parked deployment failed during {phase}; rollback={','.join(rollback) or 'no mutation'}; "
            "private enrollment is retained") from exc


def _cli(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "run"))
    parser.add_argument("bundle_sha256")
    parser.add_argument("--target-evidence", type=Path, required=True)
    parser.add_argument("--target-evidence-sha256", required=True)
    parser.add_argument("--version-code", type=int, required=True)
    parser.add_argument("--enrollment-dir", type=Path, required=True,
                        help="owner-only directory containing private/{lan.json,cert.pem,key.pem}")
    parser.add_argument("--approve-plan-sha256")
    args = parser.parse_args(argv)
    mutating = args.action == "run"
    if sys.platform != "linux" or (mutating and os.geteuid() != 0):
        parser.error("target flow requires Linux; run requires root after explicit plan review")
    if mutating and not args.approve_plan_sha256:
        parser.error("run requires the exact reviewed combined plan digest")
    if Path("/data").is_symlink() or not Path("/data").is_dir():
        parser.error("required AGNOS /data directory is missing or unsafe")
    try:
        evidence, evidence_sha = sender._read_evidence_cli(
            args.target_evidence, args.target_evidence_sha256)
        sender.validate_runtime_identity(evidence)
        bundle_root = Path(__file__).resolve().parents[1]
        bundle_verifier.verify(bundle_root, args.bundle_sha256)
        with sender.SafeRoot(Path("/data"), expected_uid=0, expected_gid=0) as fs:
            boundary = sender.SystemdProjectBoundary(evidence["systemctl_path"], evidence["systemctl_sha256"],
                                                       Path(evidence["unit_directory"]))
            installer = sender.SenderInstaller(fs, boundary)
            if args.action == "plan":
                plan, digest, _ = plan_deploy(installer, bundle_root, args.bundle_sha256,
                                              evidence, evidence_sha, args.version_code,
                                              args.enrollment_dir)
                print(json.dumps({"plan": plan, "approval_sha256": digest}, sort_keys=True))
            else:
                result = run_deploy(installer, bundle_root, args.bundle_sha256,
                                    evidence, evidence_sha, args.version_code,
                                    args.enrollment_dir, args.approve_plan_sha256)
                print(json.dumps(result, sort_keys=True))
    except (sender.InstallError, OSError, ValueError) as exc:
        print(f"parked sender flow refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
