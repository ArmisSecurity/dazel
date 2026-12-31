"""Bazel command construction and output base layout."""

import getpass
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from dazel.config import Config

OUTPUT_SUBDIRS = ("external", "action_cache", "execroot")
BAZEL_ROOT_MARKER = "/_bazel"
README_NAME = "README"
WORKSPACE_PREFIX = "WORKSPACE: "
CONTAINER_PREFIX = "CONTAINER: "


@dataclass(frozen=True, slots=True)
class OutputLayout:
    """Where bazel keeps its outputs on the host and which parts are bind mounted."""

    user_root: str = ""
    base: Path | None = None
    mount_dirs: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class WorkspaceMarker:
    """What dazel records in an output base: the workspace it belongs to and that workspace's container."""

    workspace: Path
    container: str


def write_workspace_marker(base: Path, marker: WorkspaceMarker) -> None:
    """Record on the host which workspace ``base`` belongs to, in bazel's own README format.

    Only the subdirectories of a base are bind mounted, so bazel's real README stays inside the
    container. Writing the same first line beside them lets host cleanup tools tell a base from an
    orphan: the container sees the workspace at the same path as the host. The container line is
    dazel's own, and tells its bases from those of a bazel on the host with the same output root.
    """
    (base / README_NAME).write_text(
        f"{WORKSPACE_PREFIX}{marker.workspace}\n\n"
        "Written by dazel; bazel's own README is inside the container.\n"
        f"{CONTAINER_PREFIX}{marker.container}\n",
        encoding="utf-8",
    )


def read_workspace_marker(base: Path) -> WorkspaceMarker | None:
    """Return what ``write_workspace_marker`` recorded for ``base``; ``None`` for a base dazel did not make."""
    try:
        lines = (base / README_NAME).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    if not lines or not lines[0].startswith(WORKSPACE_PREFIX) or not lines[-1].startswith(CONTAINER_PREFIX):
        return None
    workspace = Path(lines[0].removeprefix(WORKSPACE_PREFIX))
    container = lines[-1].removeprefix(CONTAINER_PREFIX)
    return WorkspaceMarker(workspace, container) if workspace.is_absolute() and container else None


def container_user_root() -> str:
    """Return the ``--output_user_root`` used inside the container for the default (root) user."""
    return f"/var/bazel/workspace/_bazel_{getpass.getuser()}"


def derive_user_root(directory: Path) -> str:
    """Infer the user output root from where the ``bazel-out`` symlink points, if anywhere."""
    real = str((directory / "bazel-out" / "..").resolve())
    if BAZEL_ROOT_MARKER not in real:
        return ""
    first, _, rest = real.partition(BAZEL_ROOT_MARKER)
    return f"{first}{BAZEL_ROOT_MARKER}{rest.split('/')[0]}"


def output_layout(cfg: Config, digest: str) -> OutputLayout:
    """Resolve the output base for a workspace; ``digest`` isolates it when non-empty."""
    user_root = cfg.bazel_user_output_root or derive_user_root(cfg.directory)
    if not user_root:
        return OutputLayout()
    base = (Path(user_root) / digest).resolve()
    names = (*OUTPUT_SUBDIRS, cfg.directory.resolve().name)
    return OutputLayout(user_root, base, tuple((base / name).resolve() for name in names))


def bazel_argv(cfg: Config, layout: OutputLayout, args: Sequence[str]) -> list[str]:
    """Return the full command run inside the container for the given bazel arguments."""
    if not cfg.command:
        return [*args]
    extra = [f"--bazelrc={cfg.bazel_rc_file}"] if cfg.bazel_rc_file else []
    if cfg.user:
        if layout.user_root:
            extra.append(f"--output_user_root={layout.user_root}")
    elif layout.base:
        extra += [f"--output_user_root={container_user_root()}", f"--output_base={layout.base}"]
    return [*cfg.command, *extra, *args]
