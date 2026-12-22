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

## Lifecycle reconciliation runtime

The lifecycle runtime supports `arize-harness hook codex session-start`, `user-prompt-submit`, `stop`, `interrupt`, and `session-end`. Each observer accepts a Codex hook payload on stdin and durably queues reconciliation. The bounded detached worker exports the root LLM span and TOOL children only after the matching complete `task_complete` rollout record.

Hints contain only session and turn identities, the rollout path, and ownership metadata. The runtime writes each hint before requesting the coordinator lock. If that lock times out, the hint is retained for an active worker, a later hook, or explicit reconciliation. A retained hint does not guarantee a worker is running. A failed intake write logs that the hint could not be queued.

Each hook invocation and worker pass merges at most 32 retained hints. A worker checks its time budget before each merge and retains the rest. If intake is pending at worker expiry, it requests a successor. Incomplete turns that were already visited do not by themselves start a successor.

With `ARIZE_TRACE_ENABLED=false`, hooks retain metadata but do not start workers. An existing worker refreshes settings and exits without polling rollouts, after applying stricter privacy settings to pending payloads. Re-enable tracing and run reconciliation to recover retained work. Installed Python workers use isolated startup, so the project directory and `PYTHONPATH` do not affect worker imports.

Lifecycle coverage is main-thread only. Codex subagents share the root session ID but have separate transcripts. Lifecycle inputs with a nonempty `agent_id` are ignored before queuing work, so child events cannot change the main thread's transcript or turn ownership. Missing, null, or empty `agent_id` values use main-thread handling. Nested subagent spans are outside this runtime's scope.

The first lifecycle hook records a fixed ownership boundary for each session. Resuming a session does not import earlier notify-era turns. Explicit lifecycle turn hints and queued outbox work remain recoverable. A turn active at adoption is eligible when its terminal record arrives later. When the rollout is unavailable or replaced, automatic discovery requires a valid record timestamp at or after adoption. Use a turn-specific lifecycle hint to recover a turn with an older or missing timestamp.

Run `arize-harness hook codex reconcile` to retry pending work. Retry payloads retain their span IDs. A lost acknowledgement can cause another send after backend acceptance. Recovery after a process kill requires a later invocation or an external scheduler. Setup in this change still registers the existing notify exporter. Lifecycle registration and Codex hook approval are separate steps.

## Troubleshooting

**Hooks not firing.** Run `codex` → `/hooks` and confirm the `arize-harness hook codex` entries are listed and trusted. If they aren't listed at all, re-run the installer.

**No spans appear.** Check `arize-harness status` for the tracing line. Check `~/.arize/harness/logs/codex.log` for backend/auth errors. Confirm the hooks are trusted via `/hooks`.

**Disable temporarily.** Untrust the entries via `codex` → `/hooks`, or set `"ARIZE_TRACE_ENABLED": "false"` in the `env` block of `~/.arize/harness/settings/codex.json`; it applies from the next event. Full uninstall: `./install.sh uninstall codex`.
