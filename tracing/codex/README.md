# Codex CLI Tracing

Automatic [OpenInference](https://github.com/Arize-ai/openinference) tracing for the OpenAI Codex CLI. Spans are exported to [Arize AX](https://arize.com) or [Phoenix](https://github.com/Arize-ai/phoenix).

## Setup
The installer prompts for your backend (Phoenix or Arize AX) and project name, writes credentials to `~/.arize/harness/config.json`, and registers the hook entries plus the `notify` token-usage backstop in `~/.codex/config.toml`. After installing, approve the hooks via Codex's `/hooks` command (one time per user account).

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
| Hook config file | `~/.codex/config.toml` |
| Hook events handled | `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `PermissionRequest`, `Stop` (via real Codex hooks); `agent-turn-complete` (via `notify`) for token usage |
| Env override file | `~/.arize/harness/settings/codex.json` (`env` block) |
| State directory | `~/.arize/harness/state/codex/` (state files + tool span JSONLs) |
| Log file | `~/.arize/harness/logs/codex.log` |

## Trust prompt

Codex requires explicit user trust for non-managed hooks before they fire. After install, run:

1. `codex` (start a session)
2. Type `/hooks` and approve the `arize-harness hook codex` entries.

Without this one-time approval, hooks won't fire and traces will be limited to the `notify`-based fallback (single LLM span per turn, no tool spans).

## Verifying tracing

Run any Codex command:

```bash
codex exec "explain what this file does" path/to/file.py
```

Then check:

- Hook activity in `~/.arize/harness/logs/codex.log`.
- Per-thread state files in `~/.arize/harness/state/codex/` show recent activity.
- Spans appear in your configured project in Arize AX or Phoenix.

Errors are always logged. For routine hook activity, add `"ARIZE_VERBOSE": "true"` to the `env` block of `~/.arize/harness/settings/codex.json` (or export it in your shell) and re-run. See the [main README's Environment variables section](../../README.md#environment-variables) for the full list of runtime overrides (`ARIZE_TRACE_ENABLED`, `ARIZE_DRY_RUN`, `ARIZE_TRACE_DEBUG`, etc.).

## Lifecycle watchers

The runtime supports `arize-harness hook codex session-start`, `user-prompt-submit`, `stop`, `interrupt`, and `session-end`. Each observer accepts a Codex hook payload on stdin and requests a detached watcher for that session only. The watcher exports the root LLM span and TOOL children only after the exact matching, newline-complete `task_complete` record. A Stop or Interrupt event alone does not close a turn.

Each watcher runs for at most 30 seconds, with cooperative checks between rollout scans and exports. A current scan or transport call can exceed that budget. After the requested completed turn has been attempted and no newer hinted or observed turn needs attention, the watcher exits. There is no successor process. If the terminal record arrives after timeout, another lifecycle event is needed to start a watcher. With no later event, telemetry can be lost.

Delivery is best effort. The runtime saves a session byte cursor and last attempted turn before transport. Failed sends and interrupted attempts are not retried on later hooks or process restarts. No payload outbox, hint queue, per-turn receipt collection, or global recovery command exists. Session metadata contains identities, paths and adoption/cursor information, not prompt or span content.

With `ARIZE_TRACE_ENABLED=false`, hooks do not start watchers or save new observations. Running watchers refresh settings and stop before the next rollout scan. The runtime checks tracing and privacy settings again before building and sending spans. Installed Python watchers use isolated startup, so the project directory and `PYTHONPATH` cannot change worker imports.

Coverage is main-thread only. Inputs with a nonempty `agent_id` are ignored. Missing, null, or empty `agent_id` values use main-thread handling. Nested subagent spans are outside this runtime's scope.

The first hook records an adoption boundary. A first Stop can capture its explicit current turn even when its terminal record is already on disk. Automatic discovery excludes earlier history and includes turns that complete after adoption. For a delayed rollout, discovery requires a terminal timestamp at or after adoption, unless the explicit current hint matches. Later hints do not rewind a cursor through rejected history. A changed or replaced rollout starts a fresh observation boundary and can lose uncertain intervening turns. Old scheduler metadata is preserved but not used for delivery.

## Troubleshooting

**Hooks not firing.** Run `codex` → `/hooks` and confirm the `arize-harness hook codex` entries are listed and trusted. If they aren't listed at all, re-run the installer.

**No spans appear.** Check `arize-harness status` for the tracing line. Check `~/.arize/harness/logs/codex.log` for backend/auth errors. Confirm the hooks are trusted via `/hooks`.

**Disable temporarily.** Untrust the entries via `codex` → `/hooks`, or set `"ARIZE_TRACE_ENABLED": "false"` in the `env` block of `~/.arize/harness/settings/codex.json`; it applies from the next event. Full uninstall: `./install.sh uninstall codex`.
