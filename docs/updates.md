# Verified dependency updates

[Guide index](README.md) · [Getting started](getting-started.md) · [Troubleshooting](troubleshooting.md)

For automation that needs dependency output without applying it, use
[`deps-update --export-candidate DIR`](candidate-exports.md). It preserves accepted
bytes before verification, including when verification fails.

`just chainman deps-check` validates the configured adapter names and
ordered update steps without resolving dependencies, running hooks, or requiring
a clean Git checkout. It accepts the same selection arguments as the resolver,
for example `deps-check --targets core`. Every declared resolution step is checked,
including adapters that are not selected. Use it when testing generated consumer
configuration against the pinned runtime. This is a configuration contract check,
not dependency eligibility auditing or application verification.

`just chainman deps-update` selects current eligible stable **project dependency**
releases, including majors, with a configurable 30-day maturity window. Resolution and verification run in a
disposable checkout. The host launcher sequences preparation, resolution,
inspection, verification and finalization; it needs neither host Python nor a
container-engine socket inside project containers. `mode=dry-run` stops before applying
the verified changes. `commit=off` applies them without committing, for a coordinated
checkpoint. Untargeted updates and `targets=all` include the chainman runtime pin,
and its explicitly declared generated copies. The bootstrap recipe is unchanged. Explicit application targets
retain the runtime pin; `--skip-chainman` also selects project-only updates.
`just chainman chainman-update` updates only the runtime pin and its declared copies.
Runtime selection happens before project resolution. Resolution, reconciliation
and verification use the selected candidate runtime; the original checkout keeps
its previous runtime until the combined candidate has passed verification.
The chainman source repository has no self-pin and updates only its declared tools.
Runtime selection resolves the public repository's advertised default branch to one
exact SHA, without a version or age filter. It advances when the current pin is an
ancestor of that snapshot, and retains a newer pin when the public default is its
ancestor. Divergent histories fail and require an explicit runtime revision or
history reconciliation. Git ancestry uses complete verified objects, independently
of persistent cache configuration. An identical SHA retains normal no-change handling;
`VERSION` does not determine update order.
Missing or inconsistent Git information fails explicitly. `--skip-chainman` remains
available for project-only updates. Missing project dependency eligibility evidence
is still an error, never an implicit exemption.

Checkpoints retain the resolved runtime selection when resumed, regardless of later
CLI defaults. A failed runtime preparation can be explicitly retried with `resume=`
while the candidate still matches its original contents. Selection is saved before
fetching, so an interrupted download also retries the same SHA. After preparation succeeds,
resume retains that runtime, verifies its exact Git objects, and
re-audits/reverifies the candidate without rerunning project resolution.
The resumed evidence checks hold a candidate operation through exception
retirement so nested package queries can use the selected toolchain.

## Which tools does an update own?

Repository tooling belongs in the dependency inventory, alongside application
libraries. Its installation source determines which adapter updates it:

| Tool source | Update owner |
| --- | --- |
| Project Nix environment, including its Git and SDK packages | The project's `nix` adapter updates its declared input locks. |
| Independently pinned package-manager or SDK artifact | A declared source/artifact adapter selects the eligible artifact; `toolchain` probes reconcile its version with project manifests. |
| chainman's built-in tools and container image | chainman's maintainer `just deps-update` workflow; consumers acquire qualified changes through their runtime SHA. |
| Caller-installed Git, just, Nix, Docker or Podman | The developer or system administrator; chainman does not replace global prerequisites. |

A Nix lock refresh does not rewrite a project's package-family selector such as
`pkgs.pnpm_10`. Document compatibility holds and review them explicitly; use an
independent source pin when a tool should advance separately from Nixpkgs.
Toolchain version reconciliation does not infer or remove arbitrary constraints
in a flake.

If a toolchain version probe fails while Nix builds the selected environment,
look for the first `nix log /nix/store/…drv` hint. Run it on the build host to
identify the failing dependency. The probe keeps the rest of the captured
output private.

For targeted Nix updates, explicitly group the adapters that must remain in sync.
For example, a consumer with Nix-supplied pnpm and Flutter adapters can declare:

```toml
[updates.target_groups]
nix = ["nix", "pnpm", "flutter"]
```

Here `just chainman recipe deps-update-nix` selects the Nix refresh, the `pnpm`
toolchain adapter that reconciles `packageManager`, and the `flutter` adapter that
reconciles SDK-bound Pub locks. The named adapters must already be declared, with
Nix resolution before toolchain reconciliation and package resolution. Ordinary
JavaScript dependency selection and Actions updates remain separate targets.

A group may intentionally reuse an adapter's name, as above; that target then
selects the group. Use a distinct group name if bare adapter selection should
remain available. Chainman does not infer these relationships from adapter names
or automatically expand unrelated targets. An ungrouped Nix-only refresh that
changes pnpm can otherwise fail frozen setup because the old `packageManager`
pin no longer matches the profile. Include any package resolver needed to migrate
its lock format when changing package-manager generations.

Inspect ownership and policy before refreshing:

```sh
just chainman deps-coverage
just chainman deps-policy-report
```

Coverage means a dependency has an update owner, not that its installed version is
current. The default 30-day window is a **minimum release age**, not an update
schedule or a maximum pin age. Run verified updates regularly; setup, hooks and
ordinary launches intentionally keep the committed pins. Explicit-only targets
also remain unchanged unless selected.

## Verification and recovery

Schema 3 consumers declare `updates.verify_task = "verify"` (or another finite
task). The launcher runs that ordinary task against the candidate's updated Nix
lock and verified runtime. Its setup groups, service readiness, container namespaces
and cleanup are identical to an ordinary task invocation. Start updates through the
host launcher, including on container-only machines, outside an active project
container. Legacy command/module verification remains available for schema 1.

Projects with mutually exclusive service configurations can instead declare
`updates.verify_tasks = ["verify-postgres", "verify-spanner"]`. The host launcher
runs each finite task in order and releases its service claims before the next
task starts. This differs from one task's `depends_on`, whose service graph is
acquired together. The first failure stops verification and preserves the
candidate; by default all tasks must pass against the same frozen candidate before apply.
Update verification is noninteractive and receives closed input (`/dev/null`).
Declare exactly one verification form.

