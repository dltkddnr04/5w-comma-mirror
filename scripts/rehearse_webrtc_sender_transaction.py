"""Offline sender transaction rehearsal. This command has no target/root option."""

import argparse
import hashlib
import json
import os
from pathlib import Path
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


SENTINEL = "5W_COMMA_MIRROR_FAKE_ROOT_V1\n"
STATE_REL = Path("var/lib") / sender.NAME / "install-state.json"
UNIT_REL = Path("etc/systemd/system") / f"{sender.NAME}.service"
ACTIVE_REL = Path("data") / sender.NAME
PAYLOAD_NAME = "payload"
UNIT_NAME = "unit"
STATE_NAME = "state"


class SimulatedPowerLoss(Exception):
    """Raised at a chosen transaction boundary; no system process is involved."""


class FakeRoot:
    def __init__(self, temporary):
        self.home = Path(temporary)
        self.guard = self.home / ".fake-root-sentinel"
        self.guard.write_text(SENTINEL, encoding="ascii")
        self.target = self.home / "target-root"
        self.target.mkdir()
        self.transactions = self.home / "transactions"
        self.previous = self.home / "rollback-snapshot"


def _assert_fake_root(fake):
    if (not isinstance(fake, FakeRoot) or fake.guard.is_symlink() or
            fake.guard.read_text(encoding="ascii") != SENTINEL or
            fake.target.parent != fake.home or fake.target.is_symlink()):
        raise ValueError("refusing operation outside this sentinel-initialized fake root")


def _hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _compatibility_trial():
    comma = {
        "agnos_release": "fixture", "architecture": "aarch64", "init_system": "systemd",
        "service_account": "comma", "openpilot_root": "/data/openpilot",
        "python_executable": "/usr/local/venv/bin/python", "encoder_backend": "fixture",
        "encoder_format": "h264", "encoder_available": False,
    }
    result = evaluate_static_compatibility({
        "schema_version": 1,
        "synthetic": True,
        "expected": {
            "gen5w": {"android_api_min": 19, "abi_candidates": ["armeabi-v7a", "x86"]},
            "comma4": comma,
        },
        "observed": {
            "gen5w": {"android_api": 19, "abi": "x86"},
            "comma4": comma,
        },
    })
    if result["result"] != "synthetic-only" or result["release_grade"]:
        raise ValueError("static compatibility rehearsal must remain synthetic-only")
    return result


def _stage_candidate(home, version, payload):
    binary = home / f"fixture-{version}"
    binary.write_bytes(b"SYNTHETIC-NONEXECUTABLE-SENDER:" + payload)
    staged = home / f"staged-{version}"
    with mock.patch.object(sender, "validate_binary", return_value=None):
        sender.stage(staged, binary)
    _preflight_staged(staged, binary)
    return staged


def _preflight_staged(root, binary, *, allow_preserved_private=False):
    status = sender.status(root)
    if not status["staged"] or (not allow_preserved_private and not status["private_directory_empty"]):
        raise ValueError("candidate stage must be intact and have no activation credentials")
    if (root / sender.MARKER).read_text(encoding="ascii") != sender.NAME + "\n":
        raise ValueError("candidate staging marker does not match")
    if (root / "bin/mirror-integration").read_bytes() != binary.read_bytes():
        raise ValueError("fixture binary differs from staged payload")
    for relative in sender.SOURCES:
        if (root / relative).read_bytes() != (sender.REPO / relative).read_bytes():
            raise ValueError(f"staged project source differs: {relative}")
    unit = (root / f"{sender.NAME}.service").read_text(encoding="utf-8")
    if (unit != sender.UNIT or "[Install]" in unit or "ExecStart=" not in unit or
            "/private/approved" not in unit or "/private/lan.json" not in unit):
        raise ValueError("staged unit is not the inactive, approval-gated project unit")
    for required in ("private/approved", "private/lan.json"):
        if (root / required).exists():
            raise ValueError("rehearsal fixture must not carry activation or LAN configuration")


