"""Run one task against a disposable copy of the project (`just chainman scratch-run`).

The copy is a fresh Git repository holding only HEAD's commit and tree. Its
working tree reproduces the caller's: tracked changes, deletions and untracked,
non-ignored files stay uncommitted, so `git rev-parse HEAD` and `git status`
answer as they do in the original (`--committed` leaves it clean). The child is
an ordinary top-level entry of that copy: it starts
from the environment recorded when the outer run entered, never from the
calling task's environment, and takes its own setup, admission and ports.

Copies live in `scratch.` transactions of the update-candidate store and share
its retention. Module-level code uses only the standard library: nested entry
loads it in the bootstrap interpreter, and only the copy phase needs updaters.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile

USAGE = (
    "usage: scratch-run [--committed] [--env NAME[=VALUE]]... [--output DIR] "
    "[--keep] TASK [-- ARGUMENTS...]"
)
NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Job budgets carry over; the port block does not (the parent may hold it).
BUDGET = (
    "CHAINMAN_PARALLELISM",
    "CHAINMAN_JOBS",
    "CHAINMAN_LANES",
    "CHAINMAN_JOBS_PER_LANE",
)
# User selections a fresh entry reads from its environment. Other CHAINMAN_*
# and TOOLCHAIN_* values describe the outer run and must not leak into a copy.
SELECTIONS = (
    "CHAINMAN_CONTAINER_ENGINE",
    "CHAINMAN_ENGINE",
    "CHAINMAN_NIX_BIN",
    "CHAINMAN_NIX_VOLUME",
    "CHAINMAN_CONTAINER_PLATFORM",
    "CHAINMAN_CONTAINER_NETWORK_MODE",
    "CHAINMAN_DEV_OUTPUT",
    "CHAINMAN_GITHUB_CREDENTIALS",
    "CHAINMAN_TIMING",
)
# Values the bootstrap container entry receives from its host launcher. A
# nested container child re-enters through the same launcher in that container.
CONTAINER_ENTRY = (
    "CHAINMAN_SOURCE_REVISION",
    "CHAINMAN_HOST_PLATFORM",
    "CHAINMAN_NIX_VOLUME",
    "CHAINMAN_CONTAINER_PLATFORM",
    "CHAINMAN_CONTAINER_NETWORK_MODE",
    "TOOLCHAIN_DOWNLOAD_CACHE",
)
# Variables that route Git to one particular repository. A copy is a different
# repository, even when the outer run was started from a Git hook.
GIT_ROUTING = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_GRAFT_FILE",
    "GIT_SHALLOW_FILE",
    "GIT_NAMESPACE",
    "GIT_QUARANTINE_PATH",
)
JUSTFILES = ("justfile", "Justfile", ".justfile")


@dataclass(frozen=True)
class Options:
    task: str
    arguments: tuple[str, ...] = ()
    committed: bool = False
    keep: bool = False
    output: str | None = None
    environment: tuple[tuple[str, str | None], ...] = ()


@dataclass
class Request:
    """What the caller asked for, resolved against the caller's environment."""

    root: str
    task: str
    arguments: list[str]
    committed: bool
    keep: bool
    mode: str
    nested: bool
    output: str | None = None
    environment: dict[str, str] = field(default_factory=dict)


def parse(arguments: Sequence[str]) -> Options:
    values = list(arguments)
    committed = keep = False
    output: str | None = None
    environment: list[tuple[str, str | None]] = []
    while values and values[0].startswith("-"):
        option = values.pop(0)
        name, separator, inline = option.partition("=")
        if option == "--committed":
            committed = True
        elif option == "--keep":
            keep = True
        elif name in {"--env", "--output"}:
            if separator:
                value = inline
            elif values:
                value = values.pop(0)
            else:
                raise ValueError(f"{name} requires a value; {USAGE}")
            if name == "--output":
                if output is not None or not value:
                    raise ValueError(f"Specify one nonempty --output DIR; {USAGE}")
                output = value
            else:
                variable, assigned, content = value.partition("=")
                if not NAME.fullmatch(variable):
                    raise ValueError(f"Invalid environment variable name: {variable!r}")
                if variable.startswith(("CHAINMAN_", "TOOLCHAIN_")):
                    raise ValueError(
                        f"{variable} is reserved; Chainman sets the child's own values"
                    )
                environment.append((variable, content if assigned else None))
        else:
            raise ValueError(f"Unknown scratch-run option {option}; {USAGE}")
    if not values:
        raise ValueError(USAGE)
    task, *rest = values
    if rest[:1] == ["--"]:
        rest = rest[1:]
    return Options(task, tuple(rest), committed, keep, output, tuple(environment))


