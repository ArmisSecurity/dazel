# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## This repository

`ArmisSecurity/dazel` is **Armis Security's maintained fork of dazel**, open source (MIT) and public. The original is [nadirizr/dazel](https://github.com/nadirizr/dazel), which published the 0.0.x releases; 1.0 onwards is developed and released here. Issues, PRs and releases go to `ArmisSecurity/dazel`, not upstream. GitHub does not mark it as a fork, so `gh` has no parent repository to target.

dazel runs bazel inside a Docker container as a transparent proxy: `dazel build //...` becomes `docker exec ... bazel build //...`, with the workspace and bazel output directories bind mounted at the same paths as on the host. It is a typed Python (>=3.11) package with no runtime dependencies, for Linux and macOS.

## Tooling

- [uv](https://docs.astral.sh/uv/): environment, lockfile (`uv.lock`) and builds (hatchling backend).
- [prek](https://github.com/j178/prek): runs `.pre-commit-config.yaml` (file hygiene, ruff, pyrefly, uv-lock, zizmor for workflow security, gitfluff for commit messages).
- pytest with pytest-cov; pyrefly for types (not mypy or pyright).
- Docker with Compose, for integration tests and the sample image.

## Commands

```bash
uv sync                      # .venv with dazel (editable) and dev tools
prek install                 # pre-commit and commit-msg hooks
prek run --all-files         # everything CI's lint job runs
uv run pyrefly check         # type check only
uv build                     # sdist and wheel into dist/
uv run pytest                # unit tests with coverage (integration tests are deselected)
uv run pytest tests/test_plan.py --no-cov          # one file
uv run pytest --no-cov -k <name>                   # one test by name
uv run pytest -m integration --no-cov [-k <name>]  # needs a Docker daemon
docker build -t dazel .      # the sample image
```

Integration tests skip when Docker is unavailable; `DAZEL_REQUIRE_DOCKER=1` (set in CI) makes them fail instead.
## CI and releases

- `ci.yml`: lint, PR title, unit tests (Python 3.11–3.14 on Linux, 3.14 on macOS), integration, package and multi-arch image.
- `wheels.yml`: builds and smoke tests the wheel on Linux x86_64, Linux arm64 and macOS 26, and uploads one workflow artifact per platform. The wheel is pure Python (`py3-none-any`).
- `release.yml`: on a `v<version>` tag, publishes `ghcr.io/armissecurity/dazel` and a GitHub release. PyPI publishing is paused, so PyPI still serves 0.0.43.

`master` is protected and requires the `ci.yml` checks by name, so renaming a job or changing a matrix value blocks merging until the protection rule is updated. Use GitHub-hosted runners only, and pin actions to a commit SHA with a version comment.

## Architecture

Flow through `src/dazel/`: `cli.main` → `DockerInstance.from_config` → `config.load_config` → `plan.make_plan` → `needs_start()` / `start()` → `send_command()`.

The layering is what keeps everything testable without Docker:

- **Configuration** (`config.py`, `env.py`, `workspace.py`): layers `~/.dazelrc`, `.dazelrc` (or `DAZEL_RC_FILE`), `.dazelrc.local`, then `DAZEL_*` environment variables into a frozen `Config`. rc files are executed as Python, and a later layer replaces a value whole (no list merging).
- **Planning** (`plan.py`, `bazel.py`): derives container, image, network and compose project names, mounts, ports and the output-base layout from `Config`.
- **Pure argv builders** (`docker.py`, `compose.py`): return argv lists and touch nothing.
- **Side effects** (`instance.py`, `clean.py`, `legacy.py`, `orphans.py`, `lock.py`): orchestrate the lifecycle, running every process through the `Executor` protocol in `executor.py`.

`executor.py` is the only subprocess boundary. Commands are argv lists, never shell strings; `$VAR` expansion happens only for volumes, ports, env vars and path settings, via `env.py`.

Only `--dazel-*` commands given as the whole command line are handled by dazel. Everything else is forwarded to bazel verbatim, and its exit status is returned (`128 + N` for signals).

### Workspace isolation

Three modes change what is shared, and `plan.py`, `compose.py`, `clean.py`, `legacy.py` and `orphans.py` all depend on which is active:

- default: one container and output base for all workspaces;
- `DAZEL_PER_WORKSPACE_CONTAINER`: container and output base suffixed with the md5 of the workspace root; image, compose project and network shared. Compose resolves relative paths against the primary git checkout, and linked worktrees publish no ports by default;
- `DAZEL_WORKSPACE_HEX` (older): image and compose project are suffixed too.

Names and output bases are keyed on the workspace root's real path, never on `DAZEL_DIRECTORY`, so external cleanup tools can find them. Start-up is serialised by a file lock, and `needs_start()` is re-checked once the lock is held. Cleaning refuses (`UnsafeCleanError`) to delete anything shared between workspaces.

## Compatibility

1.0 is a rewrite of the original `dazel.py` and keeps its `.dazelrc` format, so existing `DAZEL_*` keys must keep working. `tests/fixtures/armis*.dazelrc` are real-world rc files kept in sync with the ones Armis runs.

## Testing

Unit tests never call Docker: use `FakeExecutor`, `make_workspace` and `build_config` from `tests/fake_support.py`. Tests needing a daemon go in `tests/test_container_lifecycle_integration.py` using the `lab` fixture, which tags every resource uniquely and cleans up (`tests/docker_support.py`). Write the failing test before the fix.

## Making changes

- A new `DAZEL_*` key needs a `Config` field, parsing in `config.resolve`, tests, and an entry in the README's configuration reference.
- User-visible behaviour changes go in the README and under `Unreleased` in `CHANGELOG.md`.
- ruff runs with `select = ["ALL"]`; public functions have Google-style docstrings.
- Commit messages and PR titles follow Conventional Commits (checked by gitfluff). PRs are squash merged into `master`.
- Releases: bump `version` in `pyproject.toml`, move the changelog entries, merge, push a `v<version>` tag.