def _managed_files(root):
    files = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ValueError("fake-root managed tree contains a symlink")
        if path.is_file() and not relative.startswith("private/"):
            files[relative] = _hash(path)
    return dict(sorted(files.items()))


def _state(fake, version_code):
    active = fake.target / ACTIVE_REL
    unit = fake.target / UNIT_REL
    return {
        "schema": 1,
        "classification": "synthetic-fake-root-only",
        "version_code": version_code,
        "payload_files": _managed_files(active),
        "unit_sha256": _hash(unit),
    }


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


def _copy_private(previous, candidate):
    previous_private = previous / "private"
    candidate_private = candidate / "private"
    if previous_private.is_symlink() or not previous_private.is_dir():
        raise ValueError("previous install has an unsafe private directory")
    shutil.rmtree(candidate_private)
    shutil.copytree(previous_private, candidate_private)


def _read_state(fake):
    path = fake.target / STATE_REL
    if path.is_symlink() or not path.is_file():
        raise ValueError("managed fake-root state is missing or unsafe")
    data = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(data, dict) or data.get("schema") != 1 or
            data.get("classification") != "synthetic-fake-root-only"):
        raise ValueError("managed fake-root ownership manifest is invalid")
    return data


def _verify_active(fake):
    active = fake.target / ACTIVE_REL
    sender.status(active)
    state = _read_state(fake)
    unit = fake.target / UNIT_REL
    if state.get("payload_files") != _managed_files(active) or state.get("unit_sha256") != _hash(unit):
        raise ValueError("managed files differ from their recorded ownership manifest")
    return state


def _write_journal(fake, data):
    journal = fake.transactions / "journal.json"
    _atomic_write(journal, (json.dumps(data, sort_keys=True) + "\n").encode("utf-8"))


def _install(fake, staged, version_code, interrupt_at=None, *, rollback=False):
    _assert_fake_root(fake)
    _preflight_staged(staged, staged / "bin/mirror-integration", allow_preserved_private=rollback)
    active = fake.target / ACTIVE_REL
    unit = fake.target / UNIT_REL
    state = fake.target / STATE_REL
    had_active = active.exists()
    if had_active:
        old = _verify_active(fake)
        if rollback:
            if version_code >= old["version_code"]:
                raise ValueError("rollback must restore the exact older package snapshot")
        elif version_code <= old["version_code"]:
            raise ValueError("update version code must increase")
    elif rollback:
        raise ValueError("cannot roll back without an installed prior package")

    if fake.transactions.exists():
        raise ValueError("pending transaction must be recovered before another update")
    fake.transactions.mkdir(mode=0o700)
    candidate = fake.transactions / "candidate"
    shutil.copytree(staged, candidate)
    if had_active:
        _copy_private(active, candidate)
    backup_active = fake.transactions / "backup-payload"
    if had_active:
        shutil.copytree(active, backup_active)
    had_unit, had_state = unit.is_file(), state.is_file()
    if unit.is_symlink() or state.is_symlink():
        raise ValueError("refusing symlinked unit or state in fake root")
    if had_unit:
        shutil.copyfile(unit, fake.transactions / "backup-unit")
    if had_state:
        shutil.copyfile(state, fake.transactions / "backup-state")
    journal = {
        "schema": 1, "phase": "prepared", "had_active": had_active,
        "had_unit": had_unit, "had_state": had_state,
        "version_code": version_code, "rollback": rollback,
    }
    _write_journal(fake, journal)
    if interrupt_at == "after_prepare":
        raise SimulatedPowerLoss("interrupted after transaction journal")

    retired = fake.transactions / "retired"
    if had_active:
        os.replace(active, retired)
    journal["phase"] = "old-payload-moved"
    _write_journal(fake, journal)
    if interrupt_at == "after_old_move":
        raise SimulatedPowerLoss("interrupted after old payload move")

    os.replace(candidate, active)
    journal["phase"] = "new-payload-active"
    _write_journal(fake, journal)
    if interrupt_at == "after_payload_swap":
        raise SimulatedPowerLoss("interrupted after atomic payload activation")

    _atomic_write(unit, (active / f"{sender.NAME}.service").read_bytes(), 0o644)
    journal["phase"] = "new-unit-active"
    _write_journal(fake, journal)
    if interrupt_at == "after_unit_swap":
        raise SimulatedPowerLoss("interrupted after unit-file activation")

    _atomic_write(state, (json.dumps(_state(fake, version_code), sort_keys=True) + "\n").encode())
    journal["phase"] = "committed"
    _write_journal(fake, journal)
    _verify_active(fake)
    if had_active and not rollback:
        _save_rollback_snapshot(fake, backup_active, fake.transactions)
    shutil.rmtree(fake.transactions)


