import os
import shutil
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest

from dazel import DockerInstance, cli
from dazel.bazel import WorkspaceMarker, read_workspace_marker, write_workspace_marker
from dazel.clean import UnsafeCleanError
from dazel.executor import Output
from dazel.lock import LOCK_NAME
from dazel.orphans import CLEAN_LOCK_NAME, REMOVED_SUFFIX, Orphan, OrphanCleanup, find_orphans
from dazel.workspace import workspace_digest

from fake_support import FakeExecutor, build_config, make_workspace

PER_WORKSPACE = {"DAZEL_PER_WORKSPACE_CONTAINER": "1"}


def marker_of(workspace: Path) -> WorkspaceMarker:
    return WorkspaceMarker(workspace, f"dazel_{workspace_digest(workspace)}")


def orphan_of(base: Path, workspace: Path) -> Orphan:
    return Orphan(base, marker_of(workspace))


def make_base(root: Path, workspace: Path) -> Path:
    """Create the output base dazel would have made for ``workspace``."""
    base = root / workspace_digest(workspace)
    (base / "execroot").mkdir(parents=True)
    write_workspace_marker(base, marker_of(workspace))
    return base


def container_of(base: Path) -> str:
    return f"dazel_{base.name}"


def present(*bases: Path) -> dict[str, str]:
    return {f"docker ps --all --filter name=^{container_of(base)}$": f"{container_of(base)}\n" for base in bases}


def lab(tmp_path: Path, executor: FakeExecutor) -> tuple[DockerInstance, Path]:
    """Return the instance of a live workspace, whose base exists, and its output root."""
    workspace = make_workspace(tmp_path)
    make_base(tmp_path / "out", workspace)
    return DockerInstance(build_config(workspace, PER_WORKSPACE), executor), tmp_path / "out"


def test_only_bases_of_missing_workspaces_are_orphans(tmp_path: Path) -> None:
    root = tmp_path / "out"
    make_base(root, make_workspace(tmp_path, name="live"))
    gone = make_base(root, tmp_path / "gone")
    below_a_file = tmp_path / "file" / "ws"
    (tmp_path / "file").touch()
    replaced = make_base(root, below_a_file)
    assert set(find_orphans(root)) == {orphan_of(gone, tmp_path / "gone"), orphan_of(replaced, below_a_file)}


@pytest.mark.parametrize(
    "marker",
    [
        None,
        "",
        "WORKSPACE: \nCONTAINER: dazel\n",
        "WORKSPACE: relative/gone\nCONTAINER: dazel\n",
        "OTHER: /gone\nCONTAINER: dazel\n",
        "WORKSPACE: /gone\nCONTAINER: \n",
    ],
)
def test_a_base_without_a_usable_marker_is_kept(tmp_path: Path, marker: str | None) -> None:
    base = tmp_path / ("a" * 32)
    base.mkdir()
    if marker is not None:
        (base / "README").write_text(marker, encoding="utf-8")
    assert read_workspace_marker(base) is None
    assert find_orphans(tmp_path) == []


@pytest.mark.parametrize("name", ["install", "gone", "b" * 32, f"gone{REMOVED_SUFFIX}"])
def test_a_directory_not_named_after_its_workspace_is_kept(tmp_path: Path, name: str) -> None:
    (tmp_path / name).mkdir()
    write_workspace_marker(tmp_path / name, marker_of(tmp_path / "missing"))
    assert find_orphans(tmp_path) == []


def test_a_base_of_a_bazel_on_the_host_is_kept(tmp_path: Path) -> None:
    """Native bazel names its bases the same way and writes the same first line."""
    base = make_base(tmp_path, tmp_path / "gone")
    (base / "README").write_text(
        f"WORKSPACE: {tmp_path / 'gone'}\n\nThe first line of this file is intentionally easy to parse.\n",
        encoding="utf-8",
    )
    assert find_orphans(tmp_path) == []


def test_a_symlinked_base_is_kept(tmp_path: Path) -> None:
    base = make_base(tmp_path / "elsewhere", tmp_path / "gone")
    root = tmp_path / "out"
    root.mkdir()
    (root / base.name).symlink_to(base)
    assert find_orphans(root) == []


def test_a_missing_output_root_has_no_orphans(tmp_path: Path) -> None:
    assert find_orphans(tmp_path / "nope") == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can look into every directory")