def request(
    root: Path,
    options: Options,
    caller: Mapping[str, str],
    *,
    mode: str,
    nested: bool,
    directory: Path,
) -> Request:
    """Resolve caller-relative values before anything leaves the caller's context."""
    if mode not in {"host-nix", "container-nix"}:
        raise ValueError("Scratch runs require host-nix or container-nix mode")
    environment = {}
    for name, value in options.environment:
        if value is None:
            if name not in caller:
                raise ValueError(f"--env {name} is not set in the calling environment")
            value = caller[name]
        environment[name] = value
    for name in BUDGET:
        if name in caller:
            environment[name] = caller[name]
    output = None
    if options.output is not None:
        output = os.path.abspath(directory / options.output)
        if "\n" in output or "\r" in output:
            raise ValueError("Scratch output paths cannot contain newlines")
    return Request(
        str(root),
        options.task,
        list(options.arguments),
        options.committed,
        options.keep,
        mode,
        nested,
        output,
        environment,
    )


def transaction(path: str) -> Path:
    """Accept only a private scratch transaction created by the native supervisor."""
    candidate = Path(path)
    if (
        not candidate.is_absolute()
        or os.path.normpath(path) != path
        or not candidate.name.startswith("scratch.")
        or candidate.parent.name != "v1"
    ):
        raise ValueError("Invalid scratch transaction path")
    for item in (candidate, candidate / "control", candidate / "runs"):
        details = item.lstat()
        if (
            not stat.S_ISDIR(details.st_mode)
            or details.st_uid != os.geteuid()
            or details.st_mode & 0o077
        ):
            raise ValueError(f"Scratch transaction is not private: {item}")
    return candidate


def recorded(path: Path) -> dict[str, str]:
    """Read the NUL-separated environment recorded at the outer entry."""
    details = path.lstat()
    if (
        not stat.S_ISREG(details.st_mode)
        or details.st_uid != os.geteuid()
        or details.st_mode & 0o077
    ):
        raise ValueError("The recorded entry environment must be a private file")
    values = {}
    for item in path.read_bytes().split(b"\0"):
        if item:
            name, separator, value = os.fsdecode(item).partition("=")
            if separator and NAME.fullmatch(name):
                values[name] = value
    return values


def child_environment(
    entry: Mapping[str, str], selected: Request, copy: Path
) -> dict[str, str]:
    env = {
        name: value
        for name, value in entry.items()
        if not name.startswith(("CHAINMAN_", "TOOLCHAIN_"))
        and name not in GIT_ROUTING
        and name not in {"IN_NIX_SHELL", "OLDPWD"}
    }
    env.update({name: entry[name] for name in SELECTIONS if name in entry})
    env.update(selected.environment)
    env.update(
        CHAINMAN_MODE=selected.mode,
        CHAINMAN_SETUP="auto",
        CHAINMAN_SCRATCH_ACTIVE="1",
        PWD=str(copy),
    )
    if selected.output is not None:
        env["CHAINMAN_SCRATCH_OUTPUT"] = selected.output
    if selected.nested and selected.mode == "container-nix":
        env.update({name: entry[name] for name in CONTAINER_ENTRY if name in entry})
        env.update(
            CHAINMAN_BOOTSTRAP_CONTAINER="1",
            TOOLCHAIN_CONTAINER="1",
            CHAINMAN_PROJECT_ROOT=str(copy),
        )
    return env


def justfile(copy: Path) -> Path:
    for name in JUSTFILES:
        path = copy / name
        if path.is_file() and not path.is_symlink():
            return path
    raise ValueError("The scratch copy has no justfile with a chainman recipe")


def launcher(transaction_path: Path) -> str:
    value = (transaction_path / "control/entry-launcher").read_text().rstrip("\n")
    if not value.startswith("/") or "\n" in value or not os.access(value, os.X_OK):
        raise ValueError("The recorded container entry launcher is unusable")
    return value


