"""Run the packaged sender install/start path only against a temporary fake root."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch


def _canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _synthetic_evidence(uid, gid):
    return {
        "schema_version": 1, "synthetic": True, "agnos_release": "20.6",
        "architecture": "aarch64", "init_system": "systemd",
        "openpilot_root": "/data/openpilot",
        "zoompilot_commit": "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0",
        "service_account": "comma", "service_uid": uid, "service_gid": gid,
        "primary_group": "comma", "service_groups": ["comma"],
        "python_executable": "/usr/local/venv/bin/python", "python_version": "3.12.3",
        "python_imports": ["openpilot.cereal.messaging", "openpilot.cereal.visionipc", "msgq.visionipc"],
        "data_mount": {"path": "/data", "filesystem": "synthetic", "writable": True,
                       "atomic_rename": True},
        "unit_directory": "/run/systemd/system", "systemctl_path": "/usr/bin/systemctl",
        "systemctl_sha256": "0" * 64,
        "h264_encoder": {
            "name": "msm-v4l2-helper",
            "device_path": "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1",
            "driver": "msm_vidc_driver", "card": "msm_vidc_venc",
            "input_format": "NV12", "output_format": "H264",
            "requested_profile": "ConstrainedBaseline", "requested_entropy": "CAVLC",
            "available": True, "service_access": True, "max_sessions": 1,
        },
    }


def rehearse(bundle_root: Path, expected_bundle_sha256: str, version_code: int) -> dict:
    bundle_root = Path(bundle_root).resolve(strict=True)
    sys.path.insert(0, str(bundle_root))
    # The extracted bundle has an exact manifest: importing must not add .pyc files.
    sys.dont_write_bytecode = True
    from scripts import install_webrtc_sender as installer
    from scripts import parked_sender_flow as parked_flow
    from scripts import stage_webrtc_sender as stager
    from scripts import verify_webrtc_sender_bundle as verifier
    from scripts import capture_hook_transaction as hook_transaction
    from zoompilot import capture_hook
    from zoompilot import install_capture

    verified = verifier.verify(bundle_root, expected_bundle_sha256)
    stage = bundle_root / "payload" / stager.NAME
    stage_manifest_sha = stager.status(stage)["manifest_sha256"]
    uid, gid = os.geteuid(), os.getegid()
    evidence = _synthetic_evidence(uid, gid)
    evidence_sha = _sha(_canonical(evidence))
    lan_options = {"interface": "wlan0", "bind": "192.168.25.43",
                   "scope": "192.168.25.0/24"}
    # This remains an inert activation-boundary fixture, not real credentials.
    synthetic_enrollment = {
        "bind": "192.168.25.43:8769", "scope": "192.168.25.0/24",
        "interface": "wlan0", "certificate": "private/cert.pem",
        "private_key": "private/key.pem",
        "browser_viewer": False,
    }
    with tempfile.TemporaryDirectory(prefix="webrtc-bundle-fake-root-") as temporary:
        fake_root = Path(temporary).resolve()
        sentinel = fake_root / ".fake-root-sentinel"
        sentinel.write_text("synthetic-only\n", encoding="ascii")
        openpilot_root = fake_root / "openpilot"
        renderer = openpilot_root / install_capture.RENDERER_RELATIVE
        renderer.parent.mkdir(parents=True)
        settings = openpilot_root / install_capture.SETTINGS_RELATIVE
        settings.parent.mkdir(parents=True, exist_ok=True)
        pristine_renderer = ("import raylib_nb as rl\n"
                             "class Gui:\n  def draw(self):\n"
                             "        rl.end_drawing()\n").encode("utf-8")
        pristine_settings = ("from openpilot.common.params import Params\n"
                             "from openpilot.system.ui.lib.application import gui_app, FontWeight\n"
                             "self._scroller.add_widgets([\n"
                             "      developer_btn,\n    ])\n").encode("utf-8")
        renderer.write_bytes(pristine_renderer)
        settings.write_bytes(pristine_settings)
        synthetic_renderer_sha = install_capture.blob_sha(pristine_renderer)
        synthetic_settings_sha = install_capture.blob_sha(pristine_settings)
        hook_plan_bindings = {
            "display_root": "/data/openpilot",
            "bundle_manifest_sha256": expected_bundle_sha256,
            "target_evidence_sha256": evidence_sha,
        }
        with patch.object(install_capture, "UPSTREAM_BLOB", synthetic_renderer_sha), \
                patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB", synthetic_settings_sha):
            hook_plan, hook_plan_sha = hook_transaction.make_plan(
                openpilot_root, "install", **hook_plan_bindings)
            if hook_plan["operation"] != "install-exact-pinned-hook":
                raise ValueError("synthetic hook dry-run did not select the pinned install")
            with redirect_stdout(io.StringIO()):
                hook_result = hook_transaction.apply(
                    openpilot_root, "install", hook_plan_sha, **hook_plan_bindings)
            repeat_plan, repeat_sha = hook_transaction.make_plan(
                openpilot_root, "install", **hook_plan_bindings)
            if (hook_result != "installed" or repeat_plan["operation"] != "no-op"
                    or hook_transaction.apply(openpilot_root, "install", repeat_sha,
                                              **hook_plan_bindings) != "already-installed"):
                raise ValueError("pinned hook idempotence check failed")

        def check_synthetic_capture_hook(_target_path):
            # Exercise the exact installed-file/helper check, mapping the fixed
            # target path to this synthetic fixture. Only the renderer source hash
            # is substituted; production CLI never accepts synthetic evidence.
            with patch.object(install_capture, "UPSTREAM_BLOB", synthetic_renderer_sha), \
                    patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB", synthetic_settings_sha):
                return installer._installed_capture_hook_matches(openpilot_root)

        data = fake_root / "data"
        data.mkdir(mode=0o700)
        unowned = data / "unowned-existing-state"
        unowned.mkdir(mode=0o700)
        unowned_file = unowned / "sentinel"
        unowned_file.write_bytes(b"must remain unchanged")

        def new_app(root, boundary):
            fs = installer.SafeRoot(root)
            return fs, installer.SenderInstaller(
                fs, boundary, allow_synthetic=True,
                capture_hook_check=check_synthetic_capture_hook)

        success_boundary = installer.FakeServiceBoundary()
        fs, app = new_app(data, success_boundary)
        try:
            plan, install_sha, _ = app.plan_install(
                stage, stage_manifest_sha, evidence, evidence_sha, version_code)
            result = app.apply_install(stage, stage_manifest_sha, evidence, evidence_sha,
                                       version_code, install_sha)
            if result != "installed-inactive" or success_boundary.active or success_boundary.registered:
                raise ValueError("normal package install did not remain inactive")
            private = data / stager.NAME / "private"
            for name in ("cert.pem", "key.pem"):
                path = private / name
                path.write_bytes(b"test-only TLS placeholder")
                path.chmod(0o600)
            config = private / "lan.json"
            config.write_bytes(_canonical(synthetic_enrollment))
            config.chmod(0o600)
            activation_plan, activation_sha = app.plan_activate(evidence, evidence_sha)
            active_result = app.activate_service(evidence, evidence_sha, activation_sha)
            marker = private / "approved"
            capture_socket = capture_hook._load_managed_raw_ui_socket(marker)
            if (active_result != "active-manual-only" or not success_boundary.active
                    or success_boundary.boot_enabled
                    or capture_socket != "/data/5w-comma-mirror-webrtc/private/ui.sock"):
                raise ValueError("explicit fake activation did not bind the pinned UI socket")
            stop_plan, stop_sha = app.plan_deactivate(evidence, evidence_sha)
            app.deactivate_service(evidence, evidence_sha, stop_sha)
            if marker.exists() or success_boundary.registered or success_boundary.boot_enabled:
                raise ValueError("fake deactivation retained project activation state")
        finally:
            fs.close()

        failed_data = fake_root / "data-failed-start"
        failed_data.mkdir(mode=0o700)
        failed_unowned = failed_data / "unowned-existing-state"
        failed_unowned.mkdir(mode=0o700)
        failed_unowned_file = failed_unowned / "sentinel"
        failed_unowned_file.write_bytes(b"must remain unchanged")
        failed_boundary = installer.FakeServiceBoundary(fail_at="after-reload")
        fs, app = new_app(failed_data, failed_boundary)
        try:
            _, install_sha, _ = app.plan_install(
                stage, stage_manifest_sha, evidence, evidence_sha, version_code)
            app.apply_install(stage, stage_manifest_sha, evidence, evidence_sha,
                              version_code, install_sha)
            private = failed_data / stager.NAME / "private"
            for name in ("cert.pem", "key.pem"):
                path = private / name
                path.write_bytes(b"test-only TLS placeholder")
                path.chmod(0o600)
            config = private / "lan.json"
            config.write_bytes(_canonical(synthetic_enrollment))
            config.chmod(0o600)
            _, activation_sha = app.plan_activate(evidence, evidence_sha)
            try:
                app.activate_service(evidence, evidence_sha, activation_sha)
            except installer.InstallError:
                pass
            else:
                raise ValueError("simulated sender start failure unexpectedly passed")
            if ((private / "approved").exists() or failed_boundary.active or failed_boundary.registered
                    or failed_boundary.boot_enabled):
                raise ValueError("failed start did not roll back only the project unit and marker")
            if failed_unowned_file.read_bytes() != b"must remain unchanged":
                raise ValueError("unowned state changed during failed activation")
        finally:
            fs.close()

        if sentinel.read_text(encoding="ascii") != "synthetic-only\n":
            raise ValueError("fake-root sentinel changed")
        if unowned_file.read_bytes() != b"must remain unchanged":
            raise ValueError("unowned state changed during fake lifecycle")
        if not sentinel.is_file() or not fake_root.is_relative_to(Path(temporary).resolve()):
            raise ValueError("rehearsal escaped its fake root")
        with patch.object(install_capture, "UPSTREAM_BLOB", synthetic_renderer_sha), \
                patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB", synthetic_settings_sha):
            hook_remove_plan, hook_remove_sha = hook_transaction.make_plan(
                openpilot_root, "remove", **hook_plan_bindings)
            if hook_remove_plan["operation"] != "remove-exact-pinned-hook":
                raise ValueError("pinned hook rollback dry-run did not select exact removal")
            with redirect_stdout(io.StringIO()):
                hook_remove_result = hook_transaction.apply(
                    openpilot_root, "remove", hook_remove_sha, **hook_plan_bindings)
            if (hook_remove_result != "absent" or renderer.read_bytes() != pristine_renderer
                    or settings.read_bytes() != pristine_settings):
                raise ValueError("pinned hook rollback did not restore the exact source fixture")

        def fresh_renderer(root):
            root.mkdir(parents=True, exist_ok=True)
            path = root / install_capture.RENDERER_RELATIVE
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(pristine_renderer)
            settings_path = root / install_capture.SETTINGS_RELATIVE
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_bytes(pristine_settings)
            return path

        def new_flow_app(root, boundary, hook_root):
            fs = installer.SafeRoot(root)

            def capture_check(_ignored_target_path):
                with patch.object(install_capture, "UPSTREAM_BLOB", synthetic_renderer_sha), \
                        patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB", synthetic_settings_sha):
                    return installer._installed_capture_hook_matches(hook_root)

            return fs, installer.SenderInstaller(
                fs, boundary, allow_synthetic=True, capture_hook_check=capture_check)

        def enrollment_fixture(root):
            root.mkdir(parents=True, mode=0o700, exist_ok=True)
            private_input = root / "private-enrollment"
            parked_flow.create_initial_enrollment(
                private_input, **lan_options, service_uid=uid, service_gid=gid)
            return private_input

        parked_data = fake_root / "parked-data"
        parked_data.mkdir(mode=0o700)
        parked_renderer_root = parked_data / "openpilot"
        parked_renderer = fresh_renderer(parked_renderer_root)
        parked_enrollment = fake_root / "private-enrollment"
        parked_boundary = installer.FakeServiceBoundary()
        parked_fs, parked_app = new_flow_app(parked_data, parked_boundary, parked_renderer_root)
        try:
            with patch.object(install_capture, "UPSTREAM_BLOB", synthetic_renderer_sha), \
                    patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB", synthetic_settings_sha), \
                    redirect_stdout(io.StringIO()):
                try:
                    parked_flow.run_deploy(
                        parked_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                        version_code, parked_enrollment, "0" * 64, **lan_options)
                except installer.InstallError:
                    pass
                else:
                    raise ValueError("run accepted a missing enrollment and unapproved plan")
                if parked_enrollment.exists():
                    raise ValueError("run created enrollment before plan approval")
                parked_plan, parked_sha, _ = parked_flow.plan_deploy(
                    parked_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                    version_code, parked_enrollment, **lan_options)
                if parked_plan["operation"] != "fresh-parked-install-start" or parked_plan["boot_enable"]:
                    raise ValueError("combined parked flow did not produce a manual-only fresh install plan")
                parked_result = parked_flow.run_deploy(
                    parked_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                    version_code, parked_enrollment, parked_sha, **lan_options)
                repeated_plan, repeated_sha, _ = parked_flow.plan_deploy(
                    parked_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                    version_code, parked_enrollment, **lan_options)
                repeated_result = parked_flow.run_deploy(
                    parked_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                    version_code, parked_enrollment, repeated_sha, **lan_options)
            if (parked_result["result"] != "active-manual-only"
                    or parked_result["readiness"] != "loopback-process-and-CMIP-only"
                    or not parked_result["ui_process_restart_required"]
                    or parked_result["media_frames_verified"]
                    or repeated_plan["operation"] != "already-active-no-op"
                    or repeated_result["result"] != "already-active-no-op"
                    or parked_boundary.mutations != 1
                    or "enable" in parked_boundary.events
                    or parked_app.service_status(evidence, evidence_sha)["service"] != "active"):
                raise ValueError("combined parked install/start or repeat behavior differed from the contract")
            if not parked_renderer.read_bytes().count(install_capture.CALL.encode()):
                raise ValueError("combined parked flow did not install its exact renderer hook")
            if not (parked_data / stager.NAME / "private/lan.json").is_file():
                raise ValueError("combined parked flow did not retain the private enrollment")
        finally:
            parked_fs.close()

        # Exercise the supported two-phase route: collector-shaped placement
        # facts may install files inactive, then only complete reviewed evidence
        # can authorize the later hook/enrollment/service transaction.
        placement_data = fake_root / "placement-phase-data"
        placement_data.mkdir(mode=0o700)
        placement_renderer_root = placement_data / "openpilot"
        placement_renderer = fresh_renderer(placement_renderer_root)
        placement_boundary = installer.FakeServiceBoundary()
        placement_fs, placement_app = new_flow_app(
            placement_data, placement_boundary, placement_renderer_root)
        placement_evidence = {
            "schema_version": 2, "evidence_scope": "inactive-placement-only", "synthetic": True,
            "agnos_release": "20.6", "agnos_release_source": "operator-reviewed target identification",
            "architecture": "aarch64", "init_system": "systemd", "openpilot_root": "/data/openpilot",
            "zoompilot_commit": "62258a0d7ca1cbcf2267013bf2f77319fddb3ba0",
            "service_account": "comma", "service_uid": uid, "service_gid": gid,
            "primary_group": evidence["primary_group"], "unit_directory": "/run/systemd/system",
            "systemctl_path": "/usr/bin/systemctl", "systemctl_sha256": "0" * 64,
            "video_capability": "unknown",
        }
        placement_sha = _sha(_canonical(placement_evidence))
        placement_version = version_code + 10
        try:
            placement_plan, placement_plan_sha, _ = placement_app.plan_install(
                stage, stage_manifest_sha, placement_evidence, placement_sha, placement_version)
            if (placement_plan["activation"] != "inactive"
                    or placement_plan["unit_registration"] != "none"):
                raise ValueError("partial placement evidence authorized activation")
            placement_app.apply_install(stage, stage_manifest_sha, placement_evidence,
                                        placement_sha, placement_version, placement_plan_sha)
            full_enrollment = enrollment_fixture(fake_root / "placement-phase-enrollment")
            with patch.object(install_capture, "UPSTREAM_BLOB", synthetic_renderer_sha), \
                    patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB", synthetic_settings_sha), \
                    redirect_stdout(io.StringIO()):
                full_plan, full_plan_sha, full_context = parked_flow.plan_deploy(
                    placement_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                    placement_version, full_enrollment, **lan_options)
                if (full_plan["operation"] != "complete-inactive-placement-after-full-evidence"
                        or not full_context["activation_only"]):
                    raise ValueError("full evidence did not select the separated activation transaction")
                full_result = parked_flow.run_deploy(
                    placement_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                    placement_version, full_enrollment, full_plan_sha, **lan_options)
            if (full_result["result"] != "active-manual-only"
                    or full_result["media_frames_verified"]
                    or not placement_boundary.active or placement_boundary.boot_enabled
                    or placement_app.service_status(evidence, evidence_sha)["service"] != "active"):
                raise ValueError("full-evidence activation of inactive placement failed")
        finally:
            placement_fs.close()

        failed_flow_data = fake_root / "failed-flow-data"
        failed_flow_data.mkdir(mode=0o700)
        failed_renderer_root = failed_flow_data / "openpilot"
        failed_renderer = fresh_renderer(failed_renderer_root)
        failed_enrollment = enrollment_fixture(fake_root / "failed-enrollment-root")
        failed_flow_boundary = installer.FakeServiceBoundary(fail_at="readiness")
        failed_flow_fs, failed_flow_app = new_flow_app(
            failed_flow_data, failed_flow_boundary, failed_renderer_root)
        try:
            with patch.object(install_capture, "UPSTREAM_BLOB", synthetic_renderer_sha), \
                    patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB", synthetic_settings_sha), \
                    redirect_stdout(io.StringIO()):
                _flow_plan, flow_approval, _ = parked_flow.plan_deploy(
                    failed_flow_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                    version_code + 1, failed_enrollment, **lan_options)
                try:
                    parked_flow.run_deploy(
                        failed_flow_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                        version_code + 1, failed_enrollment, flow_approval, **lan_options)
                except installer.InstallError as exc:
                    if "private enrollment is retained" not in str(exc):
                        raise
                else:
                    raise ValueError("synthetic readiness failure unexpectedly passed")
            failed_status = failed_flow_app.service_status(evidence, evidence_sha)
            retained_private = failed_flow_data / stager.NAME / "private"
            if (failed_flow_boundary.registered or failed_flow_boundary.active
                    or failed_status["installed"] or failed_status["service"] != "absent"
                    or not (retained_private / "lan.json").is_file()
                    or any((retained_private / name).stat().st_mode & 0o077
                           for name in ("lan.json", "cert.pem", "key.pem"))
                    or failed_renderer.read_bytes() != pristine_renderer):
                raise ValueError("combined parked readiness failure did not roll back service, hook, and payload")
            enrollment_config_path = failed_enrollment / "private" / "lan.json"
            original_enrollment_config = enrollment_config_path.read_bytes()
            altered = json.loads(original_enrollment_config)
            # Old static LAN secrets are no longer a valid configuration field.
            altered["token"] = "forbidden-static-credential"
            enrollment_config_path.write_bytes(_canonical(altered))
            try:
                with patch.object(install_capture, "UPSTREAM_BLOB", synthetic_renderer_sha), \
                        patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB", synthetic_settings_sha):
                    try:
                        parked_flow.plan_deploy(
                            failed_flow_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                            version_code + 1, failed_enrollment, **lan_options)
                    except installer.InstallError as exc:
                        if not any(message in str(exc) for message in (
                                "existing sender install differs",
                                "viewer enrollment export does not match",
                                "private LAN enrollment config has unexpected fields")):
                            raise
                    else:
                        raise ValueError("retry plan accepted an obsolete static-token config field")
            finally:
                enrollment_config_path.write_bytes(original_enrollment_config)
                enrollment_config_path.chmod(0o600)
            with patch.object(install_capture, "UPSTREAM_BLOB", synthetic_renderer_sha), \
                    patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB", synthetic_settings_sha):
                retry_plan, retry_sha, _ = parked_flow.plan_deploy(
                    failed_flow_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                    version_code + 1, failed_enrollment, **lan_options)
            if (retry_plan["operation"] != "retry-exact-rolled-back-first-install"
                    or retry_plan["private_enrollment_copied"]):
                raise ValueError("readiness rollback did not produce an exact enrollment-preserving retry plan")
            failed_flow_boundary.fail_at = None
            with patch.object(install_capture, "UPSTREAM_BLOB", synthetic_renderer_sha), \
                    patch.object(install_capture, "SETTINGS_UPSTREAM_BLOB", synthetic_settings_sha), \
                    redirect_stdout(io.StringIO()):
                retry_result = parked_flow.run_deploy(
                    failed_flow_app, bundle_root, expected_bundle_sha256, evidence, evidence_sha,
                    version_code + 1, failed_enrollment, retry_sha, **lan_options)
            if (retry_result["result"] != "active-manual-only"
                    or retry_result["private_enrollment"] != "preserved-owner-only"
                    or not failed_flow_app.service_status(evidence, evidence_sha)["installed"]
                    or not failed_flow_boundary.active or failed_flow_boundary.boot_enabled):
                raise ValueError("exact approved retry did not resume after a rolled-back readiness failure")
        finally:
            failed_flow_fs.close()

    return {
        "mode": "offline-fake-root-only", "classification": "synthetic-never-release-evidence",
        "bundle_manifest_sha256": expected_bundle_sha256,
        "stage_manifest_sha256": verified["stage_manifest_sha256"],
        "inactive_install": "pass", "explicit_activation": "pass",
        "fixed_ui_socket": "pass", "start_failure_rollback": "pass",
        "pinned_hook_plan_install_idempotence_rollback": "pass",
        "parked_install_run": "pass", "parked_repeat_noop": "pass",
        "placement_evidence_to_full_parked_run": "pass",
        "parked_start_failure_rollback": "pass",
        "unowned_state_preserved": "pass", "system_manager_invocations": 0,
        "boot_enable": False, "hardware_acceptance": "not-run", "release_eligible": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-root", type=Path, required=True)
    parser.add_argument("--expected-bundle-manifest-sha256", required=True)
    parser.add_argument("--version-code", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(rehearse(args.bundle_root, args.expected_bundle_manifest_sha256,
                                  args.version_code), sort_keys=True))
    except (OSError, ValueError) as exc:
        print(f"sender bundle rehearsal failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
