#!/bin/sh
# Chainman's source development shell; installed consumers use the pinned bootstrap.
# shellcheck disable=SC2016
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
profile=${1:-core}
[ "$#" -eq 0 ] || shift
if [ "${1:-}" = --project-root ]; then
    [ "$#" -ge 2 ] || exit 2
    # Runtime code chose this explicit input; never execute a candidate launcher.
    root=$(CDPATH='' cd -P -- "$2" && pwd)
    shift 2
fi
case "$profile" in core | bootstrap | updates | release | trust | javascript | rust | python | go | flutter | swift | compose | browser | control | hooks | format-text | format-rust | attest | attest-signed | release-sign) ;; *)
    echo 'Unknown development profile.' >&2
    exit 2
    ;;
esac
[ "$#" -gt 0 ] || set -- bash
command -v nix > /dev/null 2>&1 || {
    echo 'Chainman development requires host Nix and just.' >&2
    exit 1
}
if [ -n "${TMPDIR:-}" ]; then
    export CHAINMAN_TEMP_BASE="$TMPDIR"
fi
# Keep the installed host Nix through project profiles; never provision a replacement.
nix_bin=${CHAINMAN_NIX_BIN:-$(command -v nix)}
case "$nix_bin" in /*) ;; *) nix_bin=$(CDPATH='' cd -- "$(dirname -- "$nix_bin")" && pwd)/$(basename -- "$nix_bin") ;; esac
selected_nix=$nix_bin
while [ -L "$selected_nix" ]; do
    target=$(readlink "$selected_nix")
    case "$target" in /*) selected_nix=$target ;; *) selected_nix=$(dirname -- "$selected_nix")/$target ;; esac
done
CHAINMAN_RUNTIME_NIX_BIN=$(CDPATH='' cd -P -- "$(dirname -- "$selected_nix")" && pwd)
export CHAINMAN_RUNTIME_NIX_BIN
inputs=$(cksum "$root/nix/flake.nix" "$root/nix/flake.lock")
if [ "${TOOLCHAIN_ACTIVE_PROFILE:-}" = "$profile" ] && [ "${TOOLCHAIN_ACTIVE_ROOT:-}" = "$root" ] && [ "${TOOLCHAIN_ACTIVE_INPUTS:-}" = "$inputs" ] && [ "${TOOLCHAIN_FRESH:-0}" != 1 ]; then
    cd "$root"
    exec "$@"
fi
export TOOLCHAIN_ACTIVE_ROOT="$root" TOOLCHAIN_ACTIVE_INPUTS="$inputs" TOOLCHAIN_MODE=host-nix
unset IN_NIX_SHELL TOOLCHAIN_FRESH
cd "$root/nix"
set -- "$nix_bin" --extra-experimental-features 'nix-command flakes' develop "path:.#$profile" --no-write-lock-file --command sh -eu -c 'cd "$1"; shift; exec "$@"' sh "$root" "$@"
# Nix develop looks for Bash independently of the selected shell. When that
# lookup falls back to PATH, macOS's old host Bash cannot parse modern stdenv
# functions. Supply this platform's pinned Bash before entering the environment.
if [ "$(uname -s)" = Darwin ]; then
    set -- "$nix_bin" --extra-experimental-features 'nix-command flakes' shell path:.#bash --no-write-lock-file --command "$@"
fi
exec "$@"
