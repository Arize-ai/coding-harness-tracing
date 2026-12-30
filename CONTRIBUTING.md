# Contributing to Coding Harness Tracing

This repo emits OpenTelemetry and OpenInference spans from AI coding-assistant harnesses to [Arize AX](https://arize.com) or [Phoenix](https://github.com/Arize-ai/phoenix). The supported harnesses are the rows in the table in [README.md](README.md).

## What we welcome

- Bug fixes for incorrect spans, broken installs, or regressions.
- Reliability improvements such as better error handling, more robust hooks, or clearer logs.
- Documentation fixes, examples, and per-harness guides.
- New harness integrations for a coding assistant that is not already listed.

For larger features or behavior changes, open an issue first so we can discuss the approach before you write code. Keep PRs focused. Small, well-scoped changes are easier to review and merge.

## Open an issue first

Before starting non-trivial work:

1. Search [existing issues](https://github.com/Arize-ai/coding-harness-tracing/issues).
2. If nothing matches, open one with a [bug report](.github/ISSUE_TEMPLATE/bug.yml), [feature request](.github/ISSUE_TEMPLATE/feature_request.yml), or [new harness integration](.github/ISSUE_TEMPLATE/new_harness.yml) template.
3. Wait for a maintainer ack on the approach for anything beyond a small fix.

Questions that are not bugs belong in the [Arize community](https://arize.com/community). Conduct reports go to support@arize.com, as described in the [Code of Conduct](CODE_OF_CONDUCT.md).

## Set up the repo

Fork the repo and clone your fork:

```bash
git clone https://github.com/<your-username>/coding-harness-tracing.git
cd coding-harness-tracing
```

Install [uv](https://docs.astral.sh/uv/), then install dependencies:

```bash
uv sync --all-extras --dev
```

Install the git hooks:

```bash
uv run pre-commit install
```

The repo also ships `.githooks/pre-commit`. If you already set `core.hooksPath` to that directory, skip `pre-commit install`.

## Run tests and lint

These two commands are the local gates. CI runs the same pytest invocation on Python 3.11 through 3.14, and the same pre-commit hooks.

```bash
uv run pytest tests/ -m "not slow"
uv run pre-commit run --all-files
```

Both must be green before you open a PR.

To run one harness:

```bash
uv run pytest tests/tracing/cursor/
```

Claude Code tests live under `tests/tracing/claude/`, not `tests/tracing/claude_code/`.

If OpenCode plugin tests fail with Node exit code 9, install Node 22 or newer. Those tests call `node --experimental-transform-types`.

If `test_run_hook_bootstraps_on_python312_without_setuptools` fails against a uv-managed CPython 3.12, that test needs a system Python 3.12 on PATH outside the venv. It skips when it cannot find one.

You do not need to run the Windows jobs locally. CI runs `install.bat` and Windows hook delivery on `windows-latest`.

## Testing an install locally

The pytest suite never runs `install.sh`. To check that a change still installs, run the install smoke test:

```bash
scripts/smoke-install.sh
```

It builds a wheel from your checkout, installs it with `install.sh --wheel-dir --non-interactive` into a throwaway `HOME` with placeholder credentials, and then checks `status --json`, `update` and `uninstall`. Your real `~/.claude/settings.json` and `~/.arize/harness` are not touched, and neither is the checkout. CI's `unix-offline` job runs this same script on Linux and macOS, so a CI failure there reproduces with this command. The harness defaults to `claude`. Pass another one to test it, for example `scripts/smoke-install.sh copilot`.

CI installs with Python 3.11. To match it:

```bash
UV_PYTHON=3.11 scripts/smoke-install.sh
```

To inspect the install afterwards, set `SMOKE_KEEP=1`. The script then skips the uninstall, leaves the throwaway `HOME` in place and, pass or fail, prints its path along with the commands to run `status` against it and to delete it:

```bash
SMOKE_KEEP=1 scripts/smoke-install.sh
```

To check a built wheel the way PyPI users install it, run the wheel smoke test. It installs the wheel with `uv tool install` and, for every harness in its own throwaway `HOME`, runs setup, status, a second setup and uninstall. Pass a folder holding the `json5` wheel to stay offline. CI's `wheel-smoke` job runs it on Linux and macOS:

```bash
uv build --wheel --out-dir dist
scripts/smoke-wheel.sh dist/coding_harness_tracing-*.whl
```

To run the same smoke test in a clean Linux container, use the container helper. CI's `linux-distro-offline` job runs this same helper, so a failure there reproduces with the same command:

```bash
scripts/test-in-container.sh ubuntu
scripts/test-in-container.sh fedora copilot
```

The distro defaults to `ubuntu` (24.04), and `fedora` means Fedora 44. The harness defaults to `claude`. The helper mounts your checkout read-only and copies it inside the container, so the container never writes to it. To debug a failure, set `SMOKE_SHELL=1`. After the run, pass or fail, the helper opens a shell in the container with the install kept for inspection.

The helper uses [Podman](https://podman.io), which is free. Docker Desktop is not needed. Set it up once:

```bash
brew install podman
podman machine init
podman machine start
```

After a restart, run `podman machine start` again. If Podman is not installed, the helper falls back to any `docker` CLI, for example on [Colima](https://github.com/abiosoft/colima). Set `CONTAINER_ENGINE` to pick one yourself.

## Versions

The package version comes from git tags (setuptools-scm), so don't change a version in your PR. Untagged commits build as development versions like `0.2.1.dev3+g1a2b3c4`, and builds without `.git` report `0.0.0`. In code, read the version with `core.version()`; don't add another reader.

## Publish to PyPI

Maintainers publish `coding-harness-tracing` to [PyPI](https://pypi.org/project/coding-harness-tracing/) with [trusted publishing](https://docs.pypi.org/trusted-publishers/). No PyPI token is stored anywhere.

| PyPI setting | Value |
| --- | --- |
| Project | `coding-harness-tracing` |
| Owner account | `arizeai` |
| Repository | `Arize-ai/coding-harness-tracing` |
| Workflow | `.github/workflows/publish.yml` |
| Environment | `pypi` |

A maintainer must approve each run in the `pypi` GitHub environment before it uploads. The `pypi` environment must also limit deployment branches to `main`, because the workflow file can be edited on any branch.

Renaming the workflow file or its environment breaks publishing until the PyPI publisher is changed to match.

To release:

1. Tag the commit `v` + a normalized [PEP 440](https://peps.python.org/pep-0440/) version, e.g. `v0.2.0`, `v0.2.0rc1`, `v0.2.0.post1` or `v0.2.0.dev1`. The workflow rejects non-normalized spellings such as `v0.2.0RC1`, `v0.2.0-rc1` or `v0.2.0.rc1`, plus local (`+abc`) and epoch (`1!`) versions. Hyphenated `v*-rcN` tags belong to the Go CLI.

   ```bash
   git tag v0.2.0rc1 && git push origin v0.2.0rc1
   ```

2. In GitHub, go to **Actions → Publish to PyPI → Run workflow**, leave "Use workflow from" on `main`, and enter the tag. The workflow checks the tag is on main, builds the tag, runs `twine check`, checks the built version matches the tag, runs `scripts/smoke-wheel.sh` on the wheel, uploads any files not already on PyPI, then installs the version from PyPI with `uv tool install` and checks `arize-harness --version`.

Tick **dry-run** to run every step except the upload and the install from PyPI.

If a run fails or is cancelled, re-run it or dispatch it again with the same tag. Builds are reproducible, so files already on PyPI aren't uploaded again; the run fails if the rebuilt wheel's SHA-256 differs from PyPI's (wheel only; the sdist isn't reproducible). `0.1.0rc1` predates reproducible builds, so a re-run of it always fails this check.

PyPI never lets a file be replaced. To withdraw a bad version, yank it on PyPI (**Manage → Releases → Options → Yank**) with a reason, then release a fix under a new version. A yanked version still installs when pinned with `==`.

Pushing a tag alone publishes nothing. Pre-releases (`aN`, `bN`, `rcN`) and dev releases (`.devN`) install only with `pip install --pre`.

## Find the code you need

Shared install, config, and OTLP code lives in `core/`. Each coding assistant lives under `tracing/<harness>/`. User-facing install docs live in `tracing/<harness>/README.md`. The git clone is the source tree. A user install lives under `~/.arize/harness/` and is a different tree.

| If you are changing | Start here |
| --- | --- |
| Spans, hook handlers, or session state for one harness | `tracing/<harness>/hooks/` |
| How that harness registers with the coding assistant | `tracing/<harness>/install.py` |
| Shared config, span send, or the install wizard prompts | `core/` |
| Tests for one harness | `tests/tracing/<harness>/` |
| The `install.sh` and `install.bat` command name | `install.sh` `harness_dir()` and the dispatch `case`, plus the matching loops in `install.bat` |

### Common gotchas

Watch for these:

- `tracing/<harness>/install.py` owns that harness's install and uninstall flow. Shared installer helpers live in `core/setup/`.
- Most adapters read metadata from `core.constants.HARNESSES`. Kiro and Devin keep `SERVICE_NAME` and related fields in `tracing/<harness>/constants.py` instead. Copy the pattern the nearest harness already uses.
- Claude Code's CLI name is `claude`. Its config key and `HARNESS_NAME` are `claude-code`. `install.sh` accepts both spellings in `harness_dir()`, and only `claude` as an install command.
- Hook processes must stay on the stdlib. The PyPI dependency (`json5`) is imported only by `core/setup`. A new one must be small, pure Python, with no dependencies of its own; add it to `pyproject.toml` and `uv.lock`, the Windows wheelhouse in `.github/workflows/ci.yml`, the dependency check in `scripts/smoke-wheel.sh`, the wheels built in `tests/core/test_wheel_install.py`, and `benchmark/requirements-build.txt`.
- Python 3.11 is the floor. CI rejects 3.12-only syntax.

## Add a harness

Open a [new harness integration](.github/ISSUE_TEMPLATE/new_harness.yml) issue first.

Copy `tracing/opencode/` if the assistant loads an in-process TypeScript or JavaScript plugin. Copy `tracing/devin/` if it invokes a subprocess hook and you do not want an entry in `core.constants.HARNESSES`. Claude Code and Cursor also have marketplace plugin extras under `tracing/claude_code/.claude-plugin/` and `tracing/cursor/.cursor-plugin/`. Those are not required for a first integration.

A new harness needs all of the following or CI fails:

1. `tracing/<harness>/` with `constants.py` (`HARNESS_NAME`), `install.py`, and `hooks/` (`adapter.py`, `handlers.py`).
2. `install.py` implements the harness install and uninstall behavior using shared helpers from `core/setup/` where appropriate.
3. `arize-hook-*` entries in `pyproject.toml` `[project.scripts]` for any hooks invoked by console script, each with a matching entry in `core/hook_table.py` so `arize-harness hook <harness> <event>` can run it.
4. A `harness_dir()` mapping, a dispatch name, and a usage line in `install.sh`, plus the same names in `install.bat`.
5. One line in `core/setup/status.py` `_REGISTRATION`.
6. Tests under `tests/tracing/<harness>/`.
7. A mypy hook in `.pre-commit-config.yaml` for `^tracing/<harness>/`.
8. A row in the README supported-harness table.

After you wire it in, run:

```bash
uv run pytest tests/core/test_status.py tests/core/test_wire_entry_points.py tests/core/test_cli.py tests/core/test_shell_router.py tests/core/test_bat_router.py tests/tracing/<harness>/
```

## Add a link extractor

`core/extract/` finds links (pull requests, Notion pages and so on) in span text before it is redacted. To add a kind of link:

1. Add a module under `core/extract/` with a class that has a `name`, a `sources` tuple of glob patterns over span attribute names, a `samples` tuple of URLs it must match, and an `extract(text, urls, ctx)` method that yields `Finding`s. Each `kind` is the `name` or starts with `<name>.`, each `value` is a sanitized URL, and `origin` is the URL it came from.
2. Append an instance to `REGISTRY` in `core/extract/__init__.py`.
3. Add positive and negative cases to `tests/core/test_extract_extractors.py`. `tests/core/test_extract_contract.py` runs the shared checks on every registered extractor without changes: pathological input, determinism, and a secret planted in each sample's userinfo, path parameters, query and fragment never reaching a finding.

Extractors must use only the standard library and must not run subprocesses, touch the network or read files.

## Review your change before the PR

This repo ships an agentic code-review skill at [`.agents/skills/code-review/`](.agents/skills/code-review/). Run it on your branch and address its findings before you open a PR.

The skill reviews the diff for correctness and repo conventions, then runs the two gates above. It prints findings locally. It posts a GitHub review only if you ask it to.

Open the repo in an agent that supports skills and invoke `code-review` on your branch.

## Open a pull request

- Target the `main` branch.
- Use a conventional-commit-style PR title, for example `fix:`, `feat:`, `docs:`, `chore:`, or `refactor:`.
- Reference the issue in the PR body with `resolves #<issue-number>`.
- Keep the change focused.
- Fill out the PR template, including the test plan.

A maintainer will review the PR. Push updates to the same branch. CI and the CLA check must pass before merge. CI also runs Windows install and hook jobs, and CodeQL on same-repo PRs. Fork PRs skip the CodeQL requirement job.

## Sign the CLA

First-time contributors need to sign the CLA. After you open your first PR, the CLA bot comments with a link. Comment the following on the PR, exactly:

```
I have read the CLA Document and I hereby sign the CLA.
```

To re-run the check, comment `recheck`. Signatures are stored on the `cla` branch, not on `main`. You only need to sign once across Arize repos. See [`CLA.md`](CLA.md) for the full text.

## Code of Conduct

This project follows the [Code of Conduct](CODE_OF_CONDUCT.md). By participating, you agree to uphold it.
