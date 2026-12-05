"""Publisher approval uses raw Git objects and the exact authorized package set."""

import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import release_approval
from attestation_model import Artifact, LoadedArtifact, LoadedManifest, Manifest, Policy


def archive(members: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as stream:
        for name, data in members.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            stream.addfile(entry, io.BytesIO(data))
    return output.getvalue()


class ReleaseApprovalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.git("init", "--quiet")

    def git(self, *args: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(self.root), *args], text=True
        ).strip()

    def snapshot(self) -> str:
        self.git("add", "--all")
        return release_approval.source_digest(self.root, self.git("write-tree"))

    def test_source_uses_index_and_excludes_only_approval(self) -> None:
        source = self.root / "code"
        source.write_text("initial")
        initial = self.snapshot()
        source.write_text("working tree")
        self.assertEqual(
            release_approval.source_digest(self.root, self.git("write-tree")), initial
        )
        source.write_text("initial")
        (self.root / release_approval.APPROVAL).write_text("signature")
        self.assertEqual(initial, self.snapshot())
        source.write_text("different")
        self.assertNotEqual(initial, self.snapshot())

    def test_archive_gate_checks_all_files_and_configured_signer(self) -> None:
        data = archive({"package/package.json": b"{}"})
        changed = archive({"package/package.json": b"{}", "package/extra": b"x"})
        subject = "pkg:npm/example@1.0.0"
        artifact = Artifact("example.tgz", subject, "0" * 128)
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--allow-empty",
            "-m",
            "fixture",
        )
        revision = self.git("rev-parse", "HEAD")
        manifest = Manifest(1, revision, (artifact,))
        statement = {
            "packages": [
                {"subject": subject, "files": release_approval.archive_inventory(data)}
            ]
        }
        policy = Policy(
            "github-actions",
            "example/project",
            ".github/workflows/verify.yml",
            "refs/heads/main",
            ("test",),
            "fixture-{runId}-{runAttempt}",
            "next",
            True,
        )
        with (
            patch.object(release_approval.tc, "ROOT", self.root),
            patch.dict(
                release_approval.os.environ,
                {release_approval.FINGERPRINT_ENV: "A" * 64},
            ),
            patch.object(
                release_approval, "check_approval", return_value=(statement, {})
            ) as verified,
        ):

            def loaded(content: bytes) -> LoadedManifest:
                return LoadedManifest(
                    manifest,
                    self.root / "attest.json",
                    self.root,
                    (LoadedArtifact(artifact, content, self.root / "example.tgz"),),
                )

            release_approval.gate(loaded(data), policy)
            verified.assert_called_with(self.root, revision, policy, "A" * 64)
            with self.assertRaisesRegex(ValueError, "differs from publisher approval"):
                release_approval.gate(loaded(changed), policy)

    @unittest.skipUnless(
        os.environ.get("CHAINMAN_TEST_SQ") and os.environ.get("CHAINMAN_TEST_OPENPGP"),
        "requires the pinned Sequoia and OpenPGP runtime",
    )
    def test_signs_staged_source_with_corresponding_local_key(self) -> None:
        with tempfile.TemporaryDirectory() as keystore:
            sq = os.environ["CHAINMAN_TEST_SQ"]
            backend = os.environ["CHAINMAN_TEST_OPENPGP"]
            key = str(Path(keystore) / "fixture.pgp")
            subprocess.run(
                [
                    sq,
                    "--home",
                    keystore,
                    "key",
                    "generate",
                    "--shared-key",
                    "--no-userids",
                    "--without-password",
                    "--cannot-encrypt",
                    "--cannot-authenticate",
                    "--profile",
                    "rfc9580",
                    "--cipher-suite",
                    "cv25519",
                    "--output",
                    key,
                    "--rev-cert",
                    str(Path(keystore) / "fixture.rev"),
                ],
                check=True,
                capture_output=True,
            )
            certificate = subprocess.check_output(
                [
                    sq,
                    "--home",
                    "none",
                    "keyring",
                    "filter",
                    "--experimental",
                    "--to-cert",
                    key,
                ]
            )
            subprocess.run(
                [sq, "--home", keystore, "key", "import", key],
                check=True,
                capture_output=True,
            )
            (self.root / release_approval.CERTIFICATE).write_bytes(certificate)
            (self.root / "code").write_text("candidate")
            self.git("add", release_approval.CERTIFICATE, "code")
            (self.root / "payload").mkdir()
            (self.root / "payload/package.json").write_text(
                '{"name":"example","version":"1.0.0"}'
            )
            (self.root / "plan.json").write_text('[{"directory":"payload"}]')
            policy = Policy(
                "github-actions",
                "example/project",
                ".github/workflows/verify.yml",
                "refs/heads/main",
                ("test",),
                "fixture-{runId}-{runAttempt}",
                "next",
                True,
            )
            with patch.dict(
                os.environ,
                {
                    "SEQUOIA_HOME": keystore,
                    "CHAINMAN_RELEASE_SQ": sq,
                    "CHAINMAN_RELEASE_OPENPGP": backend,
                    "CI": "",
                    "GITHUB_ACTIONS": "",
                },
            ):
                release_approval.sign(self.root, policy, "plan.json")
                self.git("add", release_approval.APPROVAL)
                tree = self.git("write-tree")
                statement, signer = release_approval.check_approval(
                    self.root, tree, policy
                )
                self.assertEqual(statement["repository"], policy.repository)
                self.assertNotEqual(
                    signer["primaryFingerprint"], signer["signingFingerprint"]
                )
                with self.assertRaisesRegex(ValueError, "expected fingerprint"):
                    release_approval.check_approval(self.root, tree, policy, "0" * 64)
                (self.root / "code").write_text("changed")
                self.git("add", "code")
                with self.assertRaisesRegex(ValueError, "repository and tree"):
                    release_approval.check_approval(
                        self.root, self.git("write-tree"), policy
                    )
