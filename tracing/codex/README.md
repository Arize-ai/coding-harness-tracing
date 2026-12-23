# Codex CLI Tracing

Automatic [OpenInference](https://github.com/Arize-ai/openinference) tracing for the OpenAI Codex CLI. Spans are exported to [Arize AX](https://arize.com) or [Phoenix](https://github.com/Arize-ai/phoenix).

## Setup
Use Codex CLI 0.179.0 or later with lifecycle-hook support. Run `arize-harness setup codex` from a persistent installation. Choose Phoenix or Arize AX and a project name. Setup writes backend settings to `~/.arize/harness/config.json` and registers five lifecycle observers in `~/.codex/hooks.json`. If you set `CODEX_HOME`, setup uses that existing directory instead of `~/.codex`.

Setup first runs `codex --version` with a five-second timeout. Older clients, missing clients, failed probes, and unknown or prerelease version formats cause a nonzero exit before configuration changes or removal of owned notify tracing. Upgrade with `npm install -g @openai/codex@latest`, check `codex --version`, then rerun setup. This check also applies to dry runs and managed per-user setup or sync. Root system-policy provisioning does not install local hooks and does not require a local Codex client.

Setup preserves user hooks and foreign `notify` argv, including Computer Use callbacks. It does not wrap or chain notify programs. During an upgrade, setup removes only a recognized tracing-owned notify command and owned legacy hook entries from `config.toml`.

After setup, start Codex, run `/hooks`, and approve the tracing entries. Setup does not grant trust. Changed commands or installations can require approval again.

Pass `--with-skills` to also copy the `manage-codex-tracing` skill into the current directory's `.agents/skills/` so coding agents in this workspace can help manage Codex tracing configuration.

### Remote setup

#### macOS / Linux

Install:

```bash
curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- codex
```

Uninstall:

```bash
curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- uninstall codex
```

#### Windows (PowerShell)

Install:

```powershell
iwr -useb https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.bat -OutFile $env:TEMP\install.bat
& $env:TEMP\install.bat codex
```

Uninstall:

```powershell
iwr -useb https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.bat -OutFile $env:TEMP\install.bat
& $env:TEMP\install.bat uninstall codex
```

### Local setup

```bash
git clone https://github.com/Arize-ai/coding-harness-tracing.git
cd coding-harness-tracing
```

**macOS / Linux**

Install:

```bash
./install.sh codex
```

Uninstall:

```bash
./install.sh uninstall codex
```

**Windows (PowerShell)**

Install:

```powershell
install.bat codex
```

Uninstall:

```powershell
install.bat uninstall codex
```

## Default Settings

| Setting | Default |
|---------|---------|
| Harness key | `codex` |
| Project name | `codex` |
| Phoenix endpoint | `http://localhost:6006` |
| Arize AX endpoint | `otlp.arize.com:443` |
| Hook config file | `~/.codex/hooks.json` or `$CODEX_HOME/hooks.json` |
| Hook events | `SessionStart`, `UserPromptSubmit`, `Stop`, `Interrupt`, `SessionEnd` |
| Env override file | `~/.arize/harness/settings/codex.json` (`env` block) |
| State directory | `~/.arize/harness/state/codex/lifecycle/` (session cursors and locks) |
| Log file | `~/.arize/harness/logs/codex.log` |

## Trust prompt

Codex requires explicit user trust for non-managed hooks before execution:

1. Start `codex`.
2. Run `/hooks` and approve the five `arize-harness hook codex` observers.

Until approval, this installation does not collect lifecycle events. There is no notify fallback. `arize-harness status --json` can verify registration, but reports hook activation as unverified because it cannot prove Codex trust. Check trust inside Codex and verify a real exported turn.

Arize managed setup can distribute and reconcile this registration. It does not make user hooks policy-trusted in Codex. Administrators must use the supported Codex managed-hook policy separately if they require that behavior.

## Completion and delivery

The hooks start a bounded watcher for the current Codex session. The watcher reads that session's rollout and builds the root LLM span plus TOOL children after the exact turn's newline-complete `task_complete` record. Stop can occur before that record and can request continuation, so Stop alone does not close the trace. Response, tools, token usage, and timing come from the completed rollout, not from a partial Stop payload.

The polling deadline is 30 seconds. A scan or send already in progress can finish after that deadline. A later lifecycle event can start another watcher for the session. Session cursors and locks prevent overlapping exports. The watcher does not scan other sessions or start successor workers.

Delivery is best effort. The watcher records an export attempt before sending through the shared OTLP transport. Failed exports are not queued for later retries. A timeout or process failure can lose a turn. Session metadata contains identities, the rollout location, and cursor positions, not saved span payloads.

With `ARIZE_TRACE_ENABLED=false`, hooks do not start watchers. Running watchers refresh settings and stop before export when tracing is disabled. Installed Python watchers use isolated startup, so the project directory and `PYTHONPATH` do not affect their imports.

Lifecycle coverage is main-thread only. Codex subagents share the root session ID but have separate transcripts. Lifecycle inputs with a nonempty `agent_id` are ignored before changing main-thread state. Missing, null, or empty `agent_id` values use main-thread handling. Nested subagent spans are outside this runtime's scope.

The first lifecycle hook records where observation begins for the session. Resuming a session does not import earlier notify-era turns. A turn already in progress can be exported when it later completes. If the rollout is replaced, truncated, or rewritten, the watcher records a new observation boundary and can drop uncertain turns.

Setup and uninstall serialize their complete configuration operations. Malformed `hooks.json` or `config.toml` stops the operation before configuration writes. A failed configuration update restores the prior registration and backend settings. Uninstall removes owned entries, preserves changed or unrelated entries, and leaves session metadata and lock files intact.

## Verifying tracing

Run any Codex command:

```bash
codex exec "explain what this file does" path/to/file.py
```

Then check:

- Hook activity in `~/.arize/harness/logs/codex.log`.
- Session metadata in `~/.arize/harness/state/codex/lifecycle/`.
- Spans appear in your configured project in Arize AX or Phoenix.

Errors are always logged. For routine hook activity, add `"ARIZE_VERBOSE": "true"` to the `env` block of `~/.arize/harness/settings/codex.json` (or export it in your shell) and re-run. See the [main README's Environment variables section](../../README.md#environment-variables) for the full list of runtime overrides (`ARIZE_TRACE_ENABLED`, `ARIZE_DRY_RUN`, `ARIZE_TRACE_DEBUG`, etc.).

## Troubleshooting

**Hooks not firing.** Run `codex` → `/hooks` and confirm the `arize-harness hook codex` entries are listed and trusted. If they aren't listed at all, re-run the installer.

**No spans appear.** Check `arize-harness status` for the tracing line. Check `~/.arize/harness/logs/codex.log` for backend/auth errors. Confirm the hooks are trusted via `/hooks`.

**Disable temporarily.** Untrust the entries via `codex` → `/hooks`, or set `"ARIZE_TRACE_ENABLED": "false"` in the `env` block of `~/.arize/harness/settings/codex.json`. Hooks and active watchers read this setting before export. Full uninstall: `./install.sh uninstall codex`.
