set positional-arguments
set shell := ["sh", "-eu", "-c"]

default:
    @{{ quote(just_executable()) }} --list

exec +args:
    @./scripts/enter.sh core python3 scripts/toolchain.py exec -- "$@"

exec-in profile +args:
    @profile=$1; shift; ./scripts/enter.sh "$profile" python3 scripts/toolchain.py exec -- "$@"

setup:
    @./scripts/enter.sh core python3 scripts/toolchain.py setup

build:
    @./scripts/enter.sh core python3 scripts/toolchain.py build

test:
    @./scripts/enter.sh core python3 scripts/toolchain.py test

verify:
    @./scripts/enter.sh core python3 scripts/toolchain.py verify

generate:
    @./scripts/enter.sh core python3 scripts/generate.py

format *args:
    @./scripts/enter.sh core python3 scripts/source_workflow.py format "$@"

format-write:
    @./scripts/enter.sh core python3 scripts/format.py

format-staged:
    @./scripts/source-hooks.sh

format-check:
    @./scripts/enter.sh core python3 scripts/format.py --check

type-check:
    @./scripts/enter.sh core mypy --config-file mypy.ini --platform linux
    @./scripts/enter.sh core mypy --config-file mypy.ini --platform darwin

module name action="verify":
    @./scripts/enter.sh core python3 scripts/toolchain.py module "$@"

npm-verify-prepare:
    mkdir -p .cache
    nix --extra-experimental-features 'nix-command flakes' build --out-link .cache/npm-verify-payload --print-out-paths path:./nix#npm-verify-payload

npm-verify-pack:
    mkdir -p .cache
    nix --extra-experimental-features 'nix-command flakes' build --out-link .cache/npm-verify --print-out-paths path:./nix#npm-verify

npm-verify-sign:
    @./scripts/enter.sh release-sign python3 -I -B scripts/isolated.py npm_verify_release.py sign

npm-verify-attest:
    @./scripts/enter.sh attest-signed python3 -I -B scripts/isolated.py npm_verify_release.py attest

npm-verify-publish run:
    @./scripts/enter.sh attest-signed python3 -I -B scripts/isolated.py npm_verify_release.py publish "$1"

