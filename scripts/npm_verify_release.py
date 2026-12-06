"""Prepare and publish the npm verifier from this Chainman source checkout."""

import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import release_approval
import toolchain as tc
from attestation_common import object_value, parse, string
from attestation_model import Policy
from attestation_provenance import create_attestations
from attestation_publication import npm_publish
from git_runtime import git

POLICY = Policy(
    "github-actions",
    "chainmandev/chainman",
    ".github/workflows/npm-verify-release.yml",
    "refs/heads/master",
    ("Qualify npm verifier", "Attest npm verifier"),
    "npm-verifier-{runId}-{runAttempt}",
    "next",
    True,
)


def build(output: str, tree: str, directory: Path) -> Path:
    source = directory / "source"
    source.mkdir()
    data = git("-C", str(tc.ROOT), "archive", "--format=tar", tree, "--", "nix")
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        archive.extractall(source, filter="data")
    result = subprocess.check_output(
        [
            "nix",
            "--extra-experimental-features",
            "nix-command flakes",
            "build",
            "--no-link",
            "--print-out-paths",
            "--no-write-lock-file",
            f"path:./nix#{output}",
        ],
        cwd=source,
        text=True,
    )
    return Path(result.strip())


def pack(directory: Path) -> Path:
    if git("-C", str(tc.ROOT), "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("npm verifier release requires a clean committed checkout")
    commit = git("-C", str(tc.ROOT), "rev-parse", "HEAD").decode("ascii").strip()
    tree = (
        git("-C", str(tc.ROOT), "rev-parse", f"{commit}^{{tree}}")
        .decode("ascii")
        .strip()
    )
    package = object_value(
        parse(git("-C", str(tc.ROOT), "show", f"{tree}:nix/npm-verify/package.json"))
    )
    if package["name"] != "@chainman/npm-verify":
        raise ValueError("Unexpected npm verifier package name")
    (archive,) = build("npm-verify", tree, directory).glob("*.tgz")
    if git("-C", str(tc.ROOT), "rev-parse", "HEAD").decode(
        "ascii"
    ).strip() != commit or git(
        "-C", str(tc.ROOT), "status", "--porcelain", "--untracked-files=all"
    ):
        raise ValueError("npm verifier source changed during packing")
    target = directory / archive.name
    shutil.copyfile(archive, target)
    target.chmod(0o444)
    manifest = directory / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "sourceCommit": commit,
                "artifacts": [
                    {
                        "path": target.name,
                        "subject": release_approval.package_subject(
                            string(package["name"]), string(package["version"])
                        ),
                        "digest": {
                            "sha512": hashlib.sha512(target.read_bytes()).hexdigest()
                        },
                    }
                ],
            }
        )
        + "\n"
    )
    return manifest


def main(args: list[str]) -> None:
    cache = tc.ROOT / ".cache"
    cache.mkdir(exist_ok=True)
    if cache.is_symlink() or not cache.is_dir():
        raise ValueError("npm verifier release requires a real .cache directory")
    if args == ["attest"]:
        directory = cache / "npm-verifier-ci"
        directory.mkdir(mode=0o700)
        create_attestations(pack(directory), POLICY)
        return
    if args != ["sign"] and (len(args) != 2 or args[0] != "publish"):
        raise ValueError(
            "Use npm-verify-sign, npm-verify-attest or npm-verify-publish RUN_ID"
        )
    with tempfile.TemporaryDirectory(prefix="npm-verifier-", dir=cache) as temporary:
        directory = Path(temporary)
        if args == ["sign"]:
            tree = git("-C", str(tc.ROOT), "write-tree").decode("ascii").strip()
            payload = directory / "payload"
            shutil.copytree(build("npm-verify-payload", tree, directory), payload)
            plan = directory / "pack-plan.json"
            plan.write_text(
                json.dumps([{"directory": payload.relative_to(tc.ROOT).as_posix()}])
                + "\n"
            )
            release_approval.sign(
                tc.ROOT,
                POLICY,
                plan.relative_to(tc.ROOT).as_posix(),
                expected_tree=tree,
            )
        else:
            if (
                not args[1].isascii()
                or not args[1].isdigit()
                or args[1].startswith("0")
            ):
                raise ValueError("Expected a positive numeric GitHub Actions run ID")
            npm_publish(pack(directory), args[1], POLICY)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError) as error:
        raise SystemExit(str(error)) from error
