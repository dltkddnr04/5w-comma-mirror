"""Fail-closed metadata and ZIP checks for the manual WebRTC signing workflow."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import zipfile

from scripts.intake_webrtc_product_candidate import digest as file_digest, inventory, verify_checksums

REPOSITORY = "narupilot/mirror"
REPOSITORY_ID = 1480218178
WORKFLOW_ID = 440267118
WORKFLOW_PATH = ".github/workflows/webrtc-jni-validation.yml"
ENVIRONMENT = "android-release"
LIMIT = 256 * 1024 * 1024
ABIS = ("armeabi-v7a", "x86")
HMG_ARTIFACT_NAME = "hmgapi-signed-mod-0.1.2"
HMG_MODULE_MEMBER = "comma-mirror-0.1.2.zip"
HMG_ARTIFACT_LIMIT = 8 * 1024 * 1024
HMG_MODULE_LIMIT = 4 * 1024 * 1024


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def integer(value):
    return type(value) is int and 0 < value < 10**19


def environment_policy(value):
    require(value.get("name") == ENVIRONMENT, "protected signing environment is missing")
    rules = value.get("protection_rules", [])
    require(any(rule.get("type") == "required_reviewers" and rule.get("reviewers")
                for rule in rules), "configure Required reviewers in android-release")


def provenance(run, artifacts, *, run_id, repo_id, sha, abi):
    require(integer(run_id) and repo_id == REPOSITORY_ID and re.fullmatch(r"[0-9a-f]{40}", sha)
            and abi in ABIS, "invalid trusted provenance inputs")
    require(run.get("id") == run_id and run.get("workflow_id") == WORKFLOW_ID
            and run.get("path") == WORKFLOW_PATH and run.get("event") == "push"
            and run.get("head_branch") == "main" and run.get("head_sha") == sha
            and run.get("status") == "completed" and run.get("conclusion") == "success",
            "expected a successful maintained JNI push run on the selected main commit")
    for key in ("repository", "head_repository"):
        repo = run.get(key) or {}
        require(repo.get("id") == repo_id and repo.get("full_name") == REPOSITORY,
                "source run does not belong to the supported repository")
    name = f"webrtc-product-unsigned-api19-{abi}"
    entries = artifacts.get("artifacts")
    require(artifacts.get("total_count") == 1 and isinstance(entries, list) and len(entries) == 1,
            "expected exactly one unsigned product artifact for the requested ABI")
    entry = entries[0]
    link = entry.get("workflow_run") or {}
    require(link.get("id") == run_id and link.get("repository_id") == repo_id
            and link.get("head_repository_id") == repo_id and link.get("head_branch") == "main"
            and link.get("head_sha") == sha, "artifact is not tied to the exact source run")
    digest = entry.get("digest")
    require(entry.get("name") == name and entry.get("expired") is False
            and integer(entry.get("id")) and integer(entry.get("size_in_bytes"))
            and entry["size_in_bytes"] <= LIMIT and isinstance(digest, str)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "unsupported artifact metadata")
    return entry["id"], digest[7:]


def extract(archive, destination, digest, abi):
    require(re.fullmatch(r"[0-9a-f]{64}", digest) and abi in ABIS, "invalid archive identity")
    require(archive.is_file() and not archive.is_symlink() and 0 < archive.stat().st_size <= LIMIT,
            "archive missing or oversized")
    require(file_digest(archive) == digest, "archive SHA-256 did not match the GitHub digest")
    with zipfile.ZipFile(archive) as package:
        members = package.infolist()
        require(0 < len(members) <= 64 and sum(item.file_size for item in members) <= LIMIT,
                "archive inventory exceeds bounds")
        seen = set()
        for item in members:
            name = item.filename.rstrip("/")
            path = PurePosixPath(name)
            mode = stat.S_IFMT(item.external_attr >> 16)
            require(re.fullmatch(r"[A-Za-z0-9._+/-]+", name)
                    and path.as_posix() == name and not path.is_absolute()
                    and not {".", ".."}.intersection(path.parts) and name != "."
                    and name not in seen and not (item.flag_bits & 1)
                    and mode in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG),
                    "unsafe, unsupported or duplicate archive entry")
            seen.add(name)
        destination.mkdir(mode=0o700)
        for item in members:
            target = destination / item.filename
            if item.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with package.open(item) as incoming, target.open("xb") as output:
                shutil.copyfileobj(incoming, output, length=1024 * 1024)
    verify_checksums(destination, inventory(destination, abi))


def hmg_artifact_run_id(artifact, *, artifact_id, repo_id):
    """Validate the configured immutable source artifact before using its run ID."""
    require(integer(artifact_id) and repo_id == REPOSITORY_ID,
            "invalid HMG artifact/repository ID")
    require(artifact.get("id") == artifact_id and artifact.get("name") == HMG_ARTIFACT_NAME
            and artifact.get("expired") is False and integer(artifact.get("size_in_bytes"))
            and artifact["size_in_bytes"] <= HMG_ARTIFACT_LIMIT
            and isinstance(artifact.get("digest"), str)
            and re.fullmatch(r"sha256:[0-9a-f]{64}", artifact["digest"]),
            "HMG source artifact identity, size or GitHub digest is invalid")
    link = artifact.get("workflow_run") or {}
    require(integer(link.get("id")) and link.get("repository_id") == repo_id
            and link.get("head_repository_id") == repo_id and link.get("head_branch") == "main"
            and isinstance(link.get("head_sha"), str)
            and re.fullmatch(r"[0-9a-f]{40}", link["head_sha"]),
            "HMG artifact is not tied to a same-repository main run")
    return link["id"]


def extract_hmg_module(artifact_json, run_json, archive, *, artifact_id, repo_id,
                       expected_module_sha256, destination):
    """Accept exactly one approved HMG module member; never unpack arbitrary ZIP entries."""
    require(re.fullmatch(r"[0-9a-f]{64}", expected_module_sha256 or ""),
            "invalid maintainer-pinned HMG module SHA-256")
    run_id = hmg_artifact_run_id(artifact_json, artifact_id=artifact_id, repo_id=repo_id)
    link = artifact_json["workflow_run"]
    require(run_json.get("id") == run_id and run_json.get("event") in ("push", "workflow_dispatch")
            and run_json.get("head_branch") == "main"
            and run_json.get("head_sha") == link["head_sha"]
            and run_json.get("status") == "completed" and run_json.get("conclusion") == "success",
            "HMG artifact source run did not complete successfully on main")
    for key in ("repository", "head_repository"):
        repo = run_json.get(key) or {}
        require(repo.get("id") == repo_id and repo.get("full_name") == REPOSITORY,
                "HMG artifact source run does not belong to this repository")
    require(archive.is_file() and not archive.is_symlink()
            and 0 < archive.stat().st_size <= HMG_ARTIFACT_LIMIT,
            "HMG artifact archive is missing, symlinked or oversized")
    require(file_digest(archive) == artifact_json["digest"][7:],
            "HMG outer artifact SHA-256 differs from GitHub metadata")
    with zipfile.ZipFile(archive) as package:
        members = package.infolist()
        require(len(members) == 1 and members[0].filename == HMG_MODULE_MEMBER,
                "HMG artifact must contain exactly the named module ZIP")
        item = members[0]
        mode = stat.S_IFMT(item.external_attr >> 16)
        require(not item.is_dir() and not (item.flag_bits & 1)
                and mode in (0, stat.S_IFREG)
                and 0 < item.file_size <= HMG_MODULE_LIMIT
                and 0 < item.compress_size <= HMG_MODULE_LIMIT,
                "HMG module member is not a bounded regular ZIP file")
        payload = package.read(item)
    require(hashlib.sha256(payload).hexdigest() == expected_module_sha256,
            "HMG module SHA-256 differs from the maintainer-pinned digest")
    require(not destination.exists() and not destination.is_symlink(),
            "HMG intake destination must be new")
    destination.mkdir(mode=0o700)
    try:
        target = destination / HMG_MODULE_MEMBER
        with target.open("xb") as output:
            output.write(payload)
        target.chmod(0o600)
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return HMG_MODULE_MEMBER


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    guard = subs.add_parser("environment")
    guard.add_argument("policy", type=Path)
    meta = subs.add_parser("provenance")
    meta.add_argument("run", type=Path)
    meta.add_argument("artifacts", type=Path)
    meta.add_argument("run_id", type=int)
    meta.add_argument("repo_id", type=int)
    meta.add_argument("sha")
    meta.add_argument("abi", choices=ABIS)
    unpack = subs.add_parser("extract")
    unpack.add_argument("archive", type=Path)
    unpack.add_argument("destination", type=Path)
    unpack.add_argument("digest")
    unpack.add_argument("abi", choices=ABIS)
    hmg_id = subs.add_parser("hmg-run-id")
    hmg_id.add_argument("artifact", type=Path)
    hmg_id.add_argument("artifact_id", type=int)
    hmg_id.add_argument("repo_id", type=int)
    hmg_extract = subs.add_parser("hmg-extract")
    hmg_extract.add_argument("artifact", type=Path)
    hmg_extract.add_argument("run", type=Path)
    hmg_extract.add_argument("archive", type=Path)
    hmg_extract.add_argument("artifact_id", type=int)
    hmg_extract.add_argument("repo_id", type=int)
    hmg_extract.add_argument("module_sha256")
    hmg_extract.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "environment":
            environment_policy(json.loads(args.policy.read_text()))
        elif args.command == "provenance":
            artifact_id, digest = provenance(json.loads(args.run.read_text()), json.loads(args.artifacts.read_text()),
                                             run_id=args.run_id, repo_id=args.repo_id, sha=args.sha, abi=args.abi)
            print(f"artifact_id={artifact_id}\nartifact_digest={digest}")
        elif args.command == "hmg-run-id":
            print(hmg_artifact_run_id(json.loads(args.artifact.read_text()),
                                      artifact_id=args.artifact_id, repo_id=args.repo_id))
        elif args.command == "hmg-extract":
            member = extract_hmg_module(
                json.loads(args.artifact.read_text()), json.loads(args.run.read_text()), args.archive,
                artifact_id=args.artifact_id, repo_id=args.repo_id,
                expected_module_sha256=args.module_sha256, destination=args.destination,
            )
            print(member)
        else:
            extract(args.archive, args.destination, args.digest, args.abi)
    except (OSError, ValueError, AttributeError, TypeError, RuntimeError, zipfile.BadZipFile):
        if args.command == "environment":
            print("android-release must exist with configured Required reviewers.", file=sys.stderr)
        elif args.command == "provenance":
            print("Signing intake rejected: verify successful push run, repository, main SHA and unique ABI artifact.", file=sys.stderr)
        elif args.command.startswith("hmg-"):
            print("HMG launcher intake rejected: artifact provenance, exact ZIP inventory or pinned digests did not pass.", file=sys.stderr)
        else:
            print("Signing intake rejected: archive digest, ZIP safety or bundle checksums did not pass.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