def check_container_child(
    copy: Path, selected: Request, entry: Mapping[str, str]
) -> None:
    """A nested container child runs in the parent's container with its transport.

    The parent's launcher realized only its own runtime and mounts, and setup in
    a container must never run with mounts that the parent alone authorized.
    """
    import admission
    import execution_transport
    import git_runtime
    import source_roots
    import toolchain as tc
    import workflows

    pin = git_runtime.pin(tc.regular_input(copy, "chainman.lock"))
    if pin != entry.get("CHAINMAN_SOURCE_REVISION"):
        raise ValueError(
            "The copy pins a different Chainman revision than this container runs; "
            "start scratch-run from the host or use host-nix"
        )
    cfg = workflows.configuration(copy)
    tasks = workflows.declarations(cfg, "tasks")
    if selected.task not in tasks:
        raise ValueError(f"Unknown task in the scratch copy: {selected.task}")
    if admission.graph(copy, cfg, [selected.task])["services"]:
        raise ValueError(
            "A scratch run inside a container cannot own services; use host-nix"
        )
    transport = source_roots.compose_transport(
        execution_transport.effective(cfg, tasks[selected.task]),
        source_roots.inventory(copy, cfg, os.environ),
    )
    active = json.loads(
        os.environ.get("CHAINMAN_ACTIVE_TRANSPORT", '{"mounts": [], "ports": []}')
    )
    if not execution_transport.equivalent(transport, active):
        raise ValueError(
            "The scratch task needs different container transport; use host-nix"
        )


def transfer_head(root: Path, copy: Path, head: str) -> None:
    """Give the Git repository COPY only HEAD's commit and tree, as a shallow HEAD."""
    import updates

    lister = subprocess.Popen(
        ["git", "rev-list", "--objects", "--no-walk", head],
        cwd=root,
        stdout=subprocess.PIPE,
    )
    packer = subprocess.Popen(
        ["git", "pack-objects", "--stdout", "-q"],
        cwd=root,
        stdin=lister.stdout,
        stdout=subprocess.PIPE,
    )
    if lister.stdout is None or packer.stdout is None:
        raise ValueError("Cannot stream HEAD's objects")
    lister.stdout.close()
    indexed = subprocess.run(
        ["git", "index-pack", "--stdin"],
        cwd=copy,
        stdin=packer.stdout,
        stdout=subprocess.DEVNULL,
        check=False,
    )
    packer.stdout.close()
    if (lister.wait(), packer.wait(), indexed.returncode) != (0, 0, 0):
        raise ValueError("scratch-run could not copy HEAD's objects")
    (copy / ".git/shallow").write_text(head + "\n")
    updates.git(copy, "update-ref", "HEAD", head)
    updates.git(copy, "read-tree", head)


def copy_project(root: Path, copy: Path, committed: bool) -> str:
    """Create the copy and return the original HEAD it reports."""
    import updates

    if (
        Path(updates.git(root, "rev-parse", "--show-toplevel")).resolve()
        != root.resolve()
    ):
        raise ValueError("scratch-run copies a whole repository; run it from its root")
    head = updates.git(root, "rev-parse", "--verify", "HEAD^{commit}")
    for entry in updates.git(root, "ls-files", "--cached", "-v", "-z").split("\0"):
        if entry and (entry[0].islower() or entry[0] == "S"):
            raise ValueError(
                "scratch-run cannot copy files hidden by assume-unchanged, "
                "skip-worktree or sparse checkout flags"
            )
    if committed:
        with updates.preview_git_environment():
            updates.copy_submodule(root, copy, head, preserve_modes=False)
        return head
    # Global excludes are part of what the user considers ignored; read them
    # before the copy's own Git configuration isolation takes effect.
    before = updates.snapshot(root)
    copy.mkdir()
    with updates.preview_git_environment():
        updates.git(
            copy,
            "init",
            "-q",
            "-b",
            "scratch",
            "--object-format=" + updates.git(root, "rev-parse", "--show-object-format"),
        )
        transfer_head(root, copy, head)
        # The index holds HEAD's tree, so changes, deletions and untracked
        # files remain uncommitted in the copy as they are in the original.
        updates.copy_sources(root, copy, before)
    return head


