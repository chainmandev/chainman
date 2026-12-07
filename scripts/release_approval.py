"""Publisher approval of a Git snapshot and pre-pack npm payloads."""

import hashlib
import io
import json
import os
import re
import stat
import subprocess
import tarfile
import tempfile
from collections.abc import Iterable
from pathlib import Path

import toolchain as tc
from attestation_bridge import executable
from attestation_common import keys, object_value, parse, records, sha512, string
from attestation_model import LoadedManifest, Policy, contained_file, relative_path
from git_runtime import git

APPROVAL = "release-approval.json"
SIGNATURE = "release-approval.json.minisig2"
PUBLIC_KEY = "release-signing.pub"
FINGERPRINT_ENV = "CHAINMAN_RELEASE_SIGNER_FINGERPRINT"
MAX_APPROVAL = 16 * 1024 * 1024
MAX_SIGNATURE = 16 * 1024
MAX_PUBLIC_KEY = 4096
MAX_EXPANDED = 1024 * 1024 * 1024


def fingerprint(value: str) -> str:
    if not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise ValueError("Expected a full SHA-256 public key fingerprint")
    return value.upper()


def source_rows(root: Path, tree: str) -> list[tuple[bytes, bytes, bytes]]:
    entries = git("-C", str(root), "ls-tree", "-rz", tree).split(b"\0")
    rows: list[tuple[bytes, bytes, bytes]] = []
    for entry in entries:
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, kind, oid = metadata.split(b" ")
        if path in (APPROVAL.encode(), SIGNATURE.encode()):
            continue
        if kind != b"blob" or mode not in {b"100644", b"100755", b"120000"}:
            raise ValueError("Release snapshots do not support Git submodules")
        rows.append((path, mode, oid))
    return sorted(rows)


def source_digest(root: Path, tree: str) -> str:
    # Each row contains a NUL-delimited raw Git path and mode, followed by a
    # fixed-length SHA-512 digest of the blob, including symlink target bytes.
    digest = hashlib.sha512(b"chainman.release-source.v1\0")
    rows = source_rows(root, tree)
    env = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    with subprocess.Popen(
        ["git", "--no-replace-objects", "-C", str(root), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=env,
    ) as process:
        source, target = process.stdin, process.stdout
        assert source is not None and target is not None
        try:
            for path, mode, oid in rows:
                source.write(oid + b"\n")
                source.flush()
                header = target.readline().split()
                if len(header) != 3 or header[:2] != [oid, b"blob"]:
                    raise ValueError("Cannot read a release source blob")
                remaining = int(header[2])
                blob = hashlib.sha512()
                while remaining:
                    block = target.read(min(remaining, 1024 * 1024))
                    if not block:
                        raise ValueError("Truncated release source blob")
                    blob.update(block)
                    remaining -= len(block)
                if target.read(1) != b"\n":
                    raise ValueError("Invalid Git batch object boundary")
                digest.update(path + b"\0" + mode + b"\0" + blob.digest())
            source.close()
            if process.wait() != 0:
                raise ValueError("Git could not read release source")
        finally:
            if process.poll() is None:
                process.kill()
    return digest.hexdigest()


def git_file(root: Path, tree: str, name: str, limit: int) -> bytes:
    try:
        record = git("-C", str(root), "ls-tree", "-z", tree, "--", name)
        if not record.startswith((b"100644 blob ", b"100755 blob ")):
            raise ValueError(f"Release approval requires a committed regular {name}")
        oid = record.split(b"\t", 1)[0].split()[2].decode("ascii")
        if int(git("-C", str(root), "cat-file", "-s", oid)) > limit:
            raise ValueError(f"Release approval file exceeds its size limit: {name}")
        return git("-C", str(root), "cat-file", "blob", oid)
    except subprocess.CalledProcessError as error:
        raise ValueError(f"Could not read {name} from the release tree") from error


def package_subject(name: str, version: str) -> str:
    if not re.fullmatch(r"(?:@[a-z0-9][a-z0-9_.-]*/)?[a-z0-9][a-z0-9_.-]*", name):
        raise ValueError("Invalid npm package name in release approval")
    if not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+(?:-[a-zA-Z0-9.-]+)?(?:\+[a-zA-Z0-9.-]+)?", version
    ):
        raise ValueError("Invalid npm package version in release approval")
    return f"pkg:npm/{name.replace('@', '%40')}@{version}"


def file_entry(path: str, content_sha512: str, mode: int) -> dict[str, object]:
    if mode & 0o7000:
        raise ValueError("Special permission bits are unsupported in release packages")
    return {"path": path, "sha512": content_sha512, "executable": bool(mode & 0o111)}


