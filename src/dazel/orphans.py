"""Removal of the containers and output bases of workspaces that no longer exist."""

import subprocess
from dataclasses import dataclass
from pathlib import Path

from dazel import docker
from dazel.bazel import WorkspaceMarker, read_workspace_marker
from dazel.clean import UnsafeCleanError, remove_tree_as_root
from dazel.config import Config
from dazel.executor import Executor, Output
from dazel.lock import exclusive_lock
from dazel.plan import Plan
from dazel.workspace import is_workspace_digest, workspace_digest

CLEAN_LOCK_NAME = ".dazel-clean.lock"
REMOVED_SUFFIX = ".removed"


@dataclass(frozen=True, slots=True)
class Orphan:
    """An output base whose workspace is gone.

    ``marker`` is ``None`` for a base that an interrupted removal had already set aside.
    """

    base: Path
    marker: WorkspaceMarker | None = None


@dataclass(frozen=True, slots=True)
class OrphanCleanup:
    """The orphans that were listed or removed, and why any others could not be removed."""

    orphans: tuple[Orphan, ...] = ()
    errors: tuple[str, ...] = ()


def _is_missing(path: Path) -> bool:
    # Not `Path.exists`: from Python 3.14 it also returns False for a path it may not look at.
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def _orphan_at(entry: Path) -> Orphan | None:
    if entry.is_symlink() or not entry.is_dir():
        return None
    if entry.name.endswith(REMOVED_SUFFIX) and is_workspace_digest(entry.name.removesuffix(REMOVED_SUFFIX)):
        return Orphan(entry)
    marker = read_workspace_marker(entry)
    if marker is None or not _is_missing(marker.workspace) or workspace_digest(marker.workspace) != entry.name:
        return None
    return Orphan(entry, marker)


def find_orphans(root: Path) -> list[Orphan]:
    """List the orphaned output bases directly under ``root``.

    A base counts only when it is named after the md5 of the workspace its marker records and that
    workspace does not exist. Bases without dazel's own marker, such as those of a bazel on the host,
    and everything else under ``root`` never do.
    """
    if not root.is_dir():
        return []
    # Longest name first: a base set aside earlier has to go before the same workspace's next one.
    entries = sorted(root.iterdir(), key=lambda entry: (-len(entry.name), entry.name))
    return [orphan for entry in entries if (orphan := _orphan_at(entry))]


def _remove_container(cfg: Config, executor: Executor, name: str) -> None:
    if name not in executor.capture(docker.ps_argv(cfg, name, include_stopped=True)).split():
        return
    executor.call(docker.stop_argv(cfg, name), output=Output.DISCARD)
    if executor.call(docker.rm_argv(cfg, name), output=Output.DISCARD):
        msg = f"Could not remove the container '{name}'; its output base is kept"
        raise UnsafeCleanError(msg)


def _set_aside(cfg: Config, executor: Executor, orphan: Orphan, lock_path: Path) -> Path | None:
    """Remove the orphan's container and rename its base; ``None`` when it is no orphan any more.

    Deleting a base takes minutes, so the lock every dazel start-up needs is held only for the rename.
    A workspace created again at the same path then starts with a new base, not a half-deleted one.
    """
    if orphan.marker is None:
        return orphan.base
    with exclusive_lock(lock_path):
        if _orphan_at(orphan.base) != orphan:
            return None
        _remove_container(cfg, executor, orphan.marker.container)
        return orphan.base.rename(orphan.base.with_name(f"{orphan.base.name}{REMOVED_SUFFIX}"))


def _remove_all(cfg: Config, plan: Plan, executor: Executor, lock_path: Path) -> OrphanCleanup:
    removed, errors = [], []
    for orphan in find_orphans(Path(plan.layout.user_root)):
        try:
            path = _set_aside(cfg, executor, orphan, lock_path)
            if path is None:
                continue
            remove_tree_as_root(cfg, plan, executor, path)
        except (UnsafeCleanError, subprocess.CalledProcessError, OSError) as error:
            errors.append(str(error))
        else:
            removed.append(orphan)
    return OrphanCleanup(tuple(removed), tuple(errors))


def clean_orphans(cfg: Config, plan: Plan, executor: Executor, lock_path: Path, *, delete: bool) -> OrphanCleanup:
    """Return the orphans under the output root, removing them and their containers when ``delete``.

    An orphan that cannot be removed is reported and does not keep the others from being removed.
    Refuses unless per-workspace mode is on: otherwise workspaces have no containers of their own.
    """
    if not cfg.per_workspace_container:
        msg = "Cleaning orphans needs DAZEL_PER_WORKSPACE_CONTAINER to be enabled"
        raise UnsafeCleanError(msg)
    if not plan.layout.user_root:
        return OrphanCleanup()
    if not delete:
        return OrphanCleanup(tuple(find_orphans(Path(plan.layout.user_root))))
    # Its own lock: two removals of the same tree would trip over each other, but neither may delay a start-up.
    with exclusive_lock(lock_path.with_name(CLEAN_LOCK_NAME)):
        return _remove_all(cfg, plan, executor, lock_path)
