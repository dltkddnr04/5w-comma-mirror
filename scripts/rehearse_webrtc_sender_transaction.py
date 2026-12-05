"""Rehearse sender transactions in a new temporary fake root. No target path is accepted."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from unittest import mock

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import stage_webrtc_sender as sender
from scripts.static_compatibility_evidence import evaluate as evaluate_static_compatibility


SENTINEL = "5W_COMMA_MIRROR_FAKE_ROOT_V2\n"
STATE_REL = Path("var/lib") / sender.NAME / "install-state.json"
UNIT_REL = Path("etc/systemd/system") / f"{sender.NAME}.service"
ACTIVE_REL = Path("data") / sender.NAME
CLASSIFICATION = "synthetic-fake-root-only"
DIGEST = re.compile(r"[0-9a-f]{64}\Z")


class SimulatedPowerLoss(Exception):
    """Leave a prepared transaction for explicit offline recovery."""


class FakeServiceManager:
    """Simulated in-memory registration, stop, and readiness behavior."""

    def __init__(self):
        self.state = "absent"
        self.calls = []
        self.fail_at = None

    def apply(self, action):
        self.calls.append(action)
        if action == self.fail_at:
            raise ValueError(f"simulated manager {action} failure")
        transitions = {
            "stop": ("ready", "registered"),
            "register": ("absent", "registered"),
            "start": ("registered", "ready"),
            "remove": ("registered", "absent"),
            "readiness": ("ready", "ready"),
        }
        previous, updated = transitions[action]
        if self.state != previous:
            raise ValueError("fake manager state does not match planned transition")
        self.state = updated

    def restore(self, state):
        if state not in ("absent", "ready"):
            raise ValueError("invalid previous fake manager state")
        self.calls.append("restore")
        self.state = state


class FakeRoot:
    """A context-owned workspace that cannot be pointed at an external root."""

    def __init__(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="comma-sender-rehearsal-")
        self.home = Path(self.temporary.name).resolve()
        self.guard = self.home / ".fake-root-sentinel"
        self.guard.write_text(SENTINEL, encoding="ascii")
        self.target = self.home / "target-root"
        self.target.mkdir(mode=0o700)
        self.transactions = self.home / "transaction"
        self.previous = self.home / "rollback-snapshot"
        self.retained_private = self.home / "retained-synthetic-private"
        self.manager = FakeServiceManager()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.temporary.cleanup()


def _paths(fake):
    if (type(fake) is not FakeRoot or fake.home != Path(fake.temporary.name).resolve()
            or fake.guard != fake.home / ".fake-root-sentinel" or fake.guard.is_symlink()
            or fake.guard.read_text(encoding="ascii") != SENTINEL or fake.target != fake.home / "target-root"
            or fake.target.is_symlink() or not fake.target.is_dir()
            or fake.transactions != fake.home / "transaction"
            or fake.previous != fake.home / "rollback-snapshot"
            or fake.retained_private != fake.home / "retained-synthetic-private"):
        raise ValueError("refusing operation outside this sentinel-initialized fake root")
    targets = tuple(fake.target / name for name in (ACTIVE_REL, UNIT_REL, STATE_REL))
    for target in (*targets, fake.transactions, fake.previous, fake.retained_private):
        if target == fake.home or not target.is_relative_to(fake.home):
            raise ValueError("fake-root path escaped the temporary workspace")
        for path in (target, *target.parents):
            if path == fake.home:
                break
            if path.is_symlink():
                raise ValueError("symlink in managed fake-root path")
    return targets


def _hash(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("expected a regular file in rehearsal")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _json(data):
    return (json.dumps(data, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _digest(data):
    return hashlib.sha256(_json(data)).hexdigest()


def _read_json(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 * 1024:
        raise ValueError("rehearsal manifest or journal is missing or unsafe")
    return json.loads(path.read_text(encoding="utf-8"))


def _atomic_write(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def synthetic_environment():
    comma = {
        "agnos_release": "fixture", "architecture": "aarch64", "init_system": "systemd",
        "service_account": "comma", "openpilot_root": "/data/openpilot",
        "python_executable": "/usr/local/venv/bin/python", "encoder_backend": "msm-v4l2-helper",
        "encoder_device_path": "/dev/v4l/by-path/platform-aa00000.qcom_vidc-video-index1",
        "encoder_driver": "msm_vidc_driver", "encoder_card": "msm_vidc_venc",
        "encoder_input_format": "NV12", "encoder_output_format": "H264",
        "encoder_requested_profile": "ConstrainedBaseline", "encoder_requested_entropy": "CAVLC",
        "encoder_available": True, "encoder_service_access": True,
        "encoder_max_sessions": 1,
    }
    return {
        "schema_version": 1, "synthetic": True,
        "expected": {"gen5w": {"android_api_min": 19, "abi_candidates": ["armeabi-v7a", "x86"]},
                     "comma4": dict(comma)},
        "observed": {"gen5w": {"android_api": 19, "abi": "x86"}, "comma4": dict(comma)},
    }


def _preflight_environment(environment):
    reference = synthetic_environment()
    result = evaluate_static_compatibility(environment)
    if (environment["expected"] != reference["expected"] or environment["synthetic"] is not True
            or result["result"] != "synthetic-only" or result["release_grade"]):
        raise ValueError("required synthetic platform prerequisites are missing or incompatible")
    return _digest(environment)


def _managed_files(root, *, empty_private=False):
    # Check members' types before status() reads the marker and unit.
    for relative in (*sender.SOURCES, sender.MARKER, "bin/mirror-integration",
                     sender.ENCODER_PATH, UNIT_REL.name):
        path = root / relative
        if any(parent.is_symlink() for parent in (root, path.parent, path)) or not path.is_file():
            raise ValueError("stage contains an unsafe or missing project file")
    status = sender.status(root)
    private = root / "private"
    if stat.S_IMODE(private.stat().st_mode) != 0o700:
        raise ValueError("stage private directory must have mode 0700")
    if empty_private and not status["private_directory_empty"]:
        raise ValueError("candidate stage must have an empty private directory")
    if any((private / name).exists() for name in ("approved", "lan.json")):
        raise ValueError("rehearsal never accepts activation configuration")
    files = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink() or (not path.is_dir() and not path.is_file()):
            raise ValueError("stage contains an unsupported filesystem object")
        if relative.startswith("private/"):
            continue
        mode = stat.S_IMODE(path.stat().st_mode)
        if path.is_dir():
            if mode & 0o7022:
                raise ValueError("unsafe staged directory permissions")
        else:
            expected_mode = 0o755 if relative in {"bin/mirror-integration", sender.ENCODER_PATH} else 0o644
            if mode != expected_mode:
                raise ValueError("unexpected staged file permissions")
        files[relative] = {"mode": mode, "sha256": None if path.is_dir() else _hash(path)}
    return files


def _manifest(payload, unit, version):
    if type(version) is not int or version < 1:
        raise ValueError("invalid rehearsal version")
    files = _managed_files(payload)
    unit_digest = _hash(unit)
    if unit_digest != files[UNIT_REL.name]["sha256"] or stat.S_IMODE(unit.stat().st_mode) != 0o644:
        raise ValueError("registered unit differs from the verified payload")
    return {"schema": 2, "classification": CLASSIFICATION, "version_code": version,
            "payload_files": files, "unit_sha256": unit_digest}


def _verify(payload, unit, manifest_path):
    observed = _read_json(manifest_path)
    if stat.S_IMODE(manifest_path.stat().st_mode) != 0o600:
        raise ValueError("unsafe ownership manifest permissions")
    if not isinstance(observed, dict) or observed != _manifest(payload, unit, observed.get("version_code")):
        raise ValueError("current files do not match the exact ownership manifest")
    return observed


def _active_state(fake):
    payload, unit, manifest = _paths(fake)
    present = tuple(path.exists() for path in (payload, unit, manifest))
    if not any(present):
        if fake.manager.state != "absent":
            raise ValueError("unowned service registration in fake root")
        return None
    if not all(present) or fake.manager.state != "ready":
        raise ValueError("refusing unowned or incomplete payload, unit, or manifest")
    return _verify(payload, unit, manifest)


def prepare(fake, operation, environment, *, candidate=None, version=None, binary_sha256=None):
    """Return the exact plan and approval digest; this function changes no files."""
    _, _, manifest = _paths(fake)
    if fake.transactions.exists():
        raise ValueError("recover pending transaction before considering another plan")
    previous = _active_state(fake)
    plan = {"operation": operation, "environment_sha256": _preflight_environment(environment),
            "current_manifest_sha256": _hash(manifest) if previous else None,
            "candidate": None, "version_code": version, "binary_sha256": binary_sha256}
    if operation in ("install", "rollback"):
        if candidate is None or not (candidate.parent == fake.home or candidate == fake.previous / "payload"):
            raise ValueError("candidate must already be staged inside this fake workspace")
        files = _managed_files(candidate, empty_private=True)
        if (type(version) is not int or version < 1 or not isinstance(binary_sha256, str)
                or not DIGEST.fullmatch(binary_sha256)
                or files["bin/mirror-integration"]["sha256"] != binary_sha256):
            raise ValueError("candidate version or approved binary digest differs")
        plan["candidate"] = files
        if operation == "rollback":
            if candidate != fake.previous / "payload":
                raise ValueError("rollback must use the retained snapshot")
            snapshot = _verify(candidate, fake.previous / "unit", fake.previous / "state")
            plan["rollback_manifest_sha256"] = _hash(fake.previous / "state")
            if (previous is None or snapshot["version_code"] != version or version >= previous["version_code"]):
                raise ValueError("rollback requires the exact retained older package")
        elif previous and version <= previous["version_code"]:
            if version != previous["version_code"] or files != previous["payload_files"]:
                raise ValueError("update must advance the installed version")
            plan["operation"] = "no-op"
    elif operation == "remove":
        if candidate is not None or (previous and fake.retained_private.exists()):
            raise ValueError("unexpected candidate or retention directory for removal")
        if not previous:
            plan["operation"] = "no-op"
    else:
        raise ValueError("unsupported rehearsal operation")
    return plan, _digest(plan)


def _copy_snapshot(payload, unit, manifest, target, *, keep_private=True):
    target.mkdir(mode=0o700)
    shutil.copytree(payload, target / "payload",
                    ignore=None if keep_private else shutil.ignore_patterns("private"))
    if not keep_private:
        (target / "payload/private").mkdir(mode=0o700)
    shutil.copy2(unit, target / "unit")
    shutil.copy2(manifest, target / "state")
    return _verify(target / "payload", target / "unit", target / "state")


def _private_fingerprint(root):
    private = root / "private"
    records = {}
    for item in private.rglob("*"):
        mode = stat.S_IMODE(item.lstat().st_mode)
        if item.is_symlink() or (not item.is_file() and not item.is_dir()):
            raise ValueError("unsupported private fixture object")
        records[item.relative_to(private).as_posix()] = (mode, _hash(item) if item.is_file() else None)
    return _digest(records)


def _journal(transaction, journal):
    _atomic_write(transaction / "journal.json", _json(journal))


def _interrupt(boundary, wanted):
    if boundary == wanted:
        raise SimulatedPowerLoss(f"interrupted at {boundary}")


def _finish(fake, journal):
    transaction = fake.transactions
    operation = journal["operation"]
    if operation == "remove":
        if not fake.retained_private.exists():
            private = transaction / "retired/private"
            if private.is_symlink() or not private.is_dir():
                raise ValueError("removed payload lacks its managed private directory")
            os.replace(private, fake.retained_private)
    elif operation == "install" and journal["previous_manifest"] is not None:
        snapshot = transaction / "rollback-candidate"
        if snapshot.exists():
            _verify(snapshot / "payload", snapshot / "unit", snapshot / "state")
            old = transaction / "old-rollback"
            if fake.previous.exists():
                os.replace(fake.previous, old)
            os.replace(snapshot, fake.previous)
    shutil.rmtree(transaction)


def apply(fake, operation, environment, *, approval, interrupt_at=None, **arguments):
    plan, digest = prepare(fake, operation, environment, **arguments)
    if approval != digest:
        raise ValueError("approval does not bind the exact current manifest, candidate and prerequisites")
    if plan["operation"] == "no-op":
        return "no-op"
    active, unit, manifest = _paths(fake)
    transaction = fake.transactions
    transaction.mkdir(mode=0o700)
    had_previous = plan["current_manifest_sha256"] is not None
    journal = {"schema": 2, "phase": "prepared", "operation": operation,
               "approval": digest, "previous_manifest": plan["current_manifest_sha256"],
               "prepared_payload": None, "prepared_manifest": None,
               "private_fingerprint": _digest({})}
    try:
        if had_previous:
            _copy_snapshot(active, unit, manifest, transaction / "backup")
            if operation == "install":
                _copy_snapshot(active, unit, manifest, transaction / "rollback-candidate", keep_private=False)
        candidate = transaction / "candidate"
        if operation != "remove":
            shutil.copytree(arguments["candidate"], candidate)
            if _managed_files(candidate, empty_private=True) != plan["candidate"]:
                raise ValueError("candidate changed during staging")
            if had_previous:
                candidate.joinpath("private").rmdir()
                shutil.copytree(active / "private", candidate / "private")
            if _managed_files(candidate) != plan["candidate"]:
                raise ValueError("prepared payload no longer matches approval")
            journal["prepared_payload"] = _digest(plan["candidate"])
            journal["prepared_manifest"] = _digest(_manifest(
                candidate, candidate / UNIT_REL.name, plan["version_code"]))
        if had_previous:
            journal["private_fingerprint"] = _private_fingerprint(active)
            if journal["private_fingerprint"] != _private_fingerprint(transaction / "backup/payload"):
                raise ValueError("private fixture changed while preparing the recovery snapshot")
        # Revalidate the approved state after all copies and before activation.
        current = _active_state(fake)
        if ((_hash(manifest) if current else None) != plan["current_manifest_sha256"]
                or _preflight_environment(environment) != plan["environment_sha256"]):
            raise ValueError("current manifest or prerequisites changed during prepare")
        _journal(transaction, journal)
    except Exception:
        shutil.rmtree(transaction)
        raise

    try:
        _interrupt("after_prepare", interrupt_at)
        if had_previous:
            fake.manager.apply("stop")
            fake.manager.apply("remove")
            os.replace(active, transaction / "retired")
        _interrupt("after_old_move", interrupt_at)
        if operation == "remove":
            unit.unlink()
            manifest.unlink()
            _interrupt("after_removal", interrupt_at)
        else:
            active.parent.mkdir(parents=True, exist_ok=True)
            os.replace(candidate, active)
            _interrupt("after_payload_swap", interrupt_at)
            _atomic_write(unit, (active / UNIT_REL.name).read_bytes(), 0o644)
            fake.manager.apply("register")
            _interrupt("after_unit_swap", interrupt_at)
            _atomic_write(manifest, _json(_manifest(active, unit, plan["version_code"])))
            _interrupt("after_manifest", interrupt_at)
            fake.manager.apply("start")
            fake.manager.apply("readiness")
        verified = _active_state(fake)
        if (operation == "remove" and verified is not None
                or operation != "remove" and (verified is None or verified["payload_files"] != plan["candidate"])):
            raise ValueError("activated state does not match approved operation")
        if (verified is not None and _hash(manifest) != journal["prepared_manifest"]):
            raise ValueError("written manifest differs from the verified preparation")
        journal["phase"] = "committed"
        _journal(transaction, journal)
        _interrupt("after_commit", interrupt_at)
    except SimulatedPowerLoss:
        raise
    except Exception:
        recover(fake)
        raise
    _finish(fake, journal)
    return "committed"


def recover(fake):
    active, unit, manifest = _paths(fake)
    transaction = fake.transactions
    if not transaction.exists():
        return "no-pending-transaction"
    record = _read_json(transaction / "journal.json")
    if (not isinstance(record, dict)
            or set(record) != {"schema", "phase", "operation", "approval", "previous_manifest",
                               "prepared_payload", "prepared_manifest", "private_fingerprint"}
            or record["schema"] != 2 or record["phase"] not in ("prepared", "committed")
            or record["operation"] not in ("install", "rollback", "remove")
            or not isinstance(record["approval"], str) or not DIGEST.fullmatch(record["approval"])):
        raise ValueError("invalid recovery journal")
    for field in ("previous_manifest", "prepared_manifest", "prepared_payload", "private_fingerprint"):
        value = record[field]
        if value is not None and (not isinstance(value, str) or not DIGEST.fullmatch(value)):
            raise ValueError("invalid recovery digest")
    if (record["private_fingerprint"] is None or
            (record["operation"] == "remove") != (record["prepared_manifest"] is None) or
            (record["prepared_manifest"] is None) != (record["prepared_payload"] is None)):
        raise ValueError("invalid recovery operation metadata")
    if record["phase"] == "committed":
        current = _active_state(fake)
        if (_hash(manifest) if current else None) != record["prepared_manifest"]:
            raise ValueError("committed manifest differs from the journal")
        _finish(fake, record)
        return "finalized-committed-state"
    prior = record["previous_manifest"]
    backup = transaction / "backup"
    old_payload = None
    if prior is not None:
        if backup.is_symlink() or _hash(backup / "state") != prior:
            raise ValueError("recovery backup differs from the approved prior manifest")
        snapshot = _verify(backup / "payload", backup / "unit", backup / "state")
        old_payload = _digest(snapshot["payload_files"])
        if _private_fingerprint(backup / "payload") != record["private_fingerprint"]:
            raise ValueError("private fixture backup changed before recovery")
    if active.exists() and (_digest(_managed_files(active)) not in (old_payload, record["prepared_payload"])
                            or _private_fingerprint(active) != record["private_fingerprint"]):
        raise ValueError("recovery will not overwrite unknown payload or private changes")
    if manifest.exists() and _hash(manifest) not in (prior, record["prepared_manifest"]):
        raise ValueError("recovery will not overwrite an unknown manifest")
    if unit.exists() and _hash(unit) != hashlib.sha256(sender.UNIT.encode()).hexdigest():
        raise ValueError("recovery will not overwrite an unknown registered unit")
    if prior is not None:
        restored = transaction / "restore"
        if restored.exists():
            shutil.rmtree(restored)
        shutil.copytree(backup / "payload", restored)
        if active.exists():
            shutil.rmtree(active)
        os.replace(restored, active)
        _atomic_write(unit, (backup / "unit").read_bytes(), 0o644)
        _atomic_write(manifest, (backup / "state").read_bytes())
    else:
        if active.exists():
            shutil.rmtree(active)
        unit.unlink(missing_ok=True)
        manifest.unlink(missing_ok=True)
    fake.manager.restore("ready" if prior is not None else "absent")
    _active_state(fake)
    shutil.rmtree(transaction)
    return "restored-prior-managed-state"


def _stage_fixture(fake, index):
    binary = fake.home / f"fixture-{index}"
    binary.write_bytes(f"SYNTHETIC-NONEXECUTABLE-SENDER-{index}".encode())
    encoder = fake.home / f"fixture-encoder-{index}"
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    header[16:18] = (3).to_bytes(2, "little")
    header[18:20] = (183).to_bytes(2, "little")
    header[20:24] = (1).to_bytes(4, "little")
    encoder.write_bytes(bytes(header) + f"SYNTHETIC-ENCODER-{index}".encode())
    stage = fake.home / f"staged-{index}"
    with mock.patch.object(sender, "validate_binary", return_value=None):
        sender.stage(stage, binary, encoder)
    return {"candidate": stage, "version": index, "binary_sha256": _hash(binary)}


def _stage_reviewed_binary(fake, binary, expected, encoder_binary, expected_encoder):
    if (not isinstance(expected, str) or not DIGEST.fullmatch(expected)
            or binary.is_symlink() or not binary.is_file()
            or not 0 < binary.stat().st_size <= 64 * 1024 * 1024 or _hash(binary) != expected):
        raise ValueError("reviewed candidate binary digest mismatch")
    if (not isinstance(expected_encoder, str) or not DIGEST.fullmatch(expected_encoder)
            or encoder_binary is None or encoder_binary.is_symlink() or not encoder_binary.is_file()
            or _hash(encoder_binary) != expected_encoder):
        raise ValueError("reviewed native encoder binary and its independent digest are required")
    stage = fake.home / "staged-artifact"
    sender.stage(stage, binary, encoder_binary)
    if _hash(stage / "bin/mirror-integration") != expected:
        raise ValueError("reviewed candidate changed during staging")
    return {"candidate": stage, "version": 13, "binary_sha256": expected}


def _stage_reviewed_tree(fake, candidate_stage, expected_manifest, version):
    if (not isinstance(expected_manifest, str) or not DIGEST.fullmatch(expected_manifest)
            or type(version) is not int or version < 1
            or candidate_stage.is_symlink() or not candidate_stage.is_dir()):
        raise ValueError("reviewed staged tree, independent manifest digest, and version are required")
    result = sender.status(candidate_stage)
    if result["manifest_sha256"] != expected_manifest:
        raise ValueError("reviewed staged manifest digest mismatch")
    if not result["private_directory_empty"] or result["activation_default"] is not False:
        raise ValueError("candidate stage must be inactive and contain no operator configuration")
    binary = candidate_stage / "bin/mirror-integration"
    sender.validate_binary(binary)
    stage = fake.home / "reviewed-staged-tree"
    shutil.copytree(candidate_stage, stage)
    copied = sender.status(stage)
    if (copied["manifest_sha256"] != expected_manifest
            or copied["binary_sha256"] != result["binary_sha256"]
            or not copied["private_directory_empty"]):
        raise ValueError("reviewed staged tree changed while entering the fake root")
    if _managed_files(stage, empty_private=True) != _managed_files(candidate_stage, empty_private=True):
        raise ValueError("reviewed staged inventory changed while entering the fake root")
    return {"candidate": stage, "version": version, "binary_sha256": result["binary_sha256"],
            "stage_manifest_sha256": expected_manifest}


def rehearse(binary=None, expected=None, candidate_stage=None, expected_stage_manifest=None,
             version=None, encoder_binary=None, expected_encoder=None):
    with FakeRoot() as fake:
        if binary is not None and candidate_stage is not None:
            raise ValueError("choose either a reviewed binary or a reviewed staged tree")
        if (binary is None) != (expected is None):
            raise ValueError("reviewed candidate and its independently supplied digest are both required")
        if binary is not None and ((encoder_binary is None) != (expected_encoder is None)):
            raise ValueError("native encoder candidate and its independently supplied digest are both required")
        if binary is None and (encoder_binary is not None or expected_encoder is not None):
            raise ValueError("native encoder is accepted only with a reviewed sender binary")
        if (candidate_stage is None) != (expected_stage_manifest is None):
            raise ValueError("reviewed stage and its independently supplied manifest digest are both required")
        if candidate_stage is not None and version is None:
            raise ValueError("reviewed staged tree requires an externally supplied version code")
        if candidate_stage is None and version is not None:
            raise ValueError("version code is accepted only with a reviewed staged tree")
        artifact = (_stage_reviewed_binary(fake, binary, expected, encoder_binary, expected_encoder) if binary is not None else
                    _stage_reviewed_tree(fake, candidate_stage, expected_stage_manifest, version)
                    if candidate_stage is not None else None)
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("fake installation cannot run subprocesses")), \
                mock.patch.object(subprocess, "Popen", side_effect=AssertionError("fake installation cannot launch processes")):
            environment = synthetic_environment()

            def approved(operation, *, interrupt_at=None, **args):
                transaction_args = {key: value for key, value in args.items()
                                    if key in ("candidate", "version", "binary_sha256")}
                _, approval = prepare(fake, operation, environment, **transaction_args)
                return apply(fake, operation, environment, approval=approval,
                             interrupt_at=interrupt_at, **transaction_args)

            old = _stage_fixture(fake, 12)
            accepted = artifact if artifact is not None else _stage_fixture(fake, 13)
            unrelated = {fake.target / "data/openpilot/user.ini": b"user-owned",
                         fake.target / "etc/systemd/system/unrelated.service": b"separate service"}
            for path, content in unrelated.items():
                _atomic_write(path, content)
            approved("install", **old)
            active, _, manifest = _paths(fake)
            private = active / "private/operator-placeholder.txt"
            _atomic_write(private, b"synthetic operator-owned data")
            before = _hash(manifest)
            try:
                approved("install", interrupt_at="after_payload_swap", **accepted)
            except SimulatedPowerLoss:
                recover(fake)
            else:
                raise ValueError("interruption test was not reached")
            if _hash(manifest) != before:
                raise ValueError("interrupted update did not restore prior manifest")
            fake.manager.fail_at = "readiness"
            try:
                approved("install", **accepted)
            except ValueError as error:
                if str(error) != "simulated manager readiness failure" or _hash(manifest) != before:
                    raise
            else:
                raise ValueError("fake manager did not reject readiness")
            fake.manager.fail_at = None
            approved("install", **accepted)
            if approved("install", **accepted) != "no-op":
                raise ValueError("same approved artifact did not produce an idempotent result")
            previous = fake.previous / "payload"
            approved("rollback", candidate=previous, version=12, binary_sha256=old["binary_sha256"])
            if _hash(manifest) != before or private.read_bytes() != b"synthetic operator-owned data":
                raise ValueError("explicit rollback did not restore the previous installation")
            approved("remove")
            if approved("remove") != "no-op" or _active_state(fake) is not None:
                raise ValueError("fake removal did not clean the owned installation")
            if (fake.retained_private / private.name).read_bytes() != b"synthetic operator-owned data":
                raise ValueError("fake removal did not retain operator-owned private files")
            if any(path.read_bytes() != content or stat.S_IMODE(path.stat().st_mode) != 0o600
                   for path, content in unrelated.items()):
                raise ValueError("unrelated content or permissions changed")
            return {
                "mode": "offline-fake-root-only", "static_compatibility": "synthetic-only",
                "candidate": ("reviewed-staged-tree" if artifact and "stage_manifest_sha256" in artifact
                              else "reviewed-linux-arm64-artifact" if artifact else "nonexecutable-fixtures"),
                "candidate_binary_sha256": accepted["binary_sha256"],
                "candidate_stage_manifest_sha256": accepted.get("stage_manifest_sha256"),
                "candidate_version_code": accepted.get("version"),
                "initial_install": "pass", "update": "pass", "interrupted_update_recovery": "pass",
                "readiness_failure_recovery": "pass", "explicit_rollback": "pass",
                "idempotent_replay": "pass", "removal": "pass",
                "private_placeholder_preserved": True, "unrelated_files_preserved": True,
                "fake_service_manager_calls": fake.manager.calls, "system_manager_invocations": 0,
                "hardware_acceptance": "not-run", "release_eligible": False,
            }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-binary", type=Path, help="read-only Linux ARM64 build artifact")
    parser.add_argument("--expected-candidate-sha256", help="digest from independent artifact review")
    parser.add_argument("--candidate-encoder-binary", type=Path,
                        help="read-only Linux ARM64 native V4L2 helper")
    parser.add_argument("--expected-encoder-sha256", help="independent native helper digest")
    parser.add_argument("--candidate-stage", type=Path, help="read-only staged sender tree")
    parser.add_argument("--expected-stage-manifest-sha256",
                        help="manifest digest supplied independently of the candidate tree")
    parser.add_argument("--version-code", type=int, help="externally reviewed candidate version code")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(rehearse(args.candidate_binary, args.expected_candidate_sha256,
                                  args.candidate_stage, args.expected_stage_manifest_sha256,
                                  args.version_code, args.candidate_encoder_binary,
                                  args.expected_encoder_sha256), sort_keys=True))
    except (OSError, ValueError, SimulatedPowerLoss, subprocess.SubprocessError) as error:
        print(f"sender transaction rehearsal failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
