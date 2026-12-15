# Coding Harness Tracing

This Python project traces AI coding harnesses. It exports telemetry to Arize AX or Phoenix. Python 3.11 is the minimum version. Use `uv` for dependencies and commands.

## Navigate

- `core/` contains shared configuration, setup, and OTLP code. Each `tracing/<harness>/` directory contains a harness integration and its user-facing README.
- `tests/core/` covers shared code. `tests/tracing/<harness>/` covers harness integrations. Claude Code tests are in `tests/tracing/claude/`.
- Read [CONTRIBUTING.md](CONTRIBUTING.md) for installer changes, new harnesses, runtime constraints, and contribution requirements.
- Hook processes must use only the Python standard library. Third-party dependencies belong in setup code. Read the contributor guide before adding a dependency.

## Change safely

- For hook lifecycle changes, test repeated, concurrent, and out-of-order events where relevant. Also test missing IDs, delayed transcript writes, and resumed sessions where relevant. Assert span counts, identities, parent relationships, and relevant input, response, and usage fields. Check that an early end event cannot close a span before it captures the full input, response, and usage. Assert that each turn's data stays on the correct span. Assert that the process does not duplicate terminal spans.
- When changing code that modifies user configuration or installed files, preserve user-owned content. Check ownership before changing or removing content. Protect the entire operation that reads, changes, and writes content against concurrent setup or uninstall. Test with unrelated user entries and changed managed entries. Assert that unrelated entries remain unchanged. For concurrent operations, assert that the final configuration is valid and retains unrelated entries.
- For installer and updater changes, preserve a working installation on failure. Propagate errors. Test upgrades. Inject failures during replacement. Assert a nonzero exit status. Assert that the prior installation remains usable or that the installer restores it. Check both platform implementations when they share behavior.
- For shell scripts, quote path and argument expansions. Create temporary files with `mktemp`. Remove temporary files on failure and on success. Check critical command failures explicitly. Also check failures inside functions that conditionals call, where Bash may suppress `set -e`.
- Keep credentials and raw unknown arguments out of diagnostic messages. Honor the prompt logging setting when recording prompt text. When changing logging or diagnostics, test with distinctive prompt, credential, and unknown-argument values. Assert that disabled prompt logging excludes the prompt from logs and spans. Assert that diagnostics exclude credentials and raw unknown arguments.
- Update user-facing documentation when commands, configuration, defaults, or failure behavior change. Check that examples match the implemented behavior.

## Span attributes

When adding or changing span attributes, consult the [OpenInference semantic conventions](https://openinf.dev/spec/attributes/semantic-conventions.html) first and follow applicable patterns before introducing project-specific ones. This includes multimodal content such as images and PDFs. For attributes every harness should emit, also check `build_span` in `core/common.py`.

## Checks

Install development dependencies with `uv sync --all-extras --dev`. Run focused tests with `uv run pytest <test-path>` while working. Run `uv run pre-commit run --all-files` for the repository's lint and formatting checks. See [CONTRIBUTING.md](CONTRIBUTING.md#run-tests-and-lint) for the full test gate, install smoke tests, and platform-specific prerequisites.

For changed CLI, hook, or installer behavior, exercise the real entry point on success and failure. Assert the exit status and relevant output, files, or emitted telemetry. Report any case you cannot exercise. When testing an installed wheel, isolate it from the checkout. Clear `PYTHONPATH` so imports come from the installed package.

In the final report, list the test and lint commands you ran and their results. Report any required checks you could not run.