Resolvers and verifiers can write the disposable checkout, but only trusted runtime
phases mount the private transaction metadata and original checkout. Candidate
launches use a separate read-only export of the original configuration, runtime
pin and verified source. Resolution and reconciliation cannot replace the runtime,
forwarded environment policy, host mounts or service declarations used by their
next launch. Candidate launches receive a dedicated writable directory through
`CHAINMAN_WORKSPACE_TRANSACTION_ROOT` for workspace tools that require atomic
sibling staging. The root is ignored inside the candidate checkout, so staged
files and their destinations remain on the same rename domain even in container
mode; the private control directory and original checkout remain unavailable. It
exists only for the retained update transaction and is removed with it after
success. The candidate
Git directory is mounted read-only, and its metadata never selects host administrative
mounts or signing policy. Automatic Git maintenance is disabled in disposable
checkouts so concurrent inspection cannot race packfile replacement. Inspection
freezes the allowed candidate files before verification and exports a bootstrap from
the verified runtime for host execution; it never executes the candidate's mutable
justfile on the host. Finalization checks the original HEAD, index and raw source
snapshot again before applying anything. By default, a resolver failure, verification failure,
out-of-scope change or concurrent original edit leaves the original unchanged and
preserves the candidate under the host's chainman update cache for inspection.
Candidate source changes during verification are failures. Failures while applying
or committing already verified files preserve the resulting files/index for review.
Each destination's raw contents and full mode are checked again immediately before
writing or deleting it. A detected edit to a later output stops application and
preserves that edit together with any earlier completed writes.
No reset, stash, push, background updater or automatic retry is involved.
Staged formatting also compares the complete resulting index against the verified
selected bytes/modes plus the original unrelated staging. A clean filter or ignored
executable-bit change that produces a different staged result fails and preserves
the files and index for inspection.
Registry metadata responses are bounded to 64 MiB, including complete package
histories; a larger response fails explicitly rather than dropping release evidence.
Crates.io API requests are serialized within each process with a conservative
one-second gap after each response, including retries and fresh reads, following its
[data-access policy](https://crates.io/data-access). This preserves spacing even if a
thread pauses just before sending; response time adds to the interval between requests.
Cached reads and separate sparse-index/CDN hosts do not incur that delay. This is
process-local pacing, not an aggregate limit across projects or machines sharing an
IP address; run large API update lanes serially when they share that allowance.
Registry requests retain three attempts and a 30-second network timeout per attempt.
Retryable HTTP failures honor valid `Retry-After` seconds or HTTP dates using current
UTC, with a maximum 60-second wait. Longer valid waits fail explicitly rather than
retrying early. Missing or malformed hints use the existing one-/two-second backoff.
Interrupted waits propagate; exhausted requests fail without cached substitute evidence.
`--message TEXT` supplies the verified commit's message. Native callers can use
`--json` for exactly one schema-1 JSON result on stdout, with command output on
stderr. The result includes `changed` (an array of project-relative paths), `commit`
(an identity or null), and `verification`; previews additionally include `preview`.

Use `--force` to apply an update despite a failing project verification command:

```sh
just chainman deps-update --force
just chainman chainman-update --force
just chainman deps-update --force resume=/absolute/transaction/directory
```

Verification still runs. A forced update returns success after applying its files
and committing unless `commit=off` is selected. Its JSON result reports
`verification: "forced"` and `verification_exit_code`, and stderr identifies the
override. A passing gate still reports `"passed"`. Dry runs remain non-applying.
`--keep-going --force` can accept a completed sweep with failed gates while retaining
its report; an interrupted or aborted sweep still stops. Resolver and dependency
eligibility failures, candidate source/Git mutations, concurrent original edits,
and signing or application errors remain failures. `--force` is explicit for each
invocation and is never remembered by a retained candidate; repeat it when resuming.
It does not combine with formatting or detached candidate export. In the chainman
source checkout, the corresponding command is `just deps-update --force`.

Use the separate `--no-verify` option to skip project verification entirely:

```sh
just chainman deps-update --no-verify
just chainman chainman-update --no-verify
just chainman deps-update resume=/absolute/transaction/directory --no-verify
```

The result reports `verification: "skipped"`, with a warning on stderr and no
verification exit code. A transaction without changed files still reports
`"no changes"`. Resolution, reconciliation, dependency eligibility audits, output
scope and source/Git integrity checks still run. Preview and no-commit controls
keep their usual behavior. `--no-verify` skips an aggregated gate too, including
when a resumed candidate remembers `--keep-going`. It is mutually exclusive with
`--force`, cannot combine with formatting or detached candidate export, and must
be explicit on every invocation. In the source checkout use
`just deps-update --no-verify`. These options affect consumer or source updates;
they do not change Chainman's publication qualification requirements.

Tracked submodules remain frozen, read-only inputs. Uninitialized submodules stay
empty; chainman never fetches them. Initialized inputs must match their recorded
commit, index, raw source bytes and executable modes, without hidden index flags
or untracked files. A preview copies only each current commit and source tree into
an independent shallow repository, without old objects, remotes, configuration or
hooks. It preserves nested submodules by the same rules. Submodule source, pin,
initialization and `.gitmodules` changes require a separate transaction, even when
the project's output patterns contain a wildcard.

The minimal starter declares its project-owned Nix inputs. The larger repository
examples demonstrate ecosystem adapters and module manifests. Explicit constraints require reasons;
security maturity exceptions need a narrowly scoped advisory, minimum safe version
and expiry. [Temporary security exceptions](#temporary-security-exceptions) are
removed from TOML by a successful update once the audited dependency no longer
needs the age bypass. Nix branch pins use commit age; container image pins use the registry
update time bound to the manifest digest. Baseline artifacts do not retrospectively
become release-age-qualified. Newly selected artifacts require eligibility evidence.
Docker Hub discovery retains dated legacy tags whose digest is absent. An unselected
legacy tag cannot block a newer eligible image; a selected tag without a digest fails
instead of falling back. Missing dates and malformed nonempty digests remain errors.
Public Docker queries require a digest for the exact selected or requested record.
Toolchain changes force fresh environment entry before resolution and verification.
The runtime image is updated together with chainman; consumer Nix inputs and workflow
revision pins remain project-owned update targets.

Projects declare shared adapters and ordered application hooks:

```toml
[updates]
minimum_age_days = 30
profile = "default"
verify_task = "verify"
outputs = ["nix/flake.lock", "package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "generated/labels.json"]
targets = ["assets"]

[updates.adapters.nix]
adapter = "nix"
inputs = [{ directory = "nix", input = "nixpkgs", repository = "NixOS/nixpkgs", branch = "nixos-unstable" }]

[updates.adapters.javascript]
adapter = "javascript"
directory = "."
profile = "default"
manager = "pnpm"

[[updates.steps]]
resolve = "nix"
[[updates.steps]]
resolve = "javascript"
[[updates.steps]]
targets = ["javascript", "assets"]
commands = [["node", "scripts/generate-labels.mjs"]]
```

Nix inputs default to `selection = "git"`, which selects a mature commit from
the declared branch's ancestry. That commit need not have been published as a
channel. For official NixOS/nixpkgs channels, opt into publication selection:

```toml
[[updates.adapters.nix.inputs]]
directory = "nix"
input = "nixpkgs"
repository = "NixOS/nixpkgs"
branch = "nixos-unstable"
selection = "published-channel"
```

This selects the latest official release whose channel publication and source
commit both meet the minimum age. Supported branches are `nixos-unstable`,
`nixos-unstable-small`, `nixpkgs-unstable`, `nixos-YY.MM`, `nixos-YY.MM-small`, and
`nixpkgs-YY.MM-darwin` for May/November releases. The resolver reads the complete,
bounded official release index, binds its release name and publication date to
the immutable `git-revision` artifact and its HTTP modification date, and checks
the full commit's declared repository/branch relationship. Missing, inconsistent,
or incomplete evidence fails. The final lock still uses the Git commit timestamp
and independently verified Nix content hash; results record `channel_publication`
and `channel_release` separately.

Publication selection does not retain a newer unpublished baseline through the
Git mode's timestamp comparison. Security revision floors still apply: a mature
published descendant may replace an approved revision; otherwise the exact
approved revision must itself have an official publication, with an unexpired
exception when either age is below the minimum. Publication is evidence of a
channel release, not a guarantee that every package is available in a binary cache;
normal project environment preparation and verification remain required.

Source inputs declared with `flake = false` can use the same Nix adapter. Declare
`tag_pattern` instead of `branch` to select the newest eligible official stable
GitHub release, including the normal `github:owner/repository` constraints and
version exceptions. Both release publication and its immutable commit must meet
the age policy. A newer branch baseline cannot override explicit release selection.
Results retain `release_publication`, `release_tag`, and `release_version`; GitHub
lock entries still use the commit timestamp for `lastModified`.

```toml
[[updates.adapters.nix.inputs]]
input = "openssl"
repository = "openssl/openssl"
tag_pattern = '^openssl-(?P<version>\d+\.\d+\.\d+)$'
url_template = "https://github.com/openssl/openssl/releases/download/{tag}/openssl-{version}.tar.gz"

[[updates.adapters.nix.inputs]]
input = "botan"
repository = "randombit/botan"
tag_pattern = '^(?P<version>\d+\.\d+\.\d+)$'
release_provider = "botan"
url_template = "https://botan.randombit.net/releases/Botan-{version}.tar.xz"
```

Omit `url_template` to keep a GitHub source archive. An explicit template selects
an official release asset and requires a `tarball` lock entry. Templates permit
only `{tag}` and `{version}`; GitHub assets require `{tag}` and the declared
repository's release download origin. Botan's narrow provider reads dated official
release notes because that project does not publish GitHub release records. Its
date-only publications use the end of the UTC day conservatively, and only its
official versioned `.tar.xz` archive is accepted. Release archive locks preserve
the archive's own `lastModified`, independently checked with its Nix content hash;
that timestamp never substitutes for release publication evidence. All inputs in
one lock should share one Nix adapter so they resolve in a coordinated invocation.

`just chainman deps-update targets=javascript,assets` selects these
targets. For JavaScript, `--policy compatible` preserves original caret/tilde and
complex dependency ranges, including their lower and `0.x` compatibility bounds.
Simple exact versions are update templates bounded by the original version's caret
range; held versions and explicit policy/override constraints remain stricter.
Final declarations preserve their original range form, with only a simple version
advance within that bound; reconcile other declaration changes separately.
Selection, fallback and final lock audits use the original recorded requirements.
The default is `aggressive`, subject to every explicit constraint. `--target-policy name=compatible`
sets an individual target's mode. `updates.target_groups` maps aliases to target
lists. Command-only targets are declared in `updates.targets` and require a matching
command step. An adapter with `explicit_only = true` is excluded from default and
`all` selection; select it by name or a declared group. This is useful for optional
SDK source refreshes that require additional upstream evidence. Hooks receive JSON `CHAINMAN_UPDATE_TARGETS` and
`CHAINMAN_UPDATE_POLICIES`, plus the frozen `CHAINMAN_UPDATE_AT` timestamp.

Publication times are validated against host UTC when immutable artifact and release
evidence is constructed. This metadata-observation clock is separate from both HTTP
receipt time and the frozen update timestamp. Releases published after the update
timestamp remain ineligible, including with a zero-day age window or an exact security
exception. Later observations and cached evidence never advance the release-age cutoff
or the timestamp used to check exception expiry.

Adapters snapshot their original identities before any mutation. Nix steps precede
toolchain synchronization, which precedes package resolution. Each command enters
the current Nix profile afresh. Reconciliation finishes before all selected adapters
audit the final identities; the surrounding transaction then freezes, verifies and
commits those exact files. Verification must report drift, never regenerate and retry.

Supported adapters are `javascript` (pnpm/npm), `rust`, `python`, `go`, `flutter`,
`swift`, `gradle`, `actions`, `oci`, `nix`, `toolchain` and `artifact`. Package adapters accept a
project-relative `directory` (native adapters also accept `directories`) and a Nix
`profile`. Native `manifests` explicitly bound discovery; Gradle `catalogs` locate
version catalogs. Each adapter's optional `policy` adds scoped rules to the global
policy. A TOML `updates.policy_file` keeps larger policy tables outside the primary
configuration. Toolchain adapters probe Nix-supplied versions and synchronize
declared JSON/TOML/YAML pointers or exact regex pins only after dated release evidence
passes. Before Nix resolution, SDK snapshots record the actual tool version and
its immutable provider evidence. An unchanged version with identical pins and
artifact URLs, hashes and dates (or the same GitHub commit) may remain below the
age window. Changed identities require normal eligibility; constraints, safe
floors and exception expiry remain enforced. Final SDK audit probes the tools
again and refreshes registry observations. Application generators and
deployment-specific reconciliation remain hooks.

Swift discovery supports literal public GitHub `from:` and `exact:` release
requirements and contained literal local package paths, including named locals.
Compatible `from:` selection uses Swift's next-major interval, including
`0.63.2..<1.0.0`; aggressive selection may update the release literal beyond the
original interval. Native manifest evaluation must agree with the complete supported
declaration inventory and its source kinds. Automatic discovery rejects computed,
ambiguous, branch/revision and unsupported dependency forms. Existing explicit
Swift regex pins may instead own an exact argument's literal or a named `let`/`var`
initializer containing a stable version literal, optionally typed `Version` or
`PackageDescription.Version`. The URL argument may be a literal or a named constant.
The owning field, manifest, canonical repository and selected version must match the
complete native inventory. Unused or overlapping fields and unowned computed calls
fail explicitly. This bounded compatibility route rejects computed expressions,
range arguments and local paths. Local paths retain lexical
containment and symlink checks and are never treated as registry packages.

Swift resolution temporarily narrows selected direct releases to exact requirements,
then restores the intended public `from:`/`exact:` syntax and full file modes before
audit. Restoration only overwrites expected temporary bytes; conflicting changes
are preserved and reported. Selected direct versions and immutable identities must
survive native resolution and later hooks. Every actual remote lock artifact,
including transitives reached through local packages, retains the ordinary release
age, source/revision and package-policy checks. An impossible native graph fails;
local package support does not exempt its remote dependencies from audit.
The read-only Swift input guard follows the reachable contained local manifest
closure without adding those manifests to configured pin selection. Final audits
run a forced-resolved native dependency graph in a separate command-root scratch
cache under `TOOLCHAIN_WORK`. Its remote repository/version inventory must match
that command root's `Package.resolved`; descendant locks cannot substitute for it.
The frozen graph command may refresh repository objects: a shared cache populated
before an update can lack the newly locked commits. It keeps
`--force-resolved-versions`, and the input guard rejects any lock rewrite.
Native graph success alone does not prove lock completeness. An absent lock is
valid only for a complete all-local graph. Manifest closure, lock bytes and full
modes must remain unchanged by validation; unexpected changes are preserved and
reported. Native graph paths never replace lexical project-local source checks.


JavaScript `peer_exceptions` require an exact `manifest`, source package `source`,
`peer` package and nonempty `reason`. They exempt only that owning importer's
edge from peer-range syntax and membership checks, including transitive copies
in its final npm or pnpm graph. Peer names, containers and string values remain
validated; another importer does not inherit the exception. Use explicit package
constraints and real project verification to bound any replacement compatibility
contract. These exceptions never waive release age, artifact identity, direct
dependency constraints or security floors.

Actions release selection orders the complete GitHub Git tag advertisement before
consulting release metadata. A first-page release batch only saves requests; it
does not limit the candidate inventory. Remaining candidates use exact release-by-tag
metadata. An advertised tag with no published release (HTTP 404) is not selectable;
missing dates, contradictory positive release evidence, other HTTP errors, malformed
or incomplete ref framing, and the explicit response/ref bounds fail the update.
All released aliases of one version use the latest release/immutable-commit date
before maturity or security-exception retirement. Metadata for lower versions need
not be fetched after a higher compatible, safe, mature version is established.
When a configured version constraint, security floor or major hold is operative,
retaining a newer current SHA also requires its highest positively published version
identity to satisfy that limit. A proven incompatible current release yields to the
already qualified candidate; an unknown current version fails explicitly. A tracking
comment alone is not version evidence. Compatible unchanged baseline revisions keep
the existing age exemption.

An npm tool may instead declare `source_pin = { file = "nix/sources.json",
pointer = ["packageManager"] }`. That pointer holds exactly `version`, `url` and
`hash` strings. JSON, TOML and YAML are supported; the URL must be that release's
canonical npm tarball and the hash its registry SHA-256, SHA-384 or SHA-512 SRI.
The project's Nix derivation must consume these fields. chainman selects the latest
eligible stable source, writes the complete record, refreshes Nix, and only then
probes the binary and renders its normal `pins`. The default permits major updates;
the selected Nix derivation must support the release or verification fails.
`mode = "compatible"` bounds source candidates to the existing version's semver
caret range, before maturity and security-exception retirement are evaluated.
An unchanged source may retain its existing age only with identical pre-update
binary, mirrors and immutable registry evidence. New hashes require normal age
eligibility even at the same version. Final audit binds the exact selected source
record as well as the actual binary and registry evidence. Source documents must
be regular files inside the project; writes preserve unrelated fields and file
permissions and reject observed concurrent changes. Disable package-manager
self-switching so the declared Nix source remains the runtime authority.

For npm tools distributed as native optional packages, add `platform_packages`
to `source_pin`, mapping each supported Nix system to its npm package. For example,
`platform_packages = { x86_64-linux = "@sample/tool.linux-x64",
aarch64-darwin = "@sample/tool.darwin-arm64" }`. The source record then also holds
`platforms`, with one entry per declared system containing `package`, `version`,
`url` and `hash`. Each parent `optionalDependencies` entry must reference the exact
selected parent version, and the corresponding platform package must publish that
same version with a canonical npm tarball and a strong registry hash. Nix should
fetch the declared system's pinned tarball directly; running the parent installer
to download a native executable does not provide an immutable Nix source.

All declared platform artifacts participate in selection, publication-age checks,
retention and final audit, including platforms other than the current host. A
candidate's age is measured from its latest parent or platform publication. Native
source candidates never downgrade the existing version. Adding a platform or
changing its URL, hash or date requires normal eligibility; an unchanged parent
cannot grant a newly selected platform the existing-age exemption. The refreshed
Nix binary must still report the selected parent version on the current host.
Ordinary `deps-update` refreshes the complete platform record. Omitting
`platform_packages` preserves the original three-field source format.

Rust, Python and Flutter may adopt an initially missing lockfile, but their final
audit requires the resolved Cargo, uv or pub lock. A resolver or reconciliation
hook cannot turn a deleted lock into an empty artifact inventory. Go and Swift
retain their native rules for dependency-free projects that legitimately omit sums
or resolved pins.
The configured Go source adapter rejects retracted public requirements, including
unchanged direct and indirect requirements. Declared local modules are excluded.
In this adapter, unchanged historical checksum entries alone do not trigger
retraction or publication-age lookups; new checksum identities retain the full
retraction, age and hash audit. The configured adapter also distinguishes
retained graph metadata from source code when enforcing minimum versions.
An unchanged `/go.mod` checksum for a version older than every declared
requirement of that module may remain. Package constraints still apply. Every
source archive, requirement, new checksum, changed digest and module with no
declared requirement remains subject to the minimum version.
The legacy generic lock audit remains stricter
over existing checksum identities.

For the ordinary Rust `cargo update` command, selected direct dependency fields
are temporarily narrowed to their exact planned releases. Cargo still enforces
all parent ranges, features and target constraints. chainman then repairs newly
ineligible registry artifacts through conservative, source-qualified Cargo
`update --precise` attempts, trying eligible releases in descending order with a
default maximum of 64 repair attempts. A Rust adapter can explicitly set
`cargo_max_attempts` to an integer from 1 through 512 for a larger graph or a
smaller effort allowance. This setting is rejected for other adapters and custom
resolver commands, and invalid values fail before dependency selection or edits.
The budget counts native repair calls across every directory and search branch
in that adapter; initial ordinary `cargo update` calls do not consume it.
It is a finite effort bound, not a wall-clock deadline.
Recorded lockfile dependency edges prioritize ineligible
parents before the ineligible children they constrain, including paths through
eligible intermediates. Cyclic groups retain deterministic ordering and the same
bound; graph ordering never changes the eligible release set or native constraints.
If one precise attempt encounters a native version conflict, chainman can retry
that same version while also unlocking registry packages that share an exact
direct dependency with it in the same workspace. Eligible peers are included;
exact versions already chosen by earlier repairs in that workspace stay locked.
Other versions and independent workspaces retain their own search choices.
Unrelated packages, local paths and other registries are excluded. Cargo receives
the requested target first, followed by the peers in deterministic order. This
uses Cargo's current same-registry precise-hint behavior; the resulting target
must match exactly. Cargo can also consolidate duplicate versions without
materializing the requested version. chainman accepts that outcome only when the
old target disappears and the remaining identities for that package form a
nonempty subset of those already present in the same workspace, with identical
versions, sources and checksums. Complete package disappearance and new substitute
identities are rejected. A merge preserves earlier repair choices without freezing
other surviving versions; ineligible survivors must still be repaired. Every
resulting artifact receives the normal audit.
If Cargo nevertheless moves an earlier choice, that branch is still rejected.
Both individual and coordinated attempts count toward the same configured limit.
Native version conflicts may cause bounded backtracking;
unrelated native failures, missing evidence and unexpected input edits stop the
update. This is a bounded eligible-graph search, not a complete solver or a proof
of a globally newest dependency graph. Custom resolver commands keep their literal
behavior and the existing fail-closed audit; they receive no invented repair flags.

Temporary direct constraints change only existing selected fields, never add
synthetic transitive dependencies or source overrides. Public post-planning
manifest bytes and permissions are restored on completion and caught failures.
Only still-identical owned lock postimages may be rolled back; unexpected edits
are preserved and reported. Uncatchable termination has no restoration guarantee
and is never a successful or automatically committed update. Git transactions
retain the whole visible-project input guard. Non-Git public resolution guards
reachable local Cargo manifests, ancestor Cargo configuration, local `src`,
`build.rs` and explicitly declared target paths; this is not complete build-input
discovery. Source symlinks are recorded without following them; mutable manifests,
resolution configuration and owned lock paths must remain regular and contained.
The resolver does not run application build scripts.

Final audits retain the original exact-baseline, age, compatibility, security-floor,
exception and checksum rules. Later project hooks must preserve the selected Cargo
artifact graph in each declared workspace. Restoring public ranges does not rerun
Cargo update, and verification cannot repair or regenerate the frozen lock graph.

During Flutter resolution, selected direct dependencies are temporarily bound to
their exact eligible releases across all declared workspaces. If Pub selects a
newly ineligible transitive artifact, chainman tries eligible releases through
ordinary temporary root dependency constraints, with at most 64 native solver
states. Parent ranges and declared overrides remain authoritative; the repair
never adds a dependency override. Conflicts without an eligible native graph fail.
Public manifest ranges, comments and file permissions are restored after each
attempt. Unexpected manifest or override edits are preserved and fail the update.
After a successful repair, offline Pub resolution normalizes dependency roles
against the restored manifests and must retain the exact selected artifact graph.
The final lock audit still enforces publication age, constraints, security floors,
exception expiry and immutable evidence. Verification then uses that frozen graph;
temporary pins grant no audit exemption.

Pub discovery uses the effective native resolution group. A sibling
`pubspec_overrides.yaml` replaces each attribute it declares, including an empty
`dependency_overrides` or `workspace`; absent attributes keep their inline values.
Contained literal workspace members and member invocations share their overrides,
while independent adapter roots and packages used only as dependencies do not.
Duplicate workspace overrides, partial manifest selections, nested/glob workspace
forms and unsupported resolution/source descriptors fail explicitly. A member can use an effective
`resolution: null` to resolve independently.

Effective contained path and Flutter SDK dependencies receive no hosted lookup or
version pin. Their shadowed publishable ranges remain unchanged. Local package
names and target manifests are checked, and resolved lock sources must be present
and agree with the effective declarations. Only actual workspace members may be
omitted from their shared lock. Effective overrides require their resolved nodes
even when no ordinary dependency names them. Hosted overrides must retain the
selected name, version and pub.dev source in both native output and the final
post-hook lock; changing them to local or SDK entries does not bypass the audit.
Effective hosted overrides also keep their original bytes and permissions:
selection stays within that authoritative range and policy,
and resolution temporarily narrows only the owning override to the highest
eligible selected version. A numeric token in an override range is not treated as
an installed version to retain. The shadowed ordinary range is not pinned. A native
result that ignores that selection fails; an ineligible exact override cannot be
rewritten to escape the policy. Manifest, override and local-target manifest
changes remain guarded through resolution and the final post-hook audit.

Gradle resolution additionally visits every resolvable project and buildscript
configuration, requiring failures to stop the update. A root `dependencies` report
alone does not cover child projects. Kotlin's commonized C-interop artifact views
are optional inventories: a library that publishes no compatible variant may be
absent when the configuration has the full commonized-C-interop/klib/target
attribute contract. A strict copy excluding only those absent external variants
locks the matching artifact inventory, including transitive dependencies, and
must preserve the original matching artifacts. Read-only inspection requires
that inventory's existing lock state and verifies its checksums.
Missing coordinates or artifacts, ambiguous variants, and unfamiliar Gradle failure
shapes stop the update; ordinary configurations remain strict.
Exact `local_projects` coordinate-to-directory
bindings keep first-party composite/project dependencies out of registry selection;
each binding must remain inside the adopted project and contain its Gradle build
source. Gradle 8.3 or later reports actual build-tree identities and directories,
including included builds. Module substitutions must resolve to the exact declared
directory; undeclared and outside-project selections fail. After reconciliation,
an offline native inspection with strict locks and artifact verification repeats
that check without regenerating locks. Corresponding external lock or verification artifacts are rejected, so this
is not a publication-age exemption for artifacts from Maven Local or a registry.
The project owns its actual `includeBuild`/dependency-substitution configuration.

Maven versions use Maven ComparableVersion ordering, including qualified release
and build forms such as `.Final`, `-jre`, numeric AGP builds and Robolectric SDK
builds. Coordinates, URLs and filenames always retain the exact original version;
precedence equality does not equate their artifact identities. Comparison bounds
retain `>=`, `<`, `==`, `!=`, numeric wildcards and `~=` syntax; `===` and a bare
qualified version require the exact version string. Unknown qualifiers and
prereleases are excluded from automatic selection. Their exact unchanged baseline
artifacts can remain, with registry/checksum evidence and security constraints
still enforced. New or changed such artifacts require explicit project migration.
Compatible mode intersects the declared Maven constraints. A resolution-only
refresh of fixed SDK versions can declare their source files in `manifests`
without selectable `pins` or `catalogs`. This reruns Gradle without registry
version selection; the project can validate its resolved SDK identities in its
resolve task. The complete graph still undergoes the artifact, security and
publication audit.
Google Maven scope includes Android's `com.android` artifacts and the exact
`com.google.testing.platform` group used by AGP; unrelated Google groups remain
outside that scope. Cross-version Gradle variant files (for example Guava's
Android JAR selected through its JRE module) retain the locked component version
and the actual artifact URL. Reading such locks retrieves the official `.module`
document and requires its recorded SHA-256 before following a variant location.
Only a direct sibling version in the same official repository/package is allowed;
the target artifact still needs independent checksum and publication evidence.
Changed bytes at an unchanged Maven artifact identity are rejected even if the
repository now advertises the changed checksum with an old publication date.

JavaScript discovery includes workspaces, catalogs, aliases, scoped overrides and
actual resolved peer relationships. Registry peer aliases such as
`"native": "npm:@neutral/engine@^1"` look up the installed peer by its alias
and require both the named package and the declared version range. An optional
peer may be absent. A present peer must still match. Documented package/catalog/prefix constraints
remain effective during bounded resolution retries. Version-scoped overrides retain
their explicit compatibility ranges. Exact SDK-owned dependencies can be declared
as `held_dependencies` with a manifest, package and reason; changed artifacts still
require age and identity evidence. Registry and native lock audits cover transitive
artifacts as well as direct declarations. Expired security exceptions fail while
still needed; a mature constrained safe alternative disables an otherwise valid
age bypass. Physical TOML cleanup additionally requires the actual resolved
artifacts to be mature and safe, as described below. Retirement never exempts a
newly selected young artifact. While an exception is present, its security floor
also applies to mature and unchanged artifacts; peer constraints cannot force a
fallback below it. Existing npm prerelease identities
may remain only with unchanged registry artifact evidence and valid constraints.
Stable candidate selection never introduces a prerelease.
An existing deprecated npm artifact may also remain only with the same locked
identity and matching current registry hash/URL evidence. Deprecation never admits
a new or changed artifact, including through a security maturity exception. Its
metadata remains available to audit unchanged direct and transitive dependencies;
constraints, safe floors, peer compatibility and exception expiry still apply.
The JavaScript evidence cache retains the complete version inventory, publication
dates, artifact identities and dependency/peer ranges. It discards unrelated parsed
release manifest payloads after validation so transitive checks do not accumulate every
historical README, script and development dependency declaration. This does not
change registry transport limits or eligibility rules.

A common `updates.constraints["npm:name"]` rule's `range` may also be a nonempty
array of range strings; every member must match. Shared peer scopes use this
conjunction directly instead
of expanding combinations of alternatives. Each range keeps its own prerelease
rules. Arrays are limited to 128 members, 128 total `||` alternatives and 65,536
characters; malformed members fail even when another member already rejects the
version. Scalar ranges retain their existing behavior, and other providers require
scalar ranges. The same conjunction governs selection, artifact audits and security
exception retirement. The separate `javascript` catalog, package, prefix and
override policy rules continue to require scalar ranges.

For centrally governed pnpm projects, `reconcile_policy=true` applies
`javascript.catalog_constraints`, `package_constraints` and `override_constraints`
before solving. Each rule contains a `range` and `reason`. Default catalog rules
replace direct registry declarations with `catalog:`; explicit named catalog and
local workspace references remain intact. Per-manifest rules retain intentional
range exceptions. Final audit checks the same declarations for drift.

Override rules also accept registry alias replacements such as
`npm:@neutral/replacement@^1.0.0`. Reconciliation preserves the complete replacement
and parent selector; selection and lock auditing use the canonical replacement
package and decoded version range. Malformed or remote aliases fail, and this
does not relax numeric catalog, package or prefix compatibility rules.

Version-bound patches retain an existing locked release admitted by the
dependency declaration, even when that release is above the declaration's range
floor. A patch for one major does not constrain unrelated declared majors of the
same package. Patch selectors and bytes remain unchanged during an update;
upgrading a patched release requires an explicit patch migration.

Policy reconciliation writes pnpm overrides to `pnpm-workspace.yaml`, which is
supported by current pnpm 10 and 11 releases. It moves existing root
`package.json` pnpm overrides there, preserving selectors outside the configured
rules and other pnpm settings. Equal duplicates are coalesced; conflicting root
and workspace declarations fail for explicit reconciliation. The final audit
rejects a still-required migration without writing files. This migration requires
`reconcile_policy=true`; it does not migrate other pnpm settings or npm projects.
Compatible updates retain each moved override's original range through its exact
selector and package identity. Final audit rejects widened override declarations
even when the current lock still falls inside the original range.

Before resolution, chainman probes the profile's pnpm outside the project and
checks any declared `packageManager` version. A mismatch fails before dependency
files change. The resolver uses that binary directly without downloading or
locking another package-manager environment.

For a pnpm importer with a scoped compatibility bound, the temporary manifest
pins the selected version even when its public declaration uses a caret or
tilde. This keeps the initial install within the selected range.
After exact resolution, pnpm normalizes the restored declarations before the
candidate is frozen. Only importer/catalog specifiers and override metadata may
change; every selected identity, artifact and dependency edge must stay unchanged.
A package's peer requirement may also restore a declared bare, same-package
global override from its temporary exact resolver pin. The comparison requires
that exact pin in both the original override and peer field, and substitutes
only the planned restored declaration. Unrelated peer changes, parent/version
selectors, aliases and peer contexts remain strict graph inputs.
Normalization failure or input drift aborts the update. The subsequent frozen
lock check and full audits never regenerate files or retry verification.
pnpm's frozen check alone does not prove that transitive versions satisfy their
parents. chainman also compares registry dependency edges with published ranges
and declared overrides, and rejects missing required children. Optional omissions
and explicit dependency removal overrides remain valid. Bundled children belong
to the parent's hashed archive and do not require separate registry lock entries.

Local `file:`, `link:` and `workspace:` dependencies must bind their package names
to included workspace manifests within the adopted project. Directory lock entries
are validated against those manifests, and their resolved dependency and peer graph
is audited. Archives, undeclared directories, symlink traversal and escapes fail.
The optional `retained_sources` list supports dependency-free GitHub source packages
with exact `manifest`, `package`, `repository`, full `commit`, archive `sha256` and
`reason` fields. Actual dated archive bytes and native lock integrity must agree;
mutable references and undeclared source graphs are rejected.
For an existing transitive source, add its exact registry `parent="package@version"`
and original `parent_specifier`. The owning manifest must reference that parent,
which remains held at the declared version. An exact parent-scoped pnpm override
must pin the configured GitHub commit before any resolution; an upstream mutable
declaration is compared as evidence and is never resolved. This form permits bounded
registry dependency and peer graphs from the hashed archive. Normal identity, age,
compatibility and peer audits cover every child, including nested registry children;
source retention does not exempt new child artifacts. Bundled dependencies and
nested remote or local sources remain unsupported.
Retained sources may have several pnpm snapshots for different peer contexts.
Their package identity keeps the exact archive URL, commit and hash; each parent
edge must reference its exact source snapshot. Every referenced context receives
the same archive checks and a complete dependency and peer audit. Missing targets,
changed archive bases, malformed contexts and unreferenced source snapshots fail.

For a declared transitive source, chainman validates its parent metadata, commit
age, archive hash and dependency graph before fresh resolution. Only that
scripts-disabled command in the disposable resolver directory may bypass pnpm's
exotic-subdependency guard. The complete resulting graph must still pass all
source and registry audits. Normalization, frozen verification and ordinary setup
keep the default guard, and the workspace never receives a guard override.
Direct retained sources alone do not enable this resolver option.

Native integrations use `just chainman deps-query`: one JSON request on stdin,
one schema-versioned JSON response on stdout. Schema 1 supports `select`, `metadata`
and `audit`; providers include npm, PyPI, crates, pub, GitHub, Docker, Go, Swift and
Maven. Selection accepts `provider`, `package`, optional `current`, and an optional
`constraint={range,reason}` (including the npm conjunction array described above).
A retained current version is labelled `retained` and
does not acquire eligibility evidence from an older candidate. Retention still
requires both the request's compatibility bound and the effective configured
package bound. A conflicting current version fails for explicit reconciliation;
the query never silently downgrades it. Go selection first applies the native
unretracted inventory, configured constraints and any compatibility bound, then
checks release metadata in descending version order until it proves the highest
mature safe candidate. Missing evidence for a potentially winning version fails;
irrelevant lower versions do not block selection. Exact metadata and added artifact
audits still require their own age and immutable identity evidence. `metadata` requires
an exact `version` and returns evidence without claiming eligibility. `audit` takes
`artifacts`, an array of `[provider,package,version,url,digest]` identities; caller
baseline claims never bypass maturity. `artifact-metadata` and `artifact-audit`
accept an exact HTTPS `url` and `sha256:...` digest, download and hash the bytes, and
label their age basis as origin artifact modification time, not release publication.
Artifact evidence uses direct HTTPS with verified host certificates. Every DNS
answer and redirect must resolve only to public addresses; the connection uses
those checked addresses without a second lookup. Ambient HTTP proxies are ignored
for these requests, so a proxy-only network cannot qualify this lane.
Missing, future or inconsistent evidence fails. `deps-resolve NAME` exposes a
configured adapter inside an active update transaction. Consumer code must not
import runtime Python modules.

Legacy projects can keep an explicitly owned resolver during migration:

```toml
[updates]
minimum_age_days = 30
eligibility = "resolver"
profile = "default"
resolver = [["sh", "scripts/resolve-dependencies.sh"]]
verify = [["just", "verify"]]
outputs = ["package.json", "pnpm-lock.yaml", "nix/flake.lock"]
```

The explicit `eligibility="resolver"` declaration delegates selection, constraints,
release dates, lock audits and security exceptions to that hook. chainman passes
`CHAINMAN_MINIMUM_RELEASE_AGE_DAYS`; it cannot prove an arbitrary hook obeys it. The
hook must fail when evidence is unavailable, refresh its environment after changing
inputs, and only resolve/generate files. Git operations belong to the surrounding
transaction. Verification must fully exercise the selected project's requirements.
For a Nix-only project, the `nix-update` internal command reuses the built-in age-aware
Nix input adapter during a managed transaction; configure `updates.nix` explicitly.
`updates.nix.directory` selects the project-relative directory containing `flake.nix`
and `flake.lock`, defaulting to `"nix"`. Use `directory = "."` for a root flake.
Absolute paths, parent traversal, `.git` components and symlinked path components
are rejected. Declare the matching lockfile path in `updates.outputs`.

Apply requires a clean repository whose top-level directory is the adopted project,
a current branch and an existing commit. A nested example refuses its parent's Git
repository. The updater compares actual file contents/modes with the index and HEAD,
rejects hidden index flags and unexpected paths, and checks for concurrent source,
index or HEAD changes. Verification cannot quietly change the candidate. Only the
exact verified update files are committed, using ordinary Git identity and signing.
It never pushes, creates an empty commit or silently falls back to unsigned commits.
The exact candidate commit is created directly, so arbitrary Git commit hooks do not
run; all required checks belong in verification.

Each update copies visible project files into a disposable Git repository, rebinds the
project root and executes the same update and verification path. Nested launchers
verify/fetch the admitted entry pin. Refreshed subprocesses bind that copied project
explicitly, even when their executable belongs to the original immutable runtime.
Clean-source updates preserve the current commit identity and branch in a shallow
copy, so version checks see the same baseline revision. Previews may include dirty
sources and create a disposable baseline commit instead. Neither copies remotes,
hooks or older history.
Before candidate code runs, entry authority freezes the main configuration,
secondary dependency policy, runtime pin and verified source outside the writable checkout.
Reconciliation task selection and its transports use those frozen inputs. Candidate
Git administration, including every initialized nested submodule, is frozen as raw
bytes and mounted read-only in containers. Trusted inspection checks that complete
metadata inventory before invoking Git, and compares source bytes without executing
Git clean filters. A changed policy or administrative file cannot authorize its own
inspection or broader host access.
Re-audit reconstructs the baseline from immutable Git blobs, including deleted
files, and obtains fresh dependency eligibility evidence before resuming acceptance.
Staged formatting restores excluded paths before verification, so the checked
candidate is the exact partial change that will be applied.
Source symlinks must be relative and remain within
their copied project or submodule; absolute, escaping and cyclic links are rejected
before update hooks execute. It preserves the original checkout, disables external
Git configuration in the copy, and does not test the operator's signing backend or
filters. It uses the existing development host and shared caches, so it is not a
sandbox for hostile update scripts. Linked submodules require their own transactions.

Runtime updates resolve the public default branch once, with Git as the sole runtime
identity. Branch movement during qualification does not invalidate the snapshot.
Resume uses the saved SHA; it never substitutes a newer tip. A later update discovers
the newer default branch. `VERSION` is descriptive metadata, and release tags,
publication dates, and GitHub release immutability are not selection requirements.
Corrupt Git objects and unavailable selected revisions fail explicitly. Ordinary
launches remain pinned and do not discover updates.
Consumer verification runs from refreshed environments under the selected runtime.
Until verification passes, the original pin remains
untouched in the original checkout. Failed candidate files are temporary diagnostics,
subject to the [24-hour / 12 GiB update-cache policy](runtime.md#temporary-update-candidates).
They may be discarded, including edits made inside them; export useful work yourself.
Prior installed runtime generations remain available throughout the
transaction. Partial runtime publication inside the candidate restores only
still-identical managed outputs; concurrent edits are preserved. Final application
assumes cooperating process locks, not filesystem compare-and-swap against a hostile
same-user writer. Termination during final application can leave verified but
partially applied files; inspect the original diff and preserved candidate before
retrying.
Resume requires the original HEAD, index and source snapshot to match preparation.
After partial application, reconcile the original checkout explicitly before
resuming; previous candidate inspection is discarded and verification runs again.
If interruption happened after branch publication, the verified commit may already
exist even though no success response was printed. Inspect HEAD and its diff before
starting another update.

Runtime revisions are qualified in the chainman source project. Consumer runtime
upgrades validate the candidate configuration and run the declared project verifier
using the candidate runtime; they do not run chainman's development test suite.
Git supplies the complete revision, but project acceptance does not invoke the
chainman development suite.

Compatible Cargo audits support aliases that deliberately retain different major-version families of the same registry crate. Each locked version must match at least one original declared family. Cargo enforces the individual manifest requirements, and the audit still rejects changed selected pins or artifact identities. Other native ecosystems retain their existing requirement checks.

## Temporary security exceptions

The policy parser rejects unknown fields, malformed identities and ranges,
duplicate approvals, invalid timestamps and blank review metadata before
resolution. This includes declarations shadowed by a higher-priority policy file.

`nix_exceptions` approve an exact declared input and repository revision:

```toml
[[nix_exceptions]]
directory = "nix"
input = "nixpkgs"
repository = "NixOS/nixpkgs"
revision = "0123456789abcdef0123456789abcdef01234567"
reason = "Reviewed toolchain security fix; replace this illustrative SHA."
advisory = "https://example.invalid/security/advisory"
expires = "2026-11-01T12:00:00Z"
```

The revision must be reachable from the input's declared branch. A verified mature
descendant may replace it. Timestamp-based baseline retention cannot override an
approved fix. Aliases sharing a lock node require identical approvals across all
selected adapters, including agreement when no approval is present. Conflicting
approvals or selected revisions fail before any resolver or hook executes. Repository,
commit timestamp and Nix content-hash checks apply even to unchanged approved pins.
Static plan inspection describes adapter selection without loading source inventory;
execution and resumed auditing bind approvals to the actual original lock nodes.

`artifact_exceptions` approve an exact declared HTTPS `url` and a `digest` of the
form `sha256:` followed by 64 lowercase hexadecimal digits. They require the same
`reason`, `advisory` and timezone-qualified `expires` fields. They waive only age:
HTTPS, public destinations, redirects, bounded size, modification timestamps and
downloaded hashes remain verified. Nix age uses commit dates; raw artifact age uses
the origin's modification date. Neither is a package release publication date.

Both source exception types share package exceptions' frozen-policy and retirement
protections. Retirement requires a complete declared, selected and audited adapter
inventory. Standalone raw-artifact queries cannot prove that inventory and retain
their exceptions. The legacy chainman source-update workflow also audits its Nix
inputs before retiring their approvals.

`deps-policy-report` schema 2 shows physical declarations, effective and inherited
scopes, shadowed lists, expiry, retirement state, selected vulnerability-scanner
coverage and each adapter's age basis. Coverage uses `unsupported` with the declared
reason for explicitly unavailable scanners and unsupported ecosystems, `unassessed`
for adapters without an assessment or with an empty scope, and `not-run` for
supported scanners awaiting execution. The `selected` field bounds the requested
scope; `scanner` identifies ecosystem capability, not a successful assessment.
These statuses also appear for unselected adapters. Neither report mode executes
vulnerability scanners; use the audit command for assessment results.
Lists still replace inherited lists. An
explicit empty list remains meaningful. The default report performs no evidence
queries. Add `--check` to inspect current registry/source evidence and retirement
eligibility without resolving dependencies, retiring entries or changing project
files. Checks run in a disposable source copy; changes to that copy's source inputs
invalidate the evidence. Evidence failures return a nonzero status. Runtime self-updates have no
minimum-age filter; publish and adopt the supporting runtime before configuring
new dependency-policy fields.

Package exceptions may set `applies_to` to an ecosystem version range. Omission
preserves package-wide behavior. The admitted `version` and `minimum_safe` must
both belong to that range. Each candidate and installed version must meet every
applicable floor; overlapping rules use the strictest floor. For example, separate
`>=7.0.0 <8.0.0` and `>=8.0.0 <9.0.0` rules can protect two supported major lines.
A mature release outside a rule's range cannot deactivate it. Retirement checks
every audited artifact inside that rule's scope, including retained versions;
other release lines do not supply retirement evidence.

Publish and adopt a runtime supporting these fields before adding them to a
consumer policy. Older runtimes cannot enforce the new scopes. Age exceptions
admit reviewed fresh artifacts; they do not waive vulnerability findings.

An age exception lets a project take an exact security fix before the normal
dependency maturity window ends. It does not suppress vulnerability checks or
authorize arbitrary newer releases. Keep vulnerability detection in the complete
project gate (for example, `cargo deny check advisories` for Rust). The exception
file is a temporary work list, not a permanent inventory of vulnerable versions.

Declare the policy file in `chainman.toml`:

```toml
[updates]
minimum_age_days = 30
policy_file = "deps-update.config.toml"
verify_task = "verify"
```

Add an entry to that file, replacing this illustrative package, advisory, and
timestamp with verified release evidence:

```toml
[[exceptions]]
package = "crates:example-package"
version = "1.2.3"
minimum_safe = "1.2.3"
reason = "Permit the exact advisory fix while it completes the maturity window."
advisory = "https://example.invalid/security/advisory"
expires = "2026-11-01T12:00:00Z"
```

`package` is an exact `provider:name` identity, such as `crates:rustls` or
`npm:@scope/package`. `version` admits only that exact release early;
`minimum_safe` prevents resolution or baseline retention below the fix while the
exception is active. `reason` and `advisory` explain the exception. `expires` is a
timezone-qualified deadline for the bypass, normally the verified artifact
publication time plus `minimum_age_days`. It is not an instruction to delete the
entry blindly. Package ranges and API compatibility constraints still apply.

Commit the policy changes first: a normal update requires a clean checkout and
uses that committed policy as its frozen authority. Then run the relevant declared
target, using its actual adapter or group name:

```sh
git add chainman.toml deps-update.config.toml
git commit -m "Permit the exact security fix while it matures"
just chainman deps-update --skip-chainman -- --targets rust
```

The lifecycle is:

1. **Resolve and audit with the original policy.** The minimum safe version applies
   throughout the transaction, including its final audit and any resumed attempt.
2. **Remove the entire entry in the candidate** when every actual artifact in its
   audited scope satisfies ordinary maturity and the safe floor, or the package
   has disappeared from that complete scope. A mature alternative merely being
   available upstream is insufficient. An unchanged young lock entry is also
   insufficient. Metadata errors fail explicitly.
3. **Verify and apply the complete change.** Cleanup runs after adapter audits and
   reconciliation, before the candidate is frozen and the complete project gate
   runs. A cleanup-only update is a real change and still requires verification.
   Failed verification leaves the original policy and lockfiles untouched.
4. **Continue normal updates.** Successful cleanup removes `minimum_safe`, the
   advisory, reason and expiry together. Nothing copies those floors into another
   policy file. The lock records the installed version, vulnerability checks use
   their advisory databases, and Git history retains the exception's rationale.

An expired exception that is still needed fails the update and remains available
for investigation. Once no longer needed, it can be removed even after expiry.
Do not extend expiry merely to silence a failed gate.

Global exceptions are removed only when every configured adapter that could use
that provider/package has been selected and audited. A Rust-only update may retire
a Rust exception while leaving JavaScript exceptions alone; it retains a global
Rust exception if another Rust workspace or SDK adapter could still need it.
Scope an exception under `[adapters.NAME.policy]` in the policy file (or
`[updates.adapters.NAME.policy]` inline) when only that adapter should own it.
Shadowed policy declarations and source pins without sufficient release evidence
are retained rather than inferred safe. Opaque project resolvers own their own
eligibility and cleanup; automatic cleanup requires the declared adapters.

Inline `[[updates.exceptions]]`, external policy files, and the source repository's
legacy `dependencies.toml` are supported. chainman may leave `exceptions = []` to
preserve an explicit empty override without reviving an inherited list. Unrelated
policy, formatting and file permissions are preserved. Policy files containing
exceptions are automatically admitted to the update's output inventory for this
narrow cleanup; unrelated configuration changes remain forbidden. Formatting and
runtime-only updates do not remove dependency exceptions.

A Node SDK declared as `github:nodejs/node` can need two independent exceptions:
an exact package release exception under the SDK adapter's policy and an exact
`nix_exceptions` entry for the input revision supplying that release. Configure
both only after adopting a runtime that supports them. The package exception uses
the later of the Node release publication and its source commit date; the Nix
exception uses the containing Nix revision's commit date. If Node is 30 days old
and the Nix revision is 29 days old under a 30-day policy, a successful update can
retire the Node entry while retaining the Nix approval. A later successful update
can retire the Nix entry once its audited revision is mature. Select and audit the
complete relevant scope for each entry. Cleanup happens during a dependency update,
not on a timer, during setup, or through `deps-policy-report --check`. Failed
verification leaves the original entries intact; resume rechecks the original
policy even when the candidate has already removed mature entries.

Retirement is reported in the update output and the policy file appears in its
changed paths. Preview, explicit commit policy, concurrent-edit protection and
[failure recovery](troubleshooting.md) work as for other dependency outputs. A
resumed candidate is re-audited against the original policy; deleting an exception
cannot authorize an unsafe candidate. Ordinary launches never edit policy files.

## Runtime copies in generated projects

A repository that embeds the same runtime in templates or example projects can
list their relative roots under `[runtime]`, for example
`copies = ["templates/common", "examples/demo"]`. Each copy must contain identical
plain `chainman.lock` bytes and Git executable identity at its relative root. Customized or missing copies are rejected
before replacement; reconcile their ownership explicitly.
Ordinary checkout umasks, immutable store permissions and canonical export modes
may differ without changing that identity. Other mode flags must still match.
Transaction snapshots retain each file's full mode: changes during preparation,
verification, application or rollback are still detected and preserved.

Updates that include chainman prepare every declared copy from the verified runtime in the
same candidate transaction. The normal project gate verifies the complete change
before any original files are applied. The original declaration fixes the output
boundary, and ordinary dependency resolvers cannot change these runtime files.
Only the declared pin files are copied; project configuration and source
remain owned by their project or generator.

See [standard recipes](recipes.md) for formatting, staged hooks, candidate resumption,
coverage and vulnerability audits.

A Rust adapter may explicitly declare `cargo_sources = { owned_package =
"packages/owned/Cargo.toml" }` for a project-owned, prepublication dependency.
This is supported only with ordinary `cargo update`. Names, stable package
versions (including workspace inheritance), regular manifests and every parent
path are validated inside the project; absolute paths, symlinks and Git
administration are rejected. The candidate version must satisfy the existing
public dependency requirement and configured version/security constraints.
Public version-only manifest declarations remain unchanged. The binding adds a
literal native Cargo configuration argument to every resolution/repair and to
locked metadata inspection. Inspection can download the exact locked registry
artifacts: native resolution obtains index evidence but does not populate every
crate archive in a cold cache. It cannot select new versions or rewrite locks.
Missing, ambiguous, unused, registry-backed
or differently located native candidate identities fail; inspection must preserve
all guarded sources and locks, including in projects without Git.

A Flutter adapter may similarly declare `pub_sources = { owned_package =
"packages/owned/pubspec.yaml" }` with ordinary `flutter pub get` or `dart pub get`.
The manifest must be a regular contained file with the matching package name and
a stable version satisfying every original hosted declaration and configured
version/security constraint. Explicit bindings may include runtime dependencies
reachable through other bound source manifests. Every hosted edge must satisfy
its declared range and policy; source package development dependencies do not
admit extra bindings. These reachable sources are projected at the consuming
root because native Pub does not inherit dependency override files. Unbound
third-party dependencies retain registry selection and auditing. Unused bindings
and conflicting declared overrides fail. Existing path overrides to the exact bound source remain unchanged and
retain the ordinary native source checks. Public hosted dependency declarations
remain unchanged. A temporary
`pubspec_overrides.yaml` binds each consuming resolution group to the source;
existing file bytes and permissions are restored after resolution and auditing.
Unexpected native or concurrent override changes fail and remain available for
inspection. The native path lock identity and Dart package configuration must
both identify the exact bound package, version and source directory. Source
manifest changes, missing or ambiguous imports, and hosted fallback fail.
The source manifest digest, original public ranges and consuming groups are
recorded separately from registry selections and rechecked after project hooks.
Resolve the source's owning adapter before its prepublication consumers: original
intake records preserve package authority, while the consumer's resolution
receipt freezes the selected manifest digest. Source manifest changes during that
resolution or after it fail. Resume auditing re-observes the current native graph
against the original package authority and ordinary artifact policy.

A Swift adapter may declare `swift_sources` keyed by the canonical GitHub
repository, for example:

```toml
[swift_sources."neutral/owned"]
directory = "packages/owned"
version_file = "packages/owned/release.json"
version_pointer = ["version"]
paths = ["Package.swift", "Sources", "LICENSE"]
```

This requires ordinary literal `swift package update` declarations. The owned
JSON or TOML version authority must contain a stable version satisfying every
original dependency bound and configured version/security constraint. All source
paths and the version authority must be regular, contained, nonsymlink inputs;
operational directories and package-local dependency declarations are rejected.
Bindings must be reachable from the selected consumer manifests. Source paths
must include the aggregate `Package.swift` and its complete target/resource
surface. The version authority is included automatically.

The adapter stages those exact files in a disposable Git artifact with a
deterministic commit and candidate-only version tag. Its temporary repository
uses a canonical filesystem path even when the host temporary directory is an
alias; admitted source files and Git administration still cannot be symlinks.
Native SwiftPM mirrors bind
the existing public URL to this artifact during resolution and audit. The public
URL and version declaration remain unchanged. Existing unrelated mirror bytes
and full permissions are restored; conflicting mirrors or unexpected changes
fail. Resolution freezes the original declaration authority, native lock
revision, source file hashes/modes and imported checkout materialization.
Later audits compare the native import checkout and a separate frozen native
graph checkout with the admitted source bytes, committed Git blobs and exact
revision. Changed source, lock identity, checkout, or materialization fails.
Only this admitted source identity bypasses public release metadata lookup;
unbound Swift dependencies retain their ordinary public evidence requirements.
Native checkout schemas 6 and 7 retain the same exact source obligations.
Candidate graphs qualify the default trait activation; prebuilt substitutions
and other trait activations require separate support and fail this projection.
Candidate-native build/import tests must run inside the projection scope:
restoring the mirrors restores the consumer's public acquisition contract.

Candidate sources have no registry publication date and are not registry release
selections. All third-party registry artifacts retain their normal checksum,
publication-age, security and graph audit. Final reconciliation rechecks the
selected native candidate package identities. This update projection qualifies
project sources only: it is not immutable release-artifact staging, public
publication, cold public acquisition or release-consumer acceptance. Keep those
proof lanes separate and run public consumers without the projection.