def test_a_workspace_dazel_may_not_look_at_is_not_treated_as_gone(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    base = make_base(tmp_path / "out", locked / "ws")
    locked.chmod(0)
    try:
        assert find_orphans(tmp_path / "out") == []
    finally:
        locked.chmod(0o700)
    assert base.is_dir()


def test_listing_removes_nothing(tmp_path: Path) -> None:
    executor = FakeExecutor()
    instance, root = lab(tmp_path, executor)
    gone = make_base(root, tmp_path / "gone")
    assert instance.clean_orphans(delete=False) == OrphanCleanup((orphan_of(gone, tmp_path / "gone"),))
    assert gone.is_dir()
    assert executor.calls == []


def test_delete_removes_the_container_and_the_base_of_orphans_only(tmp_path: Path) -> None:
    executor = FakeExecutor()
    instance, root = lab(tmp_path, executor)
    gone, no_container = make_base(root, tmp_path / "gone"), make_base(root, tmp_path / "no-container")
    (gone / "execroot").chmod(0o500)
    executor.captures.update(present(gone))

    removed = instance.clean_orphans(delete=True)

    assert removed.errors == ()
    assert {orphan.base for orphan in removed.orphans} == {gone, no_container}
    live = root / workspace_digest(instance.plan.workspace)
    assert [entry for entry in root.iterdir() if entry.is_dir()] == [live]
    changes = [line for line in executor.lines() if not line.startswith("docker ps")]
    assert changes == [f"docker stop {container_of(gone)}", f"docker rm {container_of(gone)}"]


def test_the_recorded_container_is_removed_whatever_the_current_instance_name_is(tmp_path: Path) -> None:
    executor = FakeExecutor(captures={"docker ps --all --filter name=^other_1$": "other_1\n"})
    instance, root = lab(tmp_path, executor)
    write_workspace_marker(make_base(root, tmp_path / "gone"), WorkspaceMarker(tmp_path / "gone", "other_1"))
    assert len(instance.clean_orphans(delete=True).orphans) == 1
    assert executor.lines()[-2:] == ["docker stop other_1", "docker rm other_1"]


@pytest.mark.parametrize("failure", ["docker rm", "docker ps"])
def test_an_orphan_that_cannot_be_removed_is_reported_and_does_not_block_the_others(
    tmp_path: Path, failure: str
) -> None:
    executor = FakeExecutor()
    instance, root = lab(tmp_path, executor)
    bases = sorted(make_base(root, tmp_path / name) for name in ("gone-a", "gone-b"))
    listing = present(bases[0])
    executor.captures.update(listing if failure == "docker rm" else dict.fromkeys(listing, "FAIL"))
    executor.exit_codes["docker rm"] = 1

    cleanup = instance.clean_orphans(delete=True)

    assert [orphan.base for orphan in cleanup.orphans] == [bases[1]]
    [error] = cleanup.errors
    assert container_of(bases[0]) in error
    assert [base.is_dir() for base in bases] == [True, False]


def test_ctrl_c_in_a_docker_command_stops_the_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(make_workspace(tmp_path, "DAZEL_PER_WORKSPACE_CONTAINER = True\n"))
    root = tmp_path / "out"
    monkeypatch.setenv("DAZEL_BAZEL_USER_OUTPUT_ROOT", str(root))
    bases = [make_base(root, tmp_path / name) for name in ("gone-a", "gone-b")]
    executor = FakeExecutor(captures=present(*bases), exit_codes={"docker stop": 130})
    monkeypatch.setattr("dazel.instance.executor_for", lambda _machine: executor)
    assert cli.main([cli.CLEAN_ORPHANS_FLAG, cli.CONFIRM_FLAG]) == 130
    assert all(base.is_dir() for base in bases)
    assert not any(line.startswith("docker rm") for line in executor.lines())
    assert capsys.readouterr() == ("", "")


def test_an_interrupted_removal_is_finished_by_the_next_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    instance, root = lab(tmp_path, FakeExecutor())
    gone = make_base(root, tmp_path / "gone")
    set_aside = gone.with_name(f"{gone.name}{REMOVED_SUFFIX}")

    def interrupted(_path: Path) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("dazel.clean.shutil.rmtree", interrupted)
        with pytest.raises(KeyboardInterrupt):
            instance.clean_orphans(delete=True)
    assert set_aside.is_dir()
    make_base(root, tmp_path / "gone")

    assert instance.clean_orphans(delete=True) == OrphanCleanup((Orphan(set_aside), orphan_of(gone, tmp_path / "gone")))
    assert not set_aside.exists()
    assert not gone.exists()


class LockRecorder:
    """Stands in for ``exclusive_lock``: records what is held and runs ``on_start_lock`` once dazel's own is."""

    def __init__(self, on_start_lock: Callable[[], object] = lambda: None) -> None:
        self.held: list[str] = []
        self.on_start_lock = on_start_lock

    @contextmanager
    def __call__(self, path: Path) -> Iterator[None]:
        self.held.append(path.name)
        if path.name == LOCK_NAME:
            self.on_start_lock()
        yield
        self.held.remove(path.name)


def test_a_workspace_created_again_before_the_start_lock_is_held_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executor = FakeExecutor()
    instance, root = lab(tmp_path, executor)
    gone = make_base(root, tmp_path / "gone")
    locks = LockRecorder(on_start_lock=lambda: make_workspace(tmp_path, name="gone"))
    monkeypatch.setattr("dazel.orphans.exclusive_lock", locks)
    assert instance.clean_orphans(delete=True) == OrphanCleanup()
    assert gone.is_dir()
    assert executor.calls == []


def test_the_start_lock_is_held_until_the_rename_and_only_one_removal_runs_at_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locks = LockRecorder()
    held: dict[str, list[str]] = {}

    class LockAwareExecutor(FakeExecutor):
        def call(
            self, argv: Sequence[str], env: Mapping[str, str] | None = None, output: Output = Output.STDERR
        ) -> int:
            held[argv[1]] = list(locks.held)
            return super().call(argv, env, output)

    executor = LockAwareExecutor()
    instance, root = lab(tmp_path, executor)
    executor.captures.update(present(make_base(root, tmp_path / "gone")))
    monkeypatch.setattr("dazel.orphans.exclusive_lock", locks)
    real_rename, real_rmtree = Path.rename, shutil.rmtree

    def rename(path: Path, target: Path) -> Path:
        held["rename"] = list(locks.held)
        return real_rename(path, target)

    def rmtree(path: Path) -> None:
        held["delete"] = list(locks.held)
        real_rmtree(path)

    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr("dazel.clean.shutil.rmtree", rmtree)
    assert len(instance.clean_orphans(delete=True).orphans) == 1
    both = [CLEAN_LOCK_NAME, LOCK_NAME]
    assert held == {"stop": both, "rm": both, "rename": both, "delete": [CLEAN_LOCK_NAME]}


def test_refuses_without_per_workspace_mode(tmp_path: Path) -> None:
    instance = DockerInstance(build_config(make_workspace(tmp_path)), FakeExecutor())
    with pytest.raises(UnsafeCleanError, match="PER_WORKSPACE"):
        instance.clean_orphans(delete=True)


def test_nothing_is_an_orphan_without_an_output_root(tmp_path: Path) -> None:
    cfg = build_config(make_workspace(tmp_path), {**PER_WORKSPACE, "DAZEL_BAZEL_USER_OUTPUT_ROOT": ""})
    assert DockerInstance(cfg, FakeExecutor()).clean_orphans(delete=True) == OrphanCleanup()


def test_cli_lists_by_default_and_deletes_with_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(make_workspace(tmp_path, "DAZEL_PER_WORKSPACE_CONTAINER = True\n"))
    monkeypatch.setattr("dazel.instance.executor_for", lambda _machine: FakeExecutor())
    root = tmp_path / "out"
    monkeypatch.setenv("DAZEL_BAZEL_USER_OUTPUT_ROOT", str(root))
    gone = make_base(root, tmp_path / "gone")

    assert cli.main([cli.CLEAN_ORPHANS_FLAG]) == 0
    listing = capsys.readouterr().out
    assert f"Would remove {gone} (workspace {tmp_path / 'gone'})\n" in listing
    assert "dazel --dazel-clean-orphans --yes" in listing
    assert gone.is_dir()

    assert cli.main([cli.CLEAN_ORPHANS_FLAG, cli.CONFIRM_FLAG]) == 0
    assert capsys.readouterr().out == f"Removed {gone} (workspace {tmp_path / 'gone'})\n"
    assert not gone.exists()

    assert cli.main([cli.CLEAN_ORPHANS_FLAG, cli.CONFIRM_FLAG]) == 0
    assert capsys.readouterr().out == "No orphaned workspaces found\n"


def test_cli_reports_what_could_not_be_removed_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(make_workspace(tmp_path, "DAZEL_PER_WORKSPACE_CONTAINER = True\n"))
    root = tmp_path / "out"
    monkeypatch.setenv("DAZEL_BAZEL_USER_OUTPUT_ROOT", str(root))
    gone = make_base(root, tmp_path / "gone")
    executor = FakeExecutor(captures=present(gone), exit_codes={"docker rm": 1})
    monkeypatch.setattr("dazel.instance.executor_for", lambda _machine: executor)
    assert cli.main([cli.CLEAN_ORPHANS_FLAG, cli.CONFIRM_FLAG]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.startswith(f"ERROR: Could not remove the container '{container_of(gone)}'")
