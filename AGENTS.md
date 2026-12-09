# Coding Harness Tracing

This Python project traces AI coding harnesses and exports telemetry to Arize AX or Phoenix. Python 3.11 is the minimum version. Use `uv` for dependencies and commands.

## Navigate

- `core/` contains shared configuration, setup, and OTLP code. `tracing/<harness>/` contains each harness integration and its user-facing README.
- `tests/core/` and `tests/tracing/<harness>/` cover shared code and integrations. Claude Code tests are in `tests/tracing/claude/`.
- For installer changes, adding a harness, runtime constraints, and contribution requirements, read [CONTRIBUTING.md](CONTRIBUTING.md).
- Hook processes must use only the Python standard library. Third-party dependencies belong in setup code. See the contributor guide before adding a dependency.

## Change safely

- For hook lifecycle changes, test repeated, concurrent, and out-of-order events, missing IDs, delayed transcript writes, and resumed sessions where relevant. Check that an early end event cannot close a span before its full input, response, and usage are captured. Keep each turn's data on the correct span and avoid duplicate terminal spans.
- When modifying user configuration or installed files, preserve user-owned content and verify ownership before changing or removing it. Protect the full read-modify-write operation against concurrent setup or uninstall.
- For installer and updater changes, preserve a working installation on failure, propagate errors, and exercise upgrade and rollback paths. Check both platform implementations when behavior is shared.
- For shell scripts, quote path and argument expansions, create temporary files with `mktemp`, and clean them up on failure as well as success. Check critical command failures explicitly, including inside functions called by conditionals where Bash may suppress `set -e`.
- Keep credentials and raw unknown arguments out of diagnostic messages. Honor the prompt logging setting when recording prompt text.
- Write comments for constraints and non-obvious decisions. Keep user-facing documentation aligned with actual behavior and failure modes.

## Validate

Install development dependencies with `uv sync --all-extras --dev`. Run focused tests with `uv run pytest <test-path>` while working. Run `uv run pre-commit run --all-files` for the repository's lint and formatting checks. For the full test gate, install smoke tests, and platform-specific prerequisites, see [CONTRIBUTING.md](CONTRIBUTING.md#run-tests-and-lint).

Exercise the real entry point and assert observable outcomes on success and failure. When testing an installed wheel, isolate it from the checkout and clear `PYTHONPATH` so imports come from the installed package.