def inventory(entries: Iterable[dict[str, object]]) -> list[dict[str, object]]:
    return sorted(entries, key=lambda entry: string(entry["path"]).encode("utf-8"))


def payload(root: Path, directory: str) -> dict[str, object]:
    base = root
    for component in relative_path(directory).split("/"):
        base /= component
        if not stat.S_ISDIR(base.lstat().st_mode):
            raise ValueError("Pre-pack payloads must be contained directories")
    manifest = object_value(parse(contained_file(base, "package.json")))
    files: list[dict[str, object]] = []
    for current, dirs, names in os.walk(base):
        for directory_name in dirs:
            if not stat.S_ISDIR((Path(current) / directory_name).lstat().st_mode):
                raise ValueError("Package payload directories cannot contain links")
        for name in names:
            path = Path(current) / name
            relative = relative_path(path.relative_to(base).as_posix())
            mode = path.lstat().st_mode
            files.append(
                file_entry(relative, sha512(contained_file(base, relative)), mode)
            )
    return {
        "subject": package_subject(
            string(manifest.get("name")), string(manifest.get("version"))
        ),
        "files": inventory(files),
    }


def archive_inventory(data: bytes) -> list[dict[str, object]]:
    files: dict[str, dict[str, object]] = {}
    directories: set[str] = set()
    expanded = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            for entry in archive:
                if entry.isdir() and entry.name == "package":
                    continue
                if not entry.name.startswith("package/"):
                    raise ValueError(
                        "Unexpected path outside package in release archive"
                    )
                path = relative_path(entry.name.removeprefix("package/"))
                if path in files or path in directories:
                    raise ValueError("Duplicate path in release archive")
                if entry.isdir():
                    directories.add(path)
                    continue
                if (
                    entry.type not in (tarfile.REGTYPE, tarfile.AREGTYPE)
                    or entry.sparse is not None
                ):
                    raise ValueError(
                        "Release archives require regular files and directories"
                    )
                expanded += entry.size
                if expanded > MAX_EXPANDED:
                    raise ValueError("Expanded archive exceeds verification size limit")
                stream = archive.extractfile(entry)
                if stream is None:
                    raise ValueError("Cannot read release archive member")
                with stream:
                    digest = hashlib.sha512()
                    while block := stream.read(1024 * 1024):
                        digest.update(block)
                files[path] = file_entry(path, digest.hexdigest(), entry.mode)
    except (tarfile.TarError, OSError, EOFError) as error:
        raise ValueError("Invalid release archive") from error
    if "package.json" not in files:
        raise ValueError("Release archive requires a package.json")
    if any(
        "/".join(path.split("/")[:i]) in files
        for path in files.keys() | directories
        for i in range(1, len(path.split("/")))
    ):
        raise ValueError("Conflicting archive paths")
    return inventory(files.values())


