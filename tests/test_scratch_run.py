"""Scratch copies: options, environment reconstruction and real Git copy fidelity."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import bootstrap_plan
import host_execution
import scratch_run
import workflows

PIN = "a" * 40


def git(root, *args):
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


class OptionTests(unittest.TestCase):
    def test_options_precede_the_task_and_arguments_are_literal(self):
        options = scratch_run.parse(
            [
                "--committed",
                "--env",
                "PLAIN",
                "--env=SET=a=b",
                "--output=out",
                "--keep",
                "verify",
                "--",
                "--in-place",
                "--env",
            ]
        )
        self.assertEqual(options.task, "verify")
        self.assertEqual(options.arguments, ("--in-place", "--env"))
        self.assertTrue(options.committed and options.keep)
        self.assertEqual(options.output, "out")
        self.assertEqual(options.environment, (("PLAIN", None), ("SET", "a=b")))
        self.assertEqual(scratch_run.parse(["check", "--x"]).arguments, ("--x",))

    def test_invalid_options_are_refused(self):
        for arguments, message in (
            ([], "usage"),
            (["--keep"], "usage"),
            (["--unknown", "check"], "Unknown"),
            (["--env"], "requires a value"),
            (["--env", "1BAD", "check"], "Invalid environment"),
            (["--env", "CHAINMAN_MODE=x", "check"], "reserved"),
            (["--env", "TOOLCHAIN_X", "check"], "reserved"),
            (["--output", "a", "--output", "b", "check"], "one nonempty"),
            (["--output=", "check"], "one nonempty"),
        ):
            with self.subTest(arguments=arguments):
                with self.assertRaisesRegex(ValueError, message):
                    scratch_run.parse(arguments)

    def test_request_resolves_caller_values_and_keeps_only_job_budgets(self):
        options = scratch_run.parse(
            ["--env", "FROM_CALLER", "--env", "GIVEN=1", "--output", "out", "check"]
        )
        caller = {
            "FROM_CALLER": "caller",
            "CHAINMAN_JOBS": "3",
            "CHAINMAN_LANES": "2",
            "CHAINMAN_PORT_BASE": "41000",
        }
        selected = scratch_run.request(
            Path("/project"),
            options,
            caller,
            mode="host-nix",
            nested=True,
            directory=Path("/project/sub"),
        )
        self.assertEqual(
            selected.environment,
            {
                "FROM_CALLER": "caller",
                "GIVEN": "1",
                "CHAINMAN_JOBS": "3",
                "CHAINMAN_LANES": "2",
            },
        )
        self.assertEqual(selected.output, "/project/sub/out")
        with self.assertRaisesRegex(ValueError, "not set"):
            scratch_run.request(
                Path("/p"),
                scratch_run.parse(["--env", "MISSING", "check"]),
                {},
                mode="host-nix",
                nested=False,
                directory=Path("/p"),
            )
        with self.assertRaisesRegex(ValueError, "host-nix or container-nix"):
            scratch_run.request(
                Path("/p"),
                options,
                caller,
                mode="host",
                nested=False,
                directory=Path("/p"),
            )

    def test_child_environment_starts_from_the_recorded_entry(self):
        entry = {
            "PATH": "/host/bin",
            "HOME": "/home/user",
            "GIT_DIR": "/project/.git",
            "GIT_INDEX_FILE": "/project/.git/index",
            "GIT_CONFIG_GLOBAL": "/home/user/.gitconfig",
            "IN_NIX_SHELL": "impure",
            "CHAINMAN_ROOT": "/project",
            "CHAINMAN_ACTIVE_PROFILE": "default",
            "CHAINMAN_SCRATCH_TRANSACTION": "/cache/scratch.x",
            "CHAINMAN_CONTAINER_ENGINE": "podman",
            "CHAINMAN_SOURCE_REVISION": PIN,
            "TOOLCHAIN_LOCK_FD": "5",
            "TOOLCHAIN_DOWNLOAD_CACHE": "/chainman-downloads",
        }
        selected = scratch_run.Request(
            "/project",
            "check",
            [],
            False,
            False,
            "host-nix",
            True,
            "/out",
            {"GIVEN": "1", "CHAINMAN_JOBS": "2"},
        )
        env = scratch_run.child_environment(entry, selected, Path("/copy"))
        self.assertEqual(
            env,
            {
                "PATH": "/host/bin",
                "HOME": "/home/user",
                "GIT_CONFIG_GLOBAL": "/home/user/.gitconfig",
                "CHAINMAN_CONTAINER_ENGINE": "podman",
                "GIVEN": "1",
                "CHAINMAN_JOBS": "2",
                "CHAINMAN_MODE": "host-nix",
                "CHAINMAN_SETUP": "auto",
                "CHAINMAN_SCRATCH_ACTIVE": "1",
                "CHAINMAN_SCRATCH_OUTPUT": "/out",
                "PWD": "/copy",
            },
        )
        selected.mode = "container-nix"
        env = scratch_run.child_environment(entry, selected, Path("/copy"))
        self.assertEqual(env["CHAINMAN_BOOTSTRAP_CONTAINER"], "1")
        self.assertEqual(env["TOOLCHAIN_CONTAINER"], "1")
        self.assertEqual(env["CHAINMAN_PROJECT_ROOT"], "/copy")
        self.assertEqual(env["CHAINMAN_SOURCE_REVISION"], PIN)
        self.assertEqual(env["TOOLCHAIN_DOWNLOAD_CACHE"], "/chainman-downloads")
        self.assertNotIn("TOOLCHAIN_LOCK_FD", env)


class ConfigurationTests(unittest.TestCase):
    def project(self, text):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name).resolve()
        (root / "chainman.toml").write_text(text)
        return root

    def test_plan_marks_graphs_that_may_start_scratch_runs(self):
        root = self.project(
            "schema=3\n[tasks.inner]\ncommands=[['true']]\nscratch_runs=true\n"
            "[tasks.outer]\ncommands=[['true']]\ndepends_on=['inner']\n"
            "[tasks.plain]\ncommands=[['true']]\n"
        )
        for task in ("inner", "outer"):
            with self.subTest(task=task):
                self.assertIn(
                    "--scratch-runs", bootstrap_plan.plan(root, "run", task)[1]
                )
        self.assertNotIn("--scratch-runs", bootstrap_plan.plan(root, "run", "plain")[1])
        self.assertNotIn(
            "--scratch-runs", bootstrap_plan.plan(root, "_update-prepare", "inner")[1]
        )

    def test_scratch_runs_is_a_boolean_without_services(self):
        root = self.project(
            "schema=3\n[tasks.check]\ncommands=[['true']]\nscratch_runs='yes'\n"
        )
        with self.assertRaisesRegex(ValueError, "scratch_runs must be boolean"):
            workflows.configuration(root)
        root = self.project(
            "schema=3\n[services.db]\ncommand=['true']\n"
            "[tasks.check]\ncommands=[['true']]\nservices=['db']\nscratch_runs=true\n"
        )
        with self.assertRaisesRegex(ValueError, "cannot acquire services"):
            workflows.configuration(root)

    def test_caller_installed_mode_refuses_scratch_tasks(self):
        with self.assertRaisesRegex(ValueError, "scratch_runs"):
            host_execution.validate_tasks(
                {"check": {"commands": [["true"]], "scratch_runs": True}}, ["check"]
            )


class CopyTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.home = base / "home"
        self.home.mkdir()
        (self.home / "global-ignore").write_text("secret.local\n")
        (self.home / ".gitconfig").write_text(
            f"[core]\n\texcludesFile = {self.home / 'global-ignore'}\n"
        )
        environment = patch.dict(
            os.environ,
            {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.home / "config")},
        )
        environment.start()
        self.addCleanup(environment.stop)
        for name in [key for key in os.environ if key.startswith("GIT_")]:
            removed = patch.dict(os.environ)
            removed.start()
            self.addCleanup(removed.stop)
            del os.environ[name]
        self.root = base / "project"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        files = {
            ".gitignore": "build/\n",
            "chainman.lock": PIN + "\n",
            "chainman.toml": "schema=3\n[tasks.check]\ncommands=[['true']]\n",
            "justfile": "chainman +args:\n    true\n",
            "a.txt": "committed\n",
            "deleted.txt": "deleted\n",
            "run.sh": "#!/bin/sh\n",
        }
        for name, text in files.items():
            (self.root / name).write_text(text)
        (self.root / "run.sh").chmod(0o755)
        (self.root / "link").symlink_to("a.txt")
        git(self.root, "add", "-A")
        git(
            self.root,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "Fixture",
        )
        self.head = git(self.root, "rev-parse", "HEAD")
        (self.root / "a.txt").write_text("working\n")
        (self.root / "deleted.txt").unlink()
        (self.root / "new.txt").write_text("untracked\n")
        (self.root / "build").mkdir()
        (self.root / "build/out.bin").write_text("ignored\n")
        (self.root / "secret.local").write_text("globally ignored\n")
        self.store = base / "cache/chainman/updates/v1"
        self.transaction = self.store / "scratch.fixture"
        for path in (
            self.store,
            self.transaction,
            self.transaction / "control",
            self.transaction / "runs",
        ):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.chmod(0o700)
        self.entry = {
            "PATH": "/host/bin",
            "HOME": "/home/user",
            "CHAINMAN_MODE": "host-nix",
            "CHAINMAN_SOURCE_REVISION": PIN,
        }
        self.record(self.entry)

    def record(self, entry):
        path = self.transaction / "control/entry-environment"
        path.write_bytes(
            b"".join(f"{key}={value}".encode() + b"\0" for key, value in entry.items())
        )
        path.chmod(0o600)

    def files(self, root):
        return sorted(
            str(path.relative_to(root))
            for path in root.rglob("*")
            if ".git" not in path.relative_to(root).parts and not path.is_dir()
        )

    def test_working_copy_holds_head_with_changes_and_untracked_sources(self):
        copy = self.transaction / "copy"
        self.assertEqual(scratch_run.copy_project(self.root, copy, False), self.head)
        self.assertEqual(
            self.files(copy),
            [
                ".gitignore",
                "a.txt",
                "chainman.lock",
                "chainman.toml",
                "justfile",
                "link",
                "new.txt",
                "run.sh",
            ],
        )
        self.assertEqual((copy / "a.txt").read_text(), "working\n")
        self.assertEqual(os.readlink(copy / "link"), "a.txt")
        self.assertTrue((copy / "run.sh").stat().st_mode & stat.S_IXUSR)
        # The copy reports the original HEAD, without history, and the same
        # uncommitted changes, so tools that record the source see the truth.
        self.assertEqual(git(copy, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(copy, "rev-list", "--count", "HEAD"), "1")
        self.assertEqual(
            sorted(
                line.strip() for line in git(copy, "status", "--porcelain").splitlines()
            ),
            ["?? new.txt", "D deleted.txt", "M a.txt"],
        )
        self.assertEqual(git(copy, "fsck", "--no-progress"), "")
        self.assertEqual(git(copy, "remote"), "")
        # The original repository is untouched.
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.head)
        self.assertIn("new.txt", git(self.root, "status", "--porcelain"))

    def test_committed_copy_is_head_alone(self):
        copy = self.transaction / "copy"
        self.assertEqual(scratch_run.copy_project(self.root, copy, True), self.head)
        self.assertEqual(
            self.files(copy),
            [
                ".gitignore",
                "a.txt",
                "chainman.lock",
                "chainman.toml",
                "deleted.txt",
                "justfile",
                "link",
                "run.sh",
            ],
        )
        self.assertEqual((copy / "a.txt").read_text(), "committed\n")
        self.assertEqual(git(copy, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(copy, "status", "--porcelain"), "")

    def test_escaping_symlinks_and_hidden_index_entries_are_refused(self):
        (self.root / "escape").symlink_to("../outside")
        with self.assertRaisesRegex(ValueError, "escaping"):
            scratch_run.copy_project(self.root, self.transaction / "copy", False)
        (self.root / "escape").unlink()
        git(self.root, "update-index", "--skip-worktree", "a.txt")
        with self.assertRaisesRegex(ValueError, "skip-worktree"):
            scratch_run.copy_project(self.root, self.transaction / "copy-2", False)

    def test_transactions_must_be_private_scratch_directories(self):
        self.assertEqual(
            scratch_run.transaction(str(self.transaction)), self.transaction
        )
        for value in (
            "relative/scratch.x",
            str(self.store / "candidate.x"),
            str(self.transaction) + "/",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                scratch_run.transaction(value)
        (self.transaction / "runs").chmod(0o755)
        with self.assertRaisesRegex(ValueError, "not private"):
            scratch_run.transaction(str(self.transaction))

    def run_directory(self, options, *, mode, nested):
        selected = scratch_run.request(
            self.root,
            scratch_run.parse(options),
            {"GIVEN": "caller", "CHAINMAN_JOBS": "4"},
            mode=mode,
            nested=nested,
            directory=self.root,
        )
        directory = scratch_run.new_run(self.transaction, selected)
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        return directory

    def test_host_child_enters_the_copy_through_its_own_recipe(self):
        directory = self.run_directory(
            ["--env", "GIVEN", "--output", "out", "--keep", "check", "--", "-x"],
            mode="host-nix",
            nested=True,
        )
        self.assertEqual(scratch_run.prepare(directory), 0)
        copy = directory / "copy"
        command = json.loads((directory / "command.json").read_text())
        self.assertEqual(
            command["argv"],
            [
                "just",
                "--justfile",
                str(copy / "justfile"),
                "--working-directory",
                str(copy),
                "chainman",
                "run",
                "check",
                "-x",
            ],
        )
        self.assertEqual(command["directory"], str(copy))
        self.assertTrue(command["keep"])
        self.assertEqual(command["environment"]["PATH"], "/host/bin")
        self.assertEqual(command["environment"]["GIVEN"], "caller")
        self.assertEqual(command["environment"]["CHAINMAN_JOBS"], "4")
        self.assertEqual(
            command["environment"]["CHAINMAN_SCRATCH_OUTPUT"], str(self.root / "out")
        )
        self.assertNotIn("CHAINMAN_SOURCE_REVISION", command["environment"])
        self.assertTrue((self.root / "out").is_dir())
        self.assertEqual(
            (directory / "output").read_text(), str(self.root / "out") + "\n"
        )
        state = json.loads((directory / "state.json").read_text())
        self.assertEqual(state["head"], self.head)

    def test_top_level_container_child_gets_a_host_options_file(self):
        self.record(dict(self.entry, CHAINMAN_MODE="container-nix"))
        self.assertEqual(
            scratch_run.top_level(
                self.root,
                [str(self.transaction), "--output", "/nonexistent/out", "check"],
            ),
            0,
        )
        directory = Path((self.transaction / "control/run").read_text().rstrip("\n"))
        command = json.loads((directory / "command.json").read_text())
        self.assertEqual(command["argv"][0], "just")
        self.assertEqual(
            command["environment"]["CHAINMAN_CONTAINER_OPTIONS_FILE"],
            str(directory / "child-options"),
        )
        self.assertEqual(command["environment"]["CHAINMAN_MODE"], "container-nix")
        # The host launcher, not the preparation container, creates the output.
        self.assertFalse(Path("/nonexistent/out").exists())

    def test_nested_container_child_reenters_the_recorded_launcher(self):
        launcher = self.transaction / "launcher.sh"
        launcher.write_text("#!/bin/sh\n")
        launcher.chmod(0o755)
        (self.transaction / "control/entry-launcher").write_text(f"{launcher}\n")
        directory = self.run_directory(
            ["check", "arg"], mode="container-nix", nested=True
        )
        self.assertEqual(scratch_run.prepare(directory), 0)
        command = json.loads((directory / "command.json").read_text())
        self.assertEqual(command["argv"], [str(launcher), "run", "check", "arg"])
        self.assertEqual(
            command["environment"]["CHAINMAN_PROJECT_ROOT"], str(directory / "copy")
        )
        self.assertEqual(command["environment"]["CHAINMAN_BOOTSTRAP_CONTAINER"], "1")

    def test_nested_container_child_refuses_what_its_container_cannot_provide(self):
        launcher = self.transaction / "launcher.sh"
        launcher.write_text("#!/bin/sh\n")
        launcher.chmod(0o755)
        (self.transaction / "control/entry-launcher").write_text(f"{launcher}\n")
        cases = (
            ("chainman.lock", "b" * 40 + "\n", "different Chainman revision"),
            (
                "chainman.toml",
                "schema=3\n[services.db]\ncommand=['true']\n"
                "[tasks.check]\ncommands=[['true']]\nservices=['db']\n",
                "cannot own services",
            ),
            (
                "chainman.toml",
                "schema=3\n[tasks.check]\ncommands=[['true']]\n"
                "[tasks.check.transport]\nports=['127.0.0.1:8080:8080']\n",
                "different container transport",
            ),
        )
        for name, text, message in cases:
            original = (self.root / name).read_text()
            (self.root / name).write_text(text)
            try:
                with self.subTest(message=message):
                    directory = self.run_directory(
                        ["check"], mode="container-nix", nested=True
                    )
                    with self.assertRaisesRegex(ValueError, message):
                        scratch_run.prepare(directory)
            finally:
                (self.root / name).write_text(original)

    def test_nested_entry_requires_an_opted_in_task_and_refuses_recursion(self):
        with patch.dict(os.environ, {"CHAINMAN_SCRATCH_ACTIVE": "1"}):
            with self.assertRaisesRegex(ValueError, "another scratch run"):
                scratch_run.nested(self.root, ["check"])
        with patch.dict(os.environ):
            os.environ.pop("CHAINMAN_SCRATCH_ACTIVE", None)
            os.environ.pop("CHAINMAN_SCRATCH_TRANSACTION", None)
            with self.assertRaisesRegex(ValueError, "scratch_runs = true"):
                scratch_run.nested(self.root, ["check"])


if __name__ == "__main__":
    unittest.main()
