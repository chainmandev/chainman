"""Explicitly reclaim unused SDKs only on disposable hosted Linux runners."""

import argparse
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys

from toolchain import (
    ROOT,
    ExternalInventoryLink,
    config,
    contained,
    module,
    operation,
    size,
)
from adapter_data import strings, table

# Every location the GitHub-hosted Linux image installs each SDK under. A final
# component ending in "*" selects the entries with that prefix in one fixed
# parent, for installations whose directory name carries a version. Nothing else
# is a pattern, and a name is only ever removed when the project lists it.
SDK_PATHS: dict[str, tuple[str, ...]] = {
    "android": ("usr/local/lib/android",),
    "chromium": ("usr/local/share/chromium",),
    "codeql": ("opt/hostedtoolcache/CodeQL",),
    "dotnet": ("usr/share/dotnet",),
    "haskell": ("opt/ghc", "usr/local/.ghcup"),
    "hosted-go": ("opt/hostedtoolcache/go",),
    "hosted-pypy": ("opt/hostedtoolcache/PyPy",),
    "hosted-ruby": ("opt/hostedtoolcache/Ruby",),
    "julia": ("usr/local/julia*",),
    "powershell": ("usr/local/share/powershell",),
    "swift": ("usr/share/swift",),
}


def candidates(filesystem: Path, location: str) -> list[Path]:
    parent, _, leaf = location.rpartition("/")
    if not leaf.endswith("*"):
        return [contained(filesystem, location)]
    directory = contained(filesystem, parent)
    if not directory.is_dir():
        return []
    matches = []
    prefix = leaf[:-1]
    for entry in sorted(directory.iterdir()):
        if not entry.name.startswith(prefix):
            continue
        path = contained(filesystem, f"{parent}/{entry.name}")
        if not path.is_dir():
            raise ValueError("its declared path must be a directory")
        if re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)+", entry.name[len(prefix) :]):
            matches.append(path)
    return matches


def inventory(
    root: Path, filesystem: Path, env: dict[str, str], selected: list[str]
) -> dict[Path, int]:
    """Validate the whole request and return each removable directory's size."""
    expected = {
        "CI": "true",
        "GITHUB_ACTIONS": "true",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "Linux",
        "RUNNER_TOOL_CACHE": "/opt/hostedtoolcache",
    }
    if (
        any(env.get(key) != value for key, value in expected.items())
        or env.get("TOOLCHAIN_CONTAINER") == "1"
        or env.get("CHAINMAN_MODE") == "container-nix"
    ):
        raise ValueError(
            "SDK cleanup requires an explicitly disposable GitHub-hosted Linux host"
        )
    if not contained(filesystem, "opt/hostedtoolcache").is_dir():
        raise ValueError("SDK cleanup requires the hosted runner tool cache")
    cfg = config(root)
    disposable = strings(
        table(cfg.get("ci", {}), "CI settings").get("disposable_sdks", []),
        "Disposable SDKs",
    )
    unknown = sorted(set(disposable) - set(SDK_PATHS))
    if unknown:
        raise ValueError(
            f"Unknown disposable SDK {', '.join(unknown)}; "
            f"ci.disposable_sdks accepts {', '.join(sorted(SDK_PATHS))}"
        )
    required: set[str] = set()
    for name in set(strings(cfg["modules"], "Modules") + selected):
        spec = module(name, root)
        required.update(strings(spec.get("native_sdks", []), "Module SDKs"))
        if spec["profile"] == "flutter":
            required.add("android")
    sizes: dict[Path, int] = {}
    for sdk in sorted(set(disposable) - required):
        sdk_sizes: dict[Path, int] = {}
        skip = False
        try:
            for location in SDK_PATHS[sdk]:
                for path in candidates(filesystem, location):
                    if not path.exists():
                        continue
                    if not path.is_dir():
                        raise ValueError("its declared path must be a directory")
                    try:
                        sdk_sizes[path] = size(path, strict_walk=True)
                    except ExternalInventoryLink:
                        # Still check every remaining path and parent for links.
                        skip = True
        except (ValueError, OSError) as error:
            raise ValueError(f"Refusing disposable SDK {sdk}: {error}") from None
        if skip:
            print(f"Skipping {sdk}: link outside SDK directory", file=sys.stderr)
        else:
            sizes.update(sdk_sizes)
    return sizes


def plan(
    root: Path, filesystem: Path, env: dict[str, str], selected: list[str]
) -> list[Path]:
    return list(inventory(root, filesystem, env, selected))


def remove(paths: list[Path], privileged: bool = False) -> list[str]:
    removed = []
    for path in paths:
        if privileged:
            subprocess.run(
                [
                    "/usr/bin/sudo",
                    "--non-interactive",
                    "--",
                    "rm",
                    "-rf",
                    "--",
                    str(path),
                ],
                check=True,
            )
        else:
            shutil.rmtree(path)
        if path.exists() or path.is_symlink():
            raise OSError("SDK deletion did not remove its declared directory")
        removed.append(str(path))
    return removed


def run(root: Path, arguments: list[str]) -> None:
    parser = argparse.ArgumentParser("ci-prune", description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument(
        "--sudo",
        action="store_true",
        help="Explicit noninteractive privilege for the listed SDK paths",
    )
    parser.add_argument("--module", action="append", default=[])
    args = parser.parse_args(arguments)
    if platform.system() != "Linux" or (args.sudo and not args.apply):
        raise ValueError("SDK cleanup requires Linux; --sudo also requires --apply")
    with operation(root):
        sizes = inventory(root, Path("/"), dict(os.environ), args.module)
        paths = list(sizes)
        report = {
            "planned": [str(p) for p in paths],
            "apparent_bytes": sum(sizes.values()),
            "applied": args.apply,
        }
        print(json.dumps(report), flush=True)
        if args.apply:
            print(json.dumps({"removed": remove(paths, args.sudo)}), flush=True)


if __name__ == "__main__":
    run(ROOT, sys.argv[1:])
