"""Small admission boundary for caller-maintained, unprovisioned execution."""

from collections.abc import Mapping, Sequence
from pathlib import Path

from adapter_data import table
import toolchain as tc


def validate_action(root: Path, action: str) -> None:
    cfg = tc.config(root)
    allowed = {
        "exec",
        "shell",
        "version",
        "config",
        "explain",
        "preflight",
        "doctor",
        "setup",
        "setup-status",
        "run",
        "_recipe-plan",
        "_verification-plan",
        "_verification-identity",
    }
    reserved = {
        "module",
        "modules",
        "clean",
        "cache-prune",
        "cache-status",
        "update-cache-status",
        "update-cache-prune",
        "ci-prune",
        "sdk-doctor",
        "nix-update",
        "chainman-update",
    }
    unsupported = (
        action.startswith(("deps-", "_"))
        and action
        not in {"_recipe-plan", "_verification-plan", "_verification-identity"}
    ) or action in reserved
    if unsupported or (
        action not in allowed and action not in table(cfg.get("tasks", {}), "Tasks")
    ):
        raise ValueError(
            f"{action} requires CHAINMAN_MODE=host-nix or container-nix; "
            "host execution supports ordinary tasks, setup and inspection only"
        )
    if cfg["schema"] not in (2, 3) and action in {"run", "setup"}:
        raise ValueError("Host tasks and setup require schema 3 workflows")


def validate_tasks(tasks: Mapping[str, object], names: Sequence[str]) -> None:
    # Inspect the complete graph before leases, setup or earlier tasks can have
    # effects. Native containment is a task contract, never silently disabled.
    for name in names:
        spec = table(tasks[name], "Task")
        required = [
            key
            for key in (
                "services",
                "exclusive_services",
                "wait_for_services",
                "cleanup_children",
                "scratch_runs",
                "timeout_seconds",
                "timeout_env",
            )
            if spec.get(key)
        ]
        if required:
            raise ValueError(
                f"Task {name} requires Nix execution ({', '.join(required)}); "
                "select CHAINMAN_MODE=host-nix or container-nix"
            )


def validate_recipe(root: Path, name: str) -> None:
    """Admit the whole sequential recipe before its first operation starts."""
    import recipes
    import workflows

    commands = recipes.actions(tc.config(root)).get(name)
    if commands is None:
        raise ValueError(f"Unknown standard recipe: {name}")
    for command in commands:
        validate_action(root, command[0])
        if command[0] == "run":
            tasks = workflows.declarations(workflows.configuration(root), "tasks")
            validate_tasks(tasks, workflows.order(tasks, [command[1]]))
