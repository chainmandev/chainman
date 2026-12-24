# chainman alpha: rolling Git snapshots

chainman coordinates project-owned environments, setup, services, caches, and
verified updates. Host Nix is the default; container Nix is supported explicitly.

Consumers commit a small justfile recipe, a full Git SHA in `chainman.lock`, and
their own configuration. The selected Git revision supplies all implementation.
Ordinary launches stay pinned; no global installation or GitHub release is required.

For a new or empty directory, use
`just init DEST` from a disposable checkout to select the public default branch.
Pass an explicit full SHA to reproduce a particular runtime. Initialization makes
an initial Git commit unless `--no-git` is selected; setup and verification follow. Existing repositories use the manual adoption guide.

Runtime updates select the current default-branch SHA without a maturity delay,
then run reconciliation and the complete project gate in an isolated candidate.
The SHA stays frozen through failure and resume. Project dependency updates retain
their configurable 30-day policy. Successful updates commit by default; preview
and no-commit modes remain available.

Both update commands accept `--force` to apply after an ordinary project verification
failure, or the separate `--no-verify` option to skip the project gate. Both work
on resume. Results distinguish `"forced"` from `"skipped"`; resolution, eligibility
audits and transaction integrity checks remain mandatory. Consent is not retained
for later retries. See [update controls](updates.md).

Temporary security age exceptions are removed from TOML during verified dependency
updates once all resolved artifacts in the audited scope are mature and safe, or
the dependency has disappeared. Cleanup retains the original policy as transaction
authority and does not maintain a second inventory of historical security floors.
See the [exception lifecycle](updates.md#temporary-security-exceptions).

Security age policy supports version-scoped package floors and exact Nix and
artifact approvals. Policy reports expose inherited and shadowed declarations and
offer read-only evidence checks. Vulnerability report schema 2 fails incomplete or
empty selections and requires exact reviewed versions for JavaScript advisory
waivers. Upgrade the runtime before using these fields; migrate old package-wide
waivers using the [audit guidance](recipes.md).

pnpm advisory audits check the selected profile's manager version outside the
project and enforce an exact `packageManager` pin when present. They leave the
project lockfile unchanged and send only project dependencies for advisory checks,
without downloading another package manager.

`VERSION` is descriptive package metadata. Expect interface changes during alpha;
review candidate changes and preserve each project's acceptance criteria.

## Development workflow improvements

- Host-Nix mode is now the default; it needs Nix 2.24 or newer and no container
  engine. To keep running in Docker or Podman, set `CHAINMAN_MODE=container-nix`.
  A missing Nix still fails with guidance and never switches modes.
- `just chainman scratch-run TASK` runs a task against a disposable Git copy of
  the project: HEAD's commit with your tracked changes and untracked, non-ignored
  files left uncommitted, or a clean HEAD with `--committed`. The copy enters through its own pin and setup
  with the environment recorded at entry. Tasks declare `scratch_runs = true`
  to call it; copies share the update-candidate retention. See
  [scratch copies](configuration.md#scratch-copies).
- `just chainman ci-prune --apply --sudo` frees disk on GitHub-hosted Linux runners
  by deleting the preinstalled SDKs a project lists in `[ci] disposable_sdks`. The
  list now also accepts `chromium`, `codeql`, `hosted-go`, `hosted-pypy`,
  `hosted-ruby`, `julia`, `powershell` and `swift`, and `haskell` also removes
  `/usr/local/.ghcup`. See
  [freeing hosted runner disk](runtime.md#freeing-hosted-runner-disk).
- Nested `just chainman` commands started through Node, pnpm or another wrapper
  that closes inherited descriptors no longer fail with "Bad file descriptor".
  They take their own storage leases, as they already did for operation leases.
  This includes update steps that query versions through such a wrapper.
- Project updates now use the discovered GitHub token and the Git protocol as
  documented; only queries did before. Annotated release tags resolve to their
  commit instead of failing.
- Docker Hub image updates work again for repositories with more tags than it
  lists without an account. They read the list from both ends and check its count.
- An update may write new service images into an included configuration file while
  security exceptions exist. All other workflow and policy settings stay fixed.
- Service tasks no longer fail on unrelated services: only the requested closure
  needs its container engine and environment references. Unpreparable other
  services are left out of the shared controller templates.
- Update and query commands make fewer GitHub REST requests. Tags resolve through
  the Git protocol. Commit times, annotated tag targets and immutable release
  metadata are cached across runs. A `/rate_limit` preflight stops exhausted runs
  early with the reset time. GitHub tokens now also come from `GH_TOKEN`, `gh auth
  token` or a Git credential helper. Lookup is read-only and non-interactive, and a
  rejected token continues anonymously. Opt out with `CHAINMAN_GITHUB_CREDENTIALS=off`.
- Each top-level run exports conservative `CHAINMAN_JOBS`, `CHAINMAN_LANES` and
  `CHAINMAN_JOBS_PER_LANE` hints (`CHAINMAN_PARALLELISM=aggressive` opts in), plus a
  free 100-port `CHAINMAN_PORT_BASE` block in host-nix mode, chosen outside the
  OS ephemeral port range so outgoing connections cannot occupy it. Nested commands inherit
  them; see [run-wide parallelism](configuration.md#run-wide-parallelism).

- Compatible Cargo updates now preserve valid aliases of different major-version families while retaining selected-pin and exact artifact checks.

- Nested task wrappers can reuse a verified environment through
  `bootstrap/reenter.sh` while retaining setup admission and leases.
- Profile `inputs` cover imported Nix modules and toolchain pins. `setup-status`
  names changed, added, and missing files after a readiness record is refreshed.
- Foreground service workflows stream logs and watched-build status. Inspect
  saved logs with `just chainman services-logs --follow`; detaching does not stop services.
- Standalone preview tasks can publish loopback ports selected by declared
  environment variables. See [services](services.md) for the complete example.

## Shared Git hooks and package-manager setup

Complete `just setup` installs the optional worktree-owned lefthook preset.
Pre-commit formats only staged content, preserving unstaged edits; pre-push scans
all outgoing source history using pinned upstream Trojan Source detection.
Projects declare small formatter environments and compose their own checks.
`just setup --no-hooks` prepares disposable/CI workspaces without Git hooks.
The `pnpm = true` setup declaration validates the profile's exact manager version,
installs frozen dependencies and checks readiness without downloading another pnpm.
See [Git hooks](hooks.md) and [configuration](configuration.md).
