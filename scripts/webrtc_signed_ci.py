"""Fail-closed metadata and ZIP checks for the manual WebRTC signing workflow."""

import argparse
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import sys
import zipfile

from scripts.intake_webrtc_product_candidate import digest as file_digest, inventory, verify_checksums

REPOSITORY = "dltkddnr04/5w-comma-mirror"
WORKFLOW_ID = 440267118
WORKFLOW_PATH = ".github/workflows/webrtc-jni-validation.yml"
ENVIRONMENT = "android-release"
LIMIT = 256 * 1024 * 1024
ABIS = ("armeabi-v7a", "x86")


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
    require(integer(run_id) and integer(repo_id) and re.fullmatch(r"[0-9a-f]{40}", sha)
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
    args = parser.parse_args()
    try:
        if args.command == "environment":
            environment_policy(json.loads(args.policy.read_text()))
        elif args.command == "provenance":
            artifact_id, digest = provenance(json.loads(args.run.read_text()), json.loads(args.artifacts.read_text()),
                                             run_id=args.run_id, repo_id=args.repo_id, sha=args.sha, abi=args.abi)
            print(f"artifact_id={artifact_id}\nartifact_digest={digest}")
        else:
            extract(args.archive, args.destination, args.digest, args.abi)
    except (OSError, ValueError, AttributeError, TypeError, RuntimeError, zipfile.BadZipFile):
        if args.command == "environment":
            print("android-release must exist with configured Required reviewers.", file=sys.stderr)
        elif args.command == "provenance":
            print("Signing intake rejected: verify successful push run, repository, main SHA and unique ABI artifact.", file=sys.stderr)
        else:
            print("Signing intake rejected: archive digest, ZIP safety or bundle checksums did not pass.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
