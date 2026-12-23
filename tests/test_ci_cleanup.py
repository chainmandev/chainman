"""Disposable hosted SDK pruning never becomes general host cleanup."""

import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import chainman
import ci_cleanup

LEGACY = ["android", "dotnet", "haskell"]
HOSTED = dict(
    CI="true",
    GITHUB_ACTIONS="true",
    RUNNER_ENVIRONMENT="github-hosted",
    RUNNER_OS="Linux",
    RUNNER_TOOL_CACHE="/opt/hostedtoolcache",
)


def installed(sdk):
    """Fixture directories of one SDK; versioned names get a concrete suffix."""
    return [location.replace("*", "1.11.4") for location in ci_cleanup.SDK_PATHS[sdk]]


class HostedFilesystem(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="hosted SDK fixture ")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root, self.fs = self.base / "project", self.base / "filesystem"
        self.root.mkdir()
        for sdk in ci_cleanup.SDK_PATHS:
            for relative in installed(sdk):
                path = self.fs / relative
                path.mkdir(parents=True)
                (path / "sdk").write_bytes(b"disposable")
        self.env = dict(HOSTED)

    def planned(self, selected=()):
        paths = ci_cleanup.plan(self.root, self.fs, self.env, list(selected))
        return {p.relative_to(self.fs).as_posix() for p in paths}

    def expected(self, *sdks):
        return {relative for sdk in sdks for relative in installed(sdk)}