release-approval-test:
    #!/bin/sh
    set -eu
    fixture=$(mktemp -d)
    trap 'rm -rf "$fixture"' EXIT
    nix --extra-experimental-features 'nix-command flakes' build --out-link "$fixture/openpgp" path:./nix#release-openpgp
    nix --extra-experimental-features 'nix-command flakes' build --out-link "$fixture/sq" path:./nix#release-sq
    nix --extra-experimental-features 'nix-command flakes' build --out-link "$fixture/packed" path:./nix#npm-verify
    cp -r nix/npm-verify/src nix/npm-verify/test "$fixture"
    cp nix/npm-verify/package.json nix/npm-verify/npm-shrinkwrap.json "$fixture"
    cp "$fixture/openpgp/lib/openpgp.wasm" "$fixture/openpgp.wasm"
    export CHAINMAN_TEST_SQ="$fixture/sq/bin/sq"
    export CHAINMAN_TEST_OPENPGP="$fixture/openpgp/bin/chainman-release-openpgp"
    set -- "$fixture/packed"/*.tgz
    test "$#" -eq 1 && test -f "$1"
    export CHAINMAN_TEST_VERIFIER_TARBALL="$1"
    export CHAINMAN_TEST_VERIFIER_PAYLOAD="$fixture/packed/payload"
    ./scripts/enter.sh javascript sh -eu -c 'cd "$1"; npm ci --ignore-scripts --no-audit --no-fund; node --test test/*.test.mjs' sh "$fixture"
    ./scripts/enter.sh core python3 -B -m unittest discover -s tests -p test_release_approval.py

deps-update *args:
    @./scripts/enter.sh core python3 -I -B scripts/isolated.py source_workflow.py deps-update "$@"

# Read a detached bundle without executing project code or applying its outputs.
candidate-check directory:
    @./scripts/enter.sh core python3 -I -B scripts/isolated.py candidate_export.py "$1"

cache-status:
    @./scripts/enter.sh core python3 scripts/toolchain.py cache-status

cache-prune *args:
    @./scripts/enter.sh core python3 scripts/toolchain.py cache-prune "$@"

update-cache-status:
    @./scripts/enter.sh core python3 scripts/update_cache.py status

update-cache-prune *args:
    @./scripts/enter.sh core python3 scripts/update_cache.py prune "$@"

storage-status:
    @./scripts/enter.sh core python3 scripts/storage.py status

storage-prune *args:
    @./scripts/enter.sh core python3 scripts/storage.py prune "$@"

clean:
    @./scripts/enter.sh core python3 scripts/toolchain.py clean

doctor:
    @./scripts/enter.sh core python3 scripts/toolchain.py doctor

ci-prune *args:
    @./scripts/enter.sh core python3 scripts/ci_cleanup.py "$@"

ci-runtime-closure +args:
    @./scripts/enter.sh core python3 scripts/ci_runtime_closure.py "$@"

ci-runtime-download +args:
    @./scripts/enter.sh core python3 scripts/ci_runtime_download.py "$@"

ci-runtime-test:
    @./scripts/enter.sh core env CHAINMAN_TEST_CI_RUNTIME=1 python3 -B -m unittest discover -s tests -p 'test_ci_runtime*.py' -v

sdk-doctor platform:
    @case "$1" in apple) profile=swift;; android) profile=flutter;; *) exit 2;; esac; ./scripts/enter.sh "$profile" python3 scripts/native_sdks.py "$1"

example destination ref:
    @./scripts/init.sh "$1" "$2" --no-git

# Initialize from the public default branch or an exact Git revision.
init destination *args:
    @./scripts/init.sh "$@"

# Real initializer/starter qualification; only public Git transport is a fixture.
init-test engine="host-nix":
    @case "$1" in host-nix|docker|podman) ;; *) exit 2;; esac; ./scripts/enter.sh core env CHAINMAN_TEST_ENGINE_PATH="$PATH" CHAINMAN_TEST_INIT="$1" sh -eu -c 'export PATH="$PATH:$CHAINMAN_TEST_ENGINE_PATH"; python3 -B -m unittest discover -s tests -p test_initialize.py -v; if [ "$CHAINMAN_TEST_INIT" != host-nix ]; then export CHAINMAN_TEST_CONTAINER="$CHAINMAN_TEST_INIT"; fi; python3 -B -m unittest discover -s tests -p test_bootstrap.py -k initializer -v'

bootstrap-test engine="docker":
    @command -v "$1" >/dev/null; ./scripts/enter.sh core env CHAINMAN_TEST_ENGINE_PATH="$PATH" CHAINMAN_TEST_CONTAINER="$1" sh -eu -c 'export PATH="$PATH:$CHAINMAN_TEST_ENGINE_PATH"; python3 -B -m unittest discover -s tests -p test_bootstrap.py -v'

control-test:
    @./scripts/enter.sh control python3 scripts/control_test.py

# Deliberate failure diagnosis, never release qualification.
control-cancellation-diagnostic:
    @./scripts/enter.sh control python3 -B scripts/control_cancellation_diagnostic.py

javascript-test:
    @./scripts/enter.sh javascript env CHAINMAN_TEST_TRUST_NODE=1 python3 -B -m unittest discover -s tests -p test_trust_stores.py -v
    @./scripts/enter.sh javascript env CHAINMAN_TEST_PNPM=1 python3 -B -m unittest discover -s tests -p 'test_javascript*.py' -v
    @./scripts/enter.sh javascript python3 -B -m unittest discover -s tests -p test_pnpm_setup.py -v
    @./scripts/enter.sh javascript env CHAINMAN_TEST_PNPM_AUDIT=1 python3 -B -m unittest discover -s tests -p test_pnpm_audit.py -v
    @./scripts/enter.sh javascript python3 -B -m unittest discover -s tests -p test_pnpm_entries.py -v
    @./scripts/enter.sh javascript python3 -B -m unittest discover -s tests -p test_pnpm_runtime.py -v

python-test:
    @./scripts/enter.sh python env CHAINMAN_TEST_TRUST_UV=1 python3 -B -m unittest discover -s tests -p test_trust_stores.py -v
    @./scripts/enter.sh python env CHAINMAN_TEST_UV=1 python3 -B -m unittest discover -s tests -p test_python_native.py -v

go-test:
    @./scripts/enter.sh go env CHAINMAN_TEST_GO_NATIVE=1 python3 -B -m unittest discover -s tests -p test_source_updates.py -k Go -v

# Real pinned scanners in disposable fixtures; no application audit or policy waiver.
audit-test:
    @./scripts/enter.sh core env CHAINMAN_TEST_AUDIT=1 python3 -B -m unittest discover -s tests -p test_audit_native.py -v
    @./scripts/enter.sh javascript env CHAINMAN_TEST_PNPM_AUDIT=1 python3 -B -m unittest discover -s tests -p test_pnpm_audit.py -v

# Actual CA bundles and embedded-client configuration on each qualified platform.
trust-test:
    @./scripts/enter.sh trust env CHAINMAN_TEST_TRUST_NODE=1 CHAINMAN_TEST_TRUST_UV=1 python3 -B -m unittest discover -s tests -p test_trust_stores.py -v

rust-test:
    @./scripts/enter.sh rust env CHAINMAN_TEST_CARGO=1 python3 -B -m unittest discover -s tests -p test_cargo_native.py -v

pub-test:
    @./scripts/enter.sh flutter env CHAINMAN_TEST_PUB=1 python3 -B -m unittest discover -s tests -p test_pub_sources.py -v

swift-test:
    @./scripts/enter.sh swift env CHAINMAN_TEST_SWIFT=1 python3 -B -m unittest discover -s tests -p test_swift_native.py -v
    @./scripts/enter.sh swift env CHAINMAN_TEST_SWIFT=1 python3 -B -m unittest discover -s tests -p test_swift_sources.py -v

gradle-test:
    @./scripts/enter.sh compose env CHAINMAN_TEST_GRADLE=1 python3 -B -m unittest discover -s tests -p test_gradle_resolution.py -v

# Static consumer validation; never executes project workflows.
consumer-check +args:
    @./scripts/enter.sh core python3 scripts/consumer_contract.py "$@"

# Native Git hooks in disposable fixtures; no application gates or pushes.
hooks-test:
    @./scripts/enter.sh control python3 scripts/hook_test.py