def prepare(directory: Path) -> int:
    """Copy the project and write the native supervisor's command."""
    import toolchain as tc

    transaction_path = transaction(str(directory.parent.parent))
    if directory.parent != transaction_path / "runs" or not directory.name.startswith(
        "run."
    ):
        raise ValueError("Invalid scratch run directory")
    selected = Request(**json.loads((directory / "request.json").read_text()))
    root = Path(selected.root)
    entry = recorded(transaction_path / "control/entry-environment")
    copy = directory / "copy"
    head = copy_project(root, copy, selected.committed)
    env = child_environment(entry, selected, copy)
    if selected.nested and selected.mode == "container-nix":
        check_container_child(copy, selected, entry)
        argv = [launcher(transaction_path), "run", selected.task, *selected.arguments]
    else:
        # The copy's own recipe fetches its own pin, as if the user typed it there.
        argv = [
            "just",
            "--justfile",
            str(justfile(copy)),
            "--working-directory",
            str(copy),
            "chainman",
            "run",
            selected.task,
            *selected.arguments,
        ]
        if selected.mode == "container-nix":
            # The host launcher adds the transaction label and output mount.
            options = directory / "child-options"
            tc.atomic_bytes(options, b"")
            env["CHAINMAN_CONTAINER_OPTIONS_FILE"] = str(options)
    if selected.output is not None:
        tc.atomic_bytes(directory / "output", os.fsencode(selected.output) + b"\n")
        if selected.nested or selected.mode == "host-nix":
            # A host launcher creates it for a container-mode top-level run.
            Path(selected.output).mkdir(parents=True, exist_ok=True)
    tc.atomic_json(
        directory / "state.json",
        {"root": selected.root, "head": head, "task": selected.task, "copy": str(copy)},
    )
    tc.atomic_json(
        directory / "command.json",
        {
            "argv": argv,
            "directory": str(copy),
            "environment": env,
            "owner_fd": 0,
            "keep": selected.keep,
            "shutdown_seconds": 10,
        },
    )
    return 0


def new_run(transaction_path: Path, selected: Request) -> Path:
    directory = Path(tempfile.mkdtemp(prefix="run.", dir=transaction_path / "runs"))
    directory.chmod(0o700)
    (directory / "request.json").write_text(json.dumps(asdict(selected)))
    return directory


def top_level(root: Path, arguments: Sequence[str]) -> int:
    """`_scratch-prepare TRANSACTION ARGUMENTS...` from the host launcher."""
    if not arguments:
        raise ValueError(USAGE)
    transaction_path = transaction(arguments[0])
    entry = recorded(transaction_path / "control/entry-environment")
    options = parse(arguments[1:])
    mode = entry.get("CHAINMAN_MODE", "host-nix")
    selected = request(root, options, entry, mode=mode, nested=False, directory=root)
    directory = new_run(transaction_path, selected)
    prepare(directory)
    import toolchain as tc

    # The host launcher reads this instead of parsing launcher output.
    tc.atomic_bytes(transaction_path / "control/run", os.fsencode(directory) + b"\n")
    return 0


def nested(root: Path, arguments: Sequence[str]) -> int:
    """Start a scratch run from inside an active task of this project."""
    import native_tasks
    import toolchain as tc

    if os.environ.get("CHAINMAN_SCRATCH_ACTIVE"):
        raise ValueError("A scratch run cannot start another scratch run")
    value = os.environ.get("CHAINMAN_SCRATCH_TRANSACTION")
    if not value:
        raise ValueError(
            "This task cannot start scratch runs; declare scratch_runs = true on it"
        )
    transaction_path = transaction(value)
    options = parse(arguments)
    selected = request(
        root,
        options,
        os.environ,
        mode=os.environ.get("CHAINMAN_ACTIVE_MODE", ""),
        nested=True,
        directory=Path.cwd(),
    )
    directory = new_run(transaction_path, selected)
    # The copy phase needs the updater libraries; chainman.py provides them.
    prepared = tc.managed_run(
        [
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).resolve().parent / "isolated.py"),
            "chainman.py",
            "--root",
            str(root),
            "_scratch-prepare",
            "--nested",
            str(directory),
        ],
        check=False,
    ).returncode
    if prepared:
        print(
            f"Chainman: scratch run not started; inspect {directory}", file=sys.stderr
        )
        return prepared
    with tc.nix_temporary_directory("chainman-scratch-") as temporary:
        controller = native_tasks.controller(Path(temporary))
        with native_tasks.caller_lifetime() as owner:
            command = directory / "command.json"
            spec = json.loads(command.read_text())
            spec["owner_fd"] = owner
            tc.atomic_json(command, spec)
            # The child owns the terminal and its own process group. A terminal
            # interrupt reaches it directly; this caller only waits for status.
            previous = signal.signal(signal.SIGINT, signal.SIG_IGN)
            try:
                process = subprocess.Popen(
                    [str(controller), "scratch-exec", str(directory)],
                    pass_fds=(owner,),
                )
                return process.wait()
            finally:
                signal.signal(signal.SIGINT, previous)


def main(root: Path, arguments: Sequence[str]) -> int:
    """Internal `_scratch-prepare` entry."""
    if arguments[:1] == ["--nested"]:
        if len(arguments) != 2:
            raise ValueError("Nested scratch preparation requires its run directory")
        return prepare(Path(arguments[1]))
    return top_level(root, arguments)