def _save_rollback_snapshot(fake, backup_active, transaction):
    if fake.previous.exists():
        shutil.rmtree(fake.previous)
    fake.previous.mkdir(mode=0o700)
    shutil.copytree(backup_active, fake.previous / "payload")
    shutil.copyfile(transaction / "backup-unit", fake.previous / "unit")
    shutil.copyfile(transaction / "backup-state", fake.previous / "state")


def recover(fake):
    _assert_fake_root(fake)
    journal_path = fake.transactions / "journal.json"
    if not fake.transactions.exists():
        return "no-pending-transaction"
    if journal_path.is_symlink() or not journal_path.is_file():
        raise ValueError("pending fake-root transaction has no valid journal")
    journal = json.loads(journal_path.read_text(encoding="utf-8"))
    expected = {"schema", "phase", "had_active", "had_unit", "had_state", "version_code", "rollback"}
    if (not isinstance(journal, dict) or set(journal) != expected or journal.get("schema") != 1 or
            journal.get("phase") not in {"prepared", "old-payload-moved", "new-payload-active", "new-unit-active", "committed"}):
        raise ValueError("pending fake-root transaction journal is malformed")
    active = fake.target / ACTIVE_REL
    unit = fake.target / UNIT_REL
    state = fake.target / STATE_REL
    backup_active = fake.transactions / "backup-payload"
    backup_unit = fake.transactions / "backup-unit"
    backup_state = fake.transactions / "backup-state"
    if journal["had_active"]:
        if backup_active.is_symlink() or not backup_active.is_dir():
            raise ValueError("prior managed payload backup is missing")
        restore = fake.transactions / "restore-payload"
        if restore.exists():
            shutil.rmtree(restore)
        shutil.copytree(backup_active, restore)
        if active.exists():
            shutil.rmtree(active)
        active.parent.mkdir(parents=True, exist_ok=True)
        os.replace(restore, active)
    elif active.exists():
        shutil.rmtree(active)

    if journal["had_unit"]:
        if backup_unit.is_symlink() or not backup_unit.is_file():
            raise ValueError("prior unit backup is missing")
        _atomic_write(unit, backup_unit.read_bytes(), 0o644)
    elif unit.exists():
        unit.unlink()
    if journal["had_state"]:
        if backup_state.is_symlink() or not backup_state.is_file():
            raise ValueError("prior state backup is missing")
        _atomic_write(state, backup_state.read_bytes())
    elif state.exists():
        state.unlink()
    shutil.rmtree(fake.transactions)
    if journal["had_active"]:
        _verify_active(fake)
    return "restored-prior-managed-state"


def rollback(fake):
    _assert_fake_root(fake)
    if fake.previous.is_symlink() or not fake.previous.is_dir():
        raise ValueError("no owned prior package snapshot is available")
    snapshot_state_path = fake.previous / "state"
    snapshot_state = json.loads(snapshot_state_path.read_text(encoding="utf-8"))
    candidate = fake.previous / "payload"
    sender.status(candidate)
    current = _verify_active(fake)
    if snapshot_state["version_code"] >= current["version_code"]:
        raise ValueError("rollback snapshot does not predate the active package")
    _install(fake, candidate, snapshot_state["version_code"], rollback=True)
    return _verify_active(fake)


