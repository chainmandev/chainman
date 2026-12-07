"""Enter the optional, pinned attestation runtime with an explicit provider policy."""

import json
import os
import re
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

import chainman
import toolchain as tc
from adapter_data import Table, table
from attestation_model import policy as decode_policy


def policy(cfg: Mapping[str, object]) -> Table:
    if "attest" not in cfg:
        raise ValueError("Attestation requires an explicit [attest] provider policy")
    declared = table(cfg["attest"], "Attestation policy")
    fields = {
        "provider",
        "repository",
        "workflow",
        "ref",
        "required_jobs",
        "artifact_name",
        "tag",
    }
    unknown = set(declared) - fields - {"publisher_signing"}
    if unknown:
        raise ValueError(
            "Unknown attestation policy fields: " + ", ".join(sorted(unknown))
        )
    required = fields - {"tag"}
    if required - declared.keys():
        raise ValueError(
            "Attestation policy requires: "
            + ", ".join(sorted(required - declared.keys()))
        )
    result = dict(declared)
    result["requiredJobs"] = result.pop("required_jobs")
    result["artifactName"] = result.pop("artifact_name")
    if "publisher_signing" in result:
        result["publisherSigning"] = result.pop("publisher_signing")
    return decode_policy(result).encode()


def arguments(action: str, rest: Sequence[str]) -> list[str]:
    argv = list(rest)
    if action == "release-approval":
        if len(argv) == 2 and argv[0] == "sign":
            return [action, *argv]
        if argv == ["verify"] or len(argv) == 3 and argv[:2] == ["verify", "--signer"]:
            return [action, *argv]
        raise ValueError(
            "Use release-approval sign PLAN or release-approval verify [--signer FINGERPRINT]"
        )
    if action == "attest":
        if not argv or argv[0] not in {"create", "verify"}:
            raise ValueError(
                "Use attest create MANIFEST or attest verify MANIFEST --run ID"
            )
        operation = argv.pop(0)
        prefix = ["attest", operation]
    else:
        operation = "publish"
        prefix = ["npm-publish"]
    allowed_lengths = {1, 3} if operation == "create" else {3}
    if len(argv) not in allowed_lengths or (
        len(argv) == 3
        and (argv[1] != "--run" or not re.fullmatch(r"[1-9][0-9]*", argv[2]))
    ):
        raise ValueError(
            "Use attest create MANIFEST [--run ID], attest verify MANIFEST --run ID, or npm-publish MANIFEST --run ID"
        )
    return [*prefix, *argv]


def run(root: Path, action: str, rest: Sequence[str]) -> int:
    argv = arguments(action, rest)
    cfg = chainman.configuration(root)
    selected = policy(cfg)
    profile = "attest"
    if action == "release-approval":
        profile = "release-sign" if argv[1] == "sign" else "attest-signed"
    elif selected.get("publisherSigning"):
        profile = "attest-signed"
    if profile in table(cfg.get("profiles", {}), "Profiles"):
        raise ValueError(
            f"The {profile} profile is reserved for Chainman's pinned helper runtime"
        )
    if action == "npm-publish" and selected.get("tag") != "next":
        raise ValueError("npm-publish requires an explicit attest.tag = 'next' policy")
    if action != "release-approval":
        manifest_index = 2 if action == "attest" else 1
        relative = argv[manifest_index]
        tc.regular_input(root, relative)
        argv[manifest_index] = str(tc.contained(root, relative))
    elif argv[1] == "sign":
        if os.environ.get("CHAINMAN_MODE", "host-nix") != "host-nix":
            raise ValueError(
                "Release signing requires host Nix to use the operator's local secret key"
            )
        tc.regular_input(root, argv[2])
    # This private file transports validated configuration to the isolated entry.
    # It is created inside the current execution mode, including container mode.
    with tempfile.TemporaryDirectory(prefix="chainman-attest-policy-") as temporary:
        path = Path(temporary) / "policy.json"
        path.write_text(json.dumps(selected) + "\n")
        path.chmod(0o600)
        env = tc.environment(root)
        # Reenter the immutable shell so project environment/PATH overrides
        # cannot impersonate its private helper or its pinned provider tools.
        env.pop("CHAINMAN_ACTIVE_PROFILE", None)
        return chainman.execute(
            root,
            profile,
            [
                sys.executable,
                "-I",
                "-B",
                str(tc.RUNTIME / "scripts/isolated.py"),
                "attestation_entry.py",
                *argv,
                "--policy",
                str(path),
            ],
            env=env,
            check=False,
        ).returncode