def verify_files(public_key: Path, approval: Path, signature: Path) -> str:
    result = tc.managed_run(
        [
            executable("CHAINMAN_RELEASE_NODE"),
            str(tc.RUNTIME / "nix/npm-verify/src/minisign-cli.mjs"),
            str(public_key),
            str(approval),
            str(signature),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "Minisign 2 verification failed")
    return fingerprint(result.stdout.strip())


def check_approval(
    root: Path,
    tree: str,
    policy: Policy,
    expected: str | None = None,
) -> tuple[dict[str, object], str]:
    message = git_file(root, tree, APPROVAL, MAX_APPROVAL)
    with tempfile.TemporaryDirectory(prefix="chainman-release-verify-") as temporary:
        directory = Path(temporary)
        public_key = directory / PUBLIC_KEY
        approval = directory / APPROVAL
        signature = directory / SIGNATURE
        public_key.write_bytes(git_file(root, tree, PUBLIC_KEY, MAX_PUBLIC_KEY))
        approval.write_bytes(message)
        signature.write_bytes(git_file(root, tree, SIGNATURE, MAX_SIGNATURE))
        signer = verify_files(public_key, approval, signature)
    if expected is not None and signer != fingerprint(expected):
        raise ValueError("Publisher key does not match expected fingerprint")
    statement = object_value(parse(message))
    keys(statement, ["version", "repository", "sourceSha512", "packages"])
    if (
        type(statement.get("version")) is not int
        or statement["version"] != 1
        or statement.get("repository") != policy.repository
        or statement.get("sourceSha512") != source_digest(root, tree)
    ):
        raise ValueError(
            "Publisher approval does not identify the release repository and tree"
        )
    return statement, signer


def sign(
    root: Path, policy: Policy, plan_path: str, *, expected_tree: str | None = None
) -> None:
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        raise ValueError("Publisher signing requires a local operator")
    plan = records(parse(contained_file(root, plan_path)))
    tree = git("-C", str(root), "write-tree").decode("ascii").strip()
    if expected_tree is not None and expected_tree != tree:
        raise ValueError("Staged source changed while preparing the package payload")
    key_path = os.environ.get("CHAINMAN_RELEASE_SIGNING_KEY")
    if not key_path:
        raise ValueError(
            "Set CHAINMAN_RELEASE_SIGNING_KEY to the matching Minisign 2 secret key file"
        )
    secret_key = Path(key_path).expanduser().resolve(strict=True)
    if not secret_key.is_file():
        raise ValueError("Expected a regular Minisign 2 secret key file")
    key = git_file(root, tree, PUBLIC_KEY, MAX_PUBLIC_KEY)
    packages = []
    for entry in plan:
        keys(entry, ["directory"])
        packages.append(payload(root, string(entry.get("directory"))))
    if not packages or len({string(pkg["subject"]) for pkg in packages}) != len(
        packages
    ):
        raise ValueError("Release plan requires unique package subjects")
    statement = {
        "version": 1,
        "repository": policy.repository,
        "sourceSha512": source_digest(root, tree),
        "packages": sorted(packages, key=lambda package: string(package["subject"])),
    }
    message = json.dumps(statement, separators=(",", ":")) + "\n"
    with tempfile.TemporaryDirectory(
        prefix="chainman-release-sign-", dir=root
    ) as directory:
        public_key = Path(directory) / PUBLIC_KEY
        recovered_key = Path(directory) / "recovered.pub"
        approval = Path(directory) / APPROVAL
        signature = Path(directory) / SIGNATURE
        message_bytes = message.encode()
        if len(message_bytes) > MAX_APPROVAL:
            raise ValueError("Release approval exceeds its size limit")
        approval.write_bytes(message_bytes)
        public_key.write_bytes(key)
        minisign = executable("CHAINMAN_RELEASE_MINISIGN")
        tc.managed_run(
            [minisign, "-R", "-s", str(secret_key), "-p", str(recovered_key)],
            check=True,
        )
        recovered = recovered_key.read_bytes().splitlines()[1:2]
        if not recovered or key.splitlines()[1:2] != recovered:
            raise ValueError(
                "Minisign 2 secret key does not match the staged publisher key"
            )
        tc.managed_run(
            [
                minisign,
                "-S",
                "-s",
                str(secret_key),
                "-m",
                str(approval),
                "-x",
                str(signature),
                "-t",
                "chainman release approval v1",
            ],
            check=True,
        )
        signer = verify_files(public_key, approval, signature)
        if (
            approval.read_bytes() != message_bytes
            or git("-C", str(root), "write-tree").decode("ascii").strip() != tree
        ):
            raise ValueError(
                "Minisign 2 signing changed the release statement or staged tree"
            )
        approval.chmod(0o644)
        signature.chmod(0o644)
        os.replace(approval, root / APPROVAL)
        os.replace(signature, root / SIGNATURE)
    print(f"Publisher approval signed. Signing key {signer} (SLH-DSA-SHA2-128s)")


def gate(loaded: LoadedManifest, policy: Policy) -> None:
    if not policy.publisher_signing:
        return
    expected = os.environ.get(FINGERPRINT_ENV)
    if not expected:
        raise ValueError(
            f"Publisher signing requires an independently configured {FINGERPRINT_ENV}"
        )
    root = tc.ROOT
    commit = loaded.manifest.source_commit
    if git("-C", str(root), "rev-parse", "HEAD").decode("ascii").strip() != commit:
        raise ValueError("Publisher approval requires the release commit checked out")
    statement, _ = check_approval(root, commit, policy, expected)
    packages = records(statement.get("packages"))
    by_subject = {
        string(entry.get("subject")): entry.get("files") for entry in packages
    }
    if len(packages) != len(by_subject) or set(by_subject) != {
        item.artifact.subject for item in loaded.artifacts
    }:
        raise ValueError(
            "Publisher approval package set differs from attestation manifest"
        )
    for item in loaded.artifacts:
        if archive_inventory(item.bytes) != by_subject[item.artifact.subject]:
            raise ValueError(
                f"Archive differs from publisher approval: {item.artifact.subject}"
            )