class CleanupTests(HostedFilesystem):
    def setUp(self):
        super().setUp()
        (self.root / "modules").mkdir()
        self.configure(LEGACY)
        for name in ("core", "flutter"):
            (self.root / f"modules/{name}.toml").write_text(
                f'name="{name}"\nprofile="{name}"\ndirectory="."\n'
            )

    def configure(self, sdks):
        names = ",".join(f'"{sdk}"' for sdk in sdks)
        (self.root / "toolchain.toml").write_text(
            f'schema=1\nmodules=["core"]\n[ci]\ndisposable_sdks=[{names}]\n'
        )

    def test_required_android_is_preserved_and_preview_does_not_delete(self):
        paths = ci_cleanup.plan(self.root, self.fs, self.env, ["flutter"])
        self.assertEqual(
            {p.relative_to(self.fs).as_posix() for p in paths},
            self.expected("dotnet", "haskell"),
        )
        self.assertTrue(all(p.exists() for p in paths))
        self.assertEqual(ci_cleanup.remove(paths), [str(p) for p in paths])
        self.assertEqual(
            (self.fs / installed("android")[0] / "sdk").read_bytes(),
            b"disposable",
        )

    def test_every_hosted_guard_and_container_refusal(self):
        for key in self.env:
            env = self.env | {key: "self-hosted"}
            with self.assertRaisesRegex(ValueError, "disposable"):
                ci_cleanup.plan(self.root, self.fs, env, [])
        for key, value in (
            ("TOOLCHAIN_CONTAINER", "1"),
            ("CHAINMAN_MODE", "container-nix"),
        ):
            with self.assertRaisesRegex(ValueError, "disposable"):
                ci_cleanup.plan(self.root, self.fs, self.env | {key: value}, [])

    def test_hosted_environment_requires_a_real_tool_cache(self):
        cache = self.fs / "opt/hostedtoolcache"
        cache.rename(self.fs / "opt/elsewhere")
        with self.assertRaisesRegex(ValueError, "hosted runner tool cache"):
            self.planned()

    def test_outward_link_skips_all_paths_of_only_that_sdk(self):
        target = self.fs / installed("haskell")[0] / "escape"
        target.symlink_to(self.root, target_is_directory=True)
        with contextlib.redirect_stderr(io.StringIO()) as warnings:
            self.assertEqual(self.planned(), self.expected("android", "dotnet"))
        self.assertIn("Skipping haskell", warnings.getvalue())
        self.assertTrue(target.is_symlink())

    def test_unreadable_subdirectory_refuses_the_plan(self):
        blocked = self.fs / installed("dotnet")[0] / "unreadable"
        blocked.mkdir()
        scandir = os.scandir

        def guarded(path):
            if path == str(blocked) or path == blocked:
                raise PermissionError("unreadable directory")
            return scandir(path)

        with patch.object(os, "scandir", side_effect=guarded):
            with self.assertRaisesRegex(ValueError, "dotnet.*unreadable"):
                self.planned()

    def test_actual_deletion_failure_propagates(self):
        paths = ci_cleanup.plan(self.root, self.fs, self.env, [])
        with patch.object(
            ci_cleanup.shutil, "rmtree", side_effect=PermissionError("denied")
        ):
            with self.assertRaises(PermissionError):
                ci_cleanup.remove(paths)
        self.assertTrue(all(p.exists() for p in paths))

    def test_only_listed_names_are_planned_and_absent_paths_are_skipped(self):
        self.assertEqual(self.planned(), self.expected(*LEGACY))
        self.configure(["swift", "hosted-go", "codeql"])
        (self.fs / installed("swift")[0] / "sdk").unlink()
        (self.fs / installed("swift")[0]).rmdir()
        self.assertEqual(self.planned(), self.expected("hosted-go", "codeql"))
        self.configure([])
        self.assertEqual(self.planned(), set())

    def test_every_declared_location_of_a_name_is_removed_together(self):
        self.assertGreater(len(installed("haskell")), 1)
        self.configure(sorted(ci_cleanup.SDK_PATHS))
        paths = ci_cleanup.plan(self.root, self.fs, self.env, [])
        self.assertEqual(
            {p.relative_to(self.fs).as_posix() for p in paths},
            self.expected(*ci_cleanup.SDK_PATHS),
        )
        inventory = ci_cleanup.inventory(self.root, self.fs, self.env, [])
        self.assertEqual(list(inventory), paths)
        self.assertEqual(set(inventory.values()), {len(b"disposable")})
        ci_cleanup.remove(paths)
        self.assertFalse(any(p.exists() for p in paths))
        # Shared parents of the declared directories are never candidates.
        for parent in ("usr/local", "usr/local/share", "usr/share", "opt"):
            self.assertTrue((self.fs / parent).is_dir())
        self.assertTrue((self.fs / "opt/hostedtoolcache").is_dir())

    def test_versioned_prefix_selects_only_matching_directories(self):
        self.configure(["julia"])
        local = self.fs / "usr/local"
        (local / "julia1.10.9").mkdir()
        (local / "julia-1.12.0").mkdir()
        for sibling in (
            "juli",
            "lib/julia1.0",
            "share/julia",
            "julia-tools",
            "julia1.2x",
        ):
            (local / sibling).mkdir(parents=True, exist_ok=True)
        self.assertEqual(
            self.planned(),
            {
                "usr/local/julia1.10.9",
                "usr/local/julia1.11.4",
                "usr/local/julia-1.12.0",
            },
        )

    def test_versioned_prefix_refuses_links_and_files(self):
        self.configure(["dotnet", "julia"])
        local = self.fs / "usr/local"
        link = local / "julia-current"
        link.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "julia.*symlink"):
            ci_cleanup.plan(self.root, self.fs, self.env, [])
        link.unlink()
        (local / "julia.txt").write_text("not an SDK")
        with self.assertRaisesRegex(ValueError, "julia.*directory"):
            ci_cleanup.plan(self.root, self.fs, self.env, [])
        (local / "julia.txt").unlink()
        self.assertEqual(self.planned(), self.expected("dotnet", "julia"))

    def test_symlinked_declared_directory_or_parent_rejects_whole_plan(self):
        ghcup = self.fs / installed("haskell")[1]
        (ghcup / "sdk").unlink()
        ghcup.rmdir()
        ghcup.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "haskell.*symlink"):
            ci_cleanup.plan(self.root, self.fs, self.env, [])
        ghcup.unlink()
        self.configure(["hosted-ruby"])
        cache = self.fs / "opt/hostedtoolcache"
        cache.rename(self.fs / "opt/elsewhere")
        cache.symlink_to(self.fs / "opt/elsewhere", target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink.*hostedtoolcache"):
            ci_cleanup.plan(self.root, self.fs, self.env, [])

    def test_unknown_and_malformed_names_are_rejected_by_name(self):
        self.configure(["dotnet", "docker", "usr/share/dotnet"])
        with self.assertRaisesRegex(
            ValueError, "Unknown disposable SDK docker, usr/share/dotnet;.*hosted-go"
        ):
            ci_cleanup.plan(self.root, self.fs, self.env, [])
        for value in ('"dotnet"', "[1]", '[["dotnet"]]'):
            (self.root / "toolchain.toml").write_text(
                f'schema=1\nmodules=["core"]\n[ci]\ndisposable_sdks={value}\n'
            )
            with self.assertRaises(ValueError):
                ci_cleanup.plan(self.root, self.fs, self.env, [])
        self.assertTrue((self.fs / installed("dotnet")[0] / "sdk").is_file())

    def test_declared_locations_stay_narrow_relative_directories(self):
        for sdk, locations in ci_cleanup.SDK_PATHS.items():
            self.assertTrue(locations, sdk)
            for location in locations:
                parts = Path(location).parts
                self.assertFalse(Path(location).is_absolute(), location)
                self.assertGreaterEqual(len(parts), 2, location)
                self.assertNotIn("..", parts, location)
                self.assertNotIn("*", "/".join(parts[:-1]), location)
                self.assertNotIn("?", location)
                self.assertNotIn("[", location)
                if "*" in parts[-1]:
                    # A versioned match keeps a distinctive literal prefix.
                    self.assertRegex(parts[-1], r"^[A-Za-z]{4,}\*$", location)
                    self.assertGreaterEqual(len(parts), 3, location)

    def test_privileged_removal_names_only_the_planned_directories(self):
        paths = ci_cleanup.plan(self.root, self.fs, self.env, [])
        calls = []

        def sudo(argv, check):
            calls.append(argv)
            self.assertTrue(check)
            ci_cleanup.shutil.rmtree(argv[-1])

        with patch.object(ci_cleanup.subprocess, "run", side_effect=sudo):
            removed = ci_cleanup.remove(paths, privileged=True)
        self.assertEqual(removed, [str(p) for p in paths])
        self.assertEqual(
            calls,
            [
                ["/usr/bin/sudo", "--non-interactive", "--", "rm", "-rf", "--", str(p)]
                for p in paths
            ],
        )


class ConsumerCleanupTests(HostedFilesystem):
    """A schema-3 project declares the list in its own configuration."""

    def configure(self, sdks, extra=""):
        names = ",".join(f'"{sdk}"' for sdk in sdks)
        (self.root / "chainman.toml").write_text(
            'schema=3\ninclude=["chainman/ci.toml"]\n[project]\nname="consumer"\n'
            + extra
        )
        (self.root / "chainman").mkdir(exist_ok=True)
        (self.root / "chainman/ci.toml").write_text(
            f"[ci]\ndisposable_sdks=[{names}]\n"
        )

    def isolated(self, mode):
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in HOSTED and not k.startswith(("GIT_", "CHAINMAN_", "TOOLCHAIN_"))
        }
        env.update(
            CHAINMAN_MODE=mode,
            TOOLCHAIN_DOWNLOAD_CACHE=str(self.base / "downloads"),
            PYTHONDONTWRITEBYTECODE="1",
        )
        return patch.dict(os.environ, env, clear=True)

    def test_included_ci_table_drives_the_default_project_module(self):
        self.configure(sorted(ci_cleanup.SDK_PATHS))
        self.assertEqual(self.planned(), self.expected(*ci_cleanup.SDK_PATHS))
        self.configure(["dotnet", "hosted-pypy"])
        self.assertEqual(self.planned(), self.expected("dotnet", "hosted-pypy"))

    def test_project_without_a_ci_table_plans_nothing(self):
        (self.root / "chainman.toml").write_text("schema=3\n")
        self.assertEqual(self.planned(), set())

    def test_guards_and_unknown_names_apply_to_consumer_configuration(self):
        self.configure(["dotnet"])
        with self.assertRaisesRegex(ValueError, "disposable"):
            ci_cleanup.plan(
                self.root, self.fs, self.env | {"RUNNER_ENVIRONMENT": "self-hosted"}, []
            )
        self.configure(["dotnet", "docker-images"])
        with self.assertRaisesRegex(ValueError, "Unknown disposable SDK docker-images"):
            ci_cleanup.plan(self.root, self.fs, self.env, [])

    def test_flutter_default_profile_keeps_the_android_sdk(self):
        self.configure(["android", "dotnet"], extra='default_profile="flutter"\n')
        self.assertEqual(self.planned(), self.expected("dotnet"))

    def command(self, *arguments, hosted=True, mode="host-nix"):
        """Run the public action against the fixture filesystem, never `/`."""
        inventory = ci_cleanup.inventory

        def fixture(root, filesystem, env, selected):
            self.assertEqual(filesystem, Path("/"))
            return inventory(root, self.fs, env, selected)

        output = io.StringIO()
        with (
            self.isolated(mode),
            patch.dict(os.environ, HOSTED if hosted else {}),
            patch.object(ci_cleanup, "inventory", side_effect=fixture),
            patch.object(ci_cleanup.platform, "system", return_value="Linux"),
            patch.object(chainman, "execute") as execute,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = chainman.main(["--root", str(self.root), "ci-prune", *arguments])
        # No profile is entered: that would download a shell before freeing disk.
        execute.assert_not_called()
        return result, [json.loads(line) for line in output.getvalue().splitlines()]

    def test_public_command_previews_then_removes_without_entering_a_profile(self):
        self.configure(["dotnet", "haskell", "julia"])
        expected = sorted(
            str(self.fs / relative)
            for relative in self.expected("dotnet", "haskell", "julia")
        )
        result, reports = self.command()
        self.assertEqual(result, 0)
        self.assertEqual(len(reports), 1)
        self.assertEqual(sorted(reports[0]["planned"]), expected)
        self.assertEqual(reports[0]["apparent_bytes"], 4 * len(b"disposable"))
        self.assertFalse(reports[0]["applied"])
        self.assertTrue(all(Path(path).is_dir() for path in expected))
        result, reports = self.command("--apply")
        self.assertEqual(result, 0)
        self.assertTrue(reports[0]["applied"])
        self.assertEqual(sorted(reports[1]["removed"]), expected)
        self.assertFalse(any(Path(path).exists() for path in expected))
        self.assertTrue((self.fs / installed("android")[0] / "sdk").is_file())
        self.assertEqual(
            self.command("--apply")[1],
            [{"planned": [], "apparent_bytes": 0, "applied": True}, {"removed": []}],
        )

    @patch.dict(os.environ, HOSTED)
    def test_public_command_refuses_other_hosts_modes_and_flag_misuse(self):
        self.configure(["dotnet"])
        for arguments, options in (
            (["--apply"], {"hosted": False}),
            (["--apply"], {"mode": "container-nix"}),
            (["--apply"], {"mode": "host"}),
            (["--sudo"], {}),
        ):
            with self.subTest(arguments=arguments, options=options):
                result, reports = self.command(*arguments, **options)
                self.assertNotEqual(result, 0)
                self.assertEqual(reports, [])
        self.assertTrue((self.fs / installed("dotnet")[0] / "sdk").is_file())


if __name__ == "__main__":
    unittest.main()