def _seed_unrelated_files(fake):
    unrelated_user = fake.target / "data/openpilot/user-owned.ini"
    unrelated_unit = fake.target / "etc/systemd/system/unrelated.service"
    unrelated_user.parent.mkdir(parents=True)
    unrelated_user.write_bytes(b"synthetic unrelated user data\n")
    unrelated_user.chmod(0o640)
    unrelated_unit.parent.mkdir(parents=True)
    unrelated_unit.write_bytes(b"[Service]\nExecStart=/synthetic/unrelated\n")
    unrelated_unit.chmod(0o644)


def _snapshot_unrelated(fake):
    paths = (
        fake.target / "data/openpilot/user-owned.ini",
        fake.target / "etc/systemd/system/unrelated.service",
    )
    return {path.relative_to(fake.target).as_posix():
            (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) for path in paths}


def rehearse():
    with tempfile.TemporaryDirectory(prefix="comma-sender-transaction-rehearsal-") as temporary:
        fake = FakeRoot(temporary)
        _assert_fake_root(fake)
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("offline rehearsal cannot run subprocesses")):
            _seed_unrelated_files(fake)
            unrelated_before = _snapshot_unrelated(fake)

            first = _stage_candidate(fake.home, "v1", b"version-one")
            second = _stage_candidate(fake.home, "v2", b"version-two")
            third = _stage_candidate(fake.home, "v3", b"version-three")
            compatibility = _compatibility_trial()
            if compatibility["result"] != "synthetic-only":
                raise ValueError("static compatibility trial must not assert hardware support")

            _install(fake, first, 11)
            private_note = fake.target / ACTIVE_REL / "private/operator-placeholder.txt"
            private_note.write_text("synthetic local-only placeholder\n", encoding="utf-8")
            _install(fake, second, 12)
            if _verify_active(fake)["version_code"] != 12:
                raise ValueError("pre-rehearsal update did not reach the expected fixture version")
            # Interrupt after the atomic payload rename but before the unit and
            # manifest switch. Recovery must return to the prior package state.
            try:
                _install(fake, third, 13, interrupt_at="after_payload_swap")
            except SimulatedPowerLoss:
                pass
            else:
                raise ValueError("interruption injection point was not reached")
            recovered = recover(fake)
            after_recovery = _verify_active(fake)
            if recovered != "restored-prior-managed-state" or after_recovery["version_code"] != 12:
                raise ValueError("interrupted update did not roll back to the prior version")

            _install(fake, third, 13)
            updated = _verify_active(fake)
            rolled_back = rollback(fake)
            if updated["version_code"] != 13 or rolled_back["version_code"] != 12:
                raise ValueError("normal update or explicit rollback failed")
            if private_note.read_text(encoding="utf-8") != "synthetic local-only placeholder\n":
                raise ValueError("operator-owned private placeholder was not preserved")
            if _snapshot_unrelated(fake) != unrelated_before:
                raise ValueError("unrelated user files or service unit changed")
            sender.remove(first)
            sender.remove(second)
            sender.remove(third)
            return {
                "mode": "offline-fake-root-only",
                "static_compatibility": compatibility["result"],
                "initial_install": "pass",
                "update": "pass",
                "interrupted_update_recovery": "pass",
                "explicit_rollback": "pass",
                "private_placeholder_preserved": True,
                "unrelated_files_preserved": True,
                "system_manager_invocations": 0,
                "release_eligible": False,
            }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    try:
        print(json.dumps(rehearse(), sort_keys=True))
    except (OSError, ValueError, SimulatedPowerLoss) as error:
        print(f"sender transaction rehearsal failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
