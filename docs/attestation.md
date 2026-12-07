# Artifact attestation and npm publication

Attestation is optional. Its pinned runtime is loaded only by these commands:

```sh
just chainman attest create path/to/manifest.json
just chainman attest verify path/to/manifest.json --run RUN_ID
just chainman npm-publish path/to/manifest.json --run RUN_ID
```

The first implementation supports public `github.com` repositories, GitHub-hosted
runners, and a direct signing workflow on an explicit branch, triggered by `push`
or `workflow_dispatch`. Unsupported providers fail explicitly. The `attest`
commands accept generic subjects; `npm-publish` adds npm-specific checks and
manual registry upload. Future providers can implement the same boundary without
changing project command names. GitLab is not implemented yet.

Python owns policy, verification, and publication orchestration. A small strictly
typed Node adapter uses the pinned Actions signing SDK and npm's native metadata
normalization. The optional runtime installs only production dependencies; its
compiler and test fixtures stay in the build environment.

Declare the expected identity in `chainman.toml`:

```toml
[attest]
provider = "github-actions"
repository = "example/project"
workflow = ".github/workflows/qualification.yml"
ref = "refs/heads/main"
required_jobs = ["test", "sign"]
artifact_name = "qualified-release-{runId}-{runAttempt}"
tag = "next" # Required only for npm publication; currently the supported tag.
```

Job names support `*` and reusable-workflow prefixes. Every job in the selected
attempt must succeed; during creation only the current signing job may still be
running. Reserve the signing job for the end of qualification. The built-in
`attest` execution profile cannot be replaced by a project profile.

The project supplies a versioned manifest of its own expected files:

```json
{
  "version": 1,
  "sourceCommit": "0123456789012345678901234567890123456789",
  "artifacts": [{
    "path": "example-1.0.0.tgz",
    "subject": "pkg:npm/example@1.0.0",
    "digest": {"sha512": "<128 lowercase hexadecimal characters>"}
  }]
}
```

Paths are relative to the manifest, contained, regular, and free of symlinks.
Version 1 uses SHA-512. Creation recomputes each digest, signs one subject per
standard Sigstore bundle with the public Actions SDK, registers it with GitHub,
and saves `<path>.sigstore.json` beside the file. A manifest can explicitly name
its bundle with `attestation`. Upload only those bundles under the configured
attempt-specific artifact name. The signing job needs `contents: read`,
`actions: read`, `id-token: write`, and `attestations: write`, with `GITHUB_TOKEN`
available to the command. Other jobs need no signing permission.

Verification downloads bundles from the selected run attempt. It authenticates the
exact saved bundles with pinned `gh`, including source commit/ref, direct signer,
public repository, hosted runner, run, and attempt. Downloaded manifests and
package archives never determine the expected subjects or bytes.

For publication, a project wrapper should require a clean checkout, snapshot its
committed files, pack them without lifecycle scripts using its pinned packer, and
derive this manifest from those local archives. The manifest's commit must equal
the successful run's commit, and every local digest must match a signed subject.
Chainman freezes those local bytes, preflights every package and registry version,
then uploads exact archives with pinned npm and saved `--provenance-file` bundles.
Each packed manifest's npm-normalized `repository` must identify the configured
signing repository, including matching owner and repository case. Monorepo `directory`
metadata does not change that identity.
It rejects CI publication, private packages, conflicting tags, unsupported
registries, and `publishConfig.provenance: true`, which conflicts with supplying
the saved bundle. All packages pass these checks before registry access or uploads.
Registry readback checks bytes, provenance, and `next`; a repeated
command can reconcile a partial upload. npm authentication remains local.

Project Actions results, this input manifest, and standard bundles are sufficient;
there is no additional release receipt or bundle index. An npm dry run does not
exercise upload or prove public-registry provenance acceptance.

## Publisher approval before packaging

Projects can set `publisher_signing = true` in `[attest]` to require a
maintainer signature in addition to workflow provenance. Commit a single
Minisign 2 SLH-DSA public key at `release-signing.pub`. Generate a project
key with `minisign -G -p release-signing.pub -s /path/to/project.key`.
Keep the secret key outside the repository. Set
`CHAINMAN_RELEASE_SIGNING_KEY` to its path when signing.

Stage the candidate files, including generated release files. Prepare the
exact package payload directories before producing archives, including
resolved dependency versions, the package manifest and executable modes.
Supply a JSON plan containing one `{"directory":"path/to/payload"}` entry per
payload. Directories and the plan are relative to the project root.

```sh
CHAINMAN_MODE=host-nix just chainman release-approval sign .verification/pack-plan.json
```

The command checks that the selected secret key matches the staged public key
before signing. An encrypted key may prompt once to check the public key and
again to sign. The command verifies the signature before writing either output.
Commit `release-approval.json` and
`release-approval.json.minisig2` with the candidate. Keep both outside the npm
payload. The SHA-512 source inventory covers sorted raw Git paths, modes, and
blob digests, including the public key. It excludes the approval and its
detached signature. The approval also covers each exact npm package subject
and the package paths, executable bits, and SHA-512 file digests.

Set `CHAINMAN_RELEASE_SIGNER_FINGERPRINT` independently of the candidate in the
release workflow and publisher environment. Use the full SHA-256 fingerprint of
the 32 raw public key bytes, which the signing command prints. Verify the committed approval
before packaging and run the existing publish commands afterwards.

```sh
just chainman release-approval verify --signer "$CHAINMAN_RELEASE_SIGNER_FINGERPRINT"
```

Both `attest create` and `npm-publish` require the approved commit and complete
archive inventory to match when publisher signing is enabled. PR and
development builds can run their normal checks before enrolling a signing
key. Release qualification and upload require real approval.

The [consumer CLI](../nix/npm-verify/README.md) checks the npm registry tarball,
registry signature, Sigstore attestations, and Git source inventory against the
publisher's committed approval. Its optional `--signer` flag enforces a known
SHA-256 public key fingerprint.

To release the verifier itself, stage the source candidate and its publisher's
`release-signing.pub` in the Chainman repository. Set
`CHAINMAN_RELEASE_SIGNING_KEY`, then run `just npm-verify-sign`. Stage both
approval files and commit. Set
`CHAINMAN_RELEASE_SIGNER_FINGERPRINT` independently in the repository's Actions
variables. A push to public `master` that changes the approval starts the npm
verifier workflow. The workflow can also be dispatched on `master` at the exact
signed revision. It tests, rebuilds, verifies and attests the tarball.

From a clean local checkout at the qualified revision, authenticate GitHub CLI
and npm and set the same trusted fingerprint in the environment. Run
`just npm-verify-publish RUN_ID` to verify the qualified run and publish to `next`.
