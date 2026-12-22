# Codex lifecycle lab

Run Codex and Phoenix in two containers in one Podman pod. Observe lifecycle hooks without changing production tracing. The existing `notify` callback exports the baseline spans.

## Start

Install Podman and `uv`. On macOS, start a Podman machine first:

```sh
podman machine init    # once
podman machine start
uv run python scripts/codex-lab/lab.py build
uv run python scripts/codex-lab/lab.py up
uv run python scripts/codex-lab/lab.py smoke
```

Open <http://127.0.0.1:6006>. Select project `codex-lifecycle-lab`. The smoke check sends one synthetic notify event and queries its trace through the Phoenix API. It does not authenticate or call a model. `up` waits for Phoenix, Codex version and recorder readiness. On startup failure it removes the new pod, preserves volumes and returns a nonzero status.

If port 6006 is already in use, set `CODEX_LAB_PORT=6007` for `up`, `status` and subsequent `up` calls. Open <http://127.0.0.1:6007> instead. The container port stays 6006. An existing pod with a different requested port is an error. `down` does not require the override.

Pinned versions: Codex CLI `0.179.0`, `uv` `0.13.5`, Phoenix `version-23.2.0`. The base image uses Node 22 on Debian Bookworm with Python 3.11. The base image and OS packages can change between builds.

## Authenticate

Use a separate test account or API key. Credentials are stored only in the lab home volume.

```sh
uv run python scripts/codex-lab/lab.py login
```

Follow the device authorization instructions. If your organization does not allow device authorization, pipe a key from your password manager to stdin:

```sh
<your-secret-reader> | uv run python scripts/codex-lab/lab.py login --with-api-key
```

Do not place a key in command arguments. No host Codex credentials or host home directories are mounted. The helper does not set an API key in the container environment.

## Observe hooks

Start interactive Codex:

```sh
uv run python scripts/codex-lab/lab.py codex
```

Use `/hooks` to approve `python3 /opt/lab/record.py`. Hooks are not trusted automatically. For an explicit one-off automation test, use the released CLI's hook trust flag:

```sh
uv run python scripts/codex-lab/lab.py codex --dangerously-bypass-hook-trust exec "Reply with OK."
```

This command calls a model and can incur charges. The flag bypasses hook trust only. It does not disable the Codex command sandbox or approval policy. Do not enable the global sandbox/approval bypass.

Inspect metadata from a second terminal:

```sh
uv run python scripts/codex-lab/lab.py shell
cat ~/lab-events.jsonl
cat ~/.codex/hooks.json
```

The lab registers observers for the supported lifecycle events, including `Stop` and `PostModelRequest`. The notify wrapper records a `Notify` boundary, then calls the installed checkout's `arize-harness hook codex notify` entry point. Compare events by `session_id`, `turn_id` and nanosecond timestamps. Hook callbacks run in separate processes. Log order is lock acquisition order, not a total ordering of Codex execution.

Each event contains bounded IDs, tool names, request status and attempt number, payload key names and integer usage counters when provided. When available, a transcript snapshot contains file size, modification time, parsed record count, `token_count` count and `task_complete` count. Counts are turn-scoped when a turn ID is present. No transcript path or text is copied into this log. Rollouts over 1 MiB receive stat metadata only and `partial: true`. Invalid records also mark a partial snapshot. Snapshot reads add observation overhead. These summaries identify timing differences, not span completeness.

## Privacy and persistence

Phoenix is published only on host IPv4 loopback port 6006. Phoenix has no authentication in this lab. Other local processes and containers in the Podman VM can still reach it. Use synthetic test inputs.

The recorder excludes prompts, model responses, tool arguments and outputs. Baseline span content logging is disabled by default. Codex still writes its own transcripts, history and authentication files into the persistent lab home. Phoenix persists traces in a separate named volume. Treat both volumes as sensitive. The notify callback receives Codex's payload in an argument, as required by the existing callback API. Other processes inside the lab may inspect it.

Named volumes:

- `arize-codex-lab-home`: auth, Codex settings, transcripts and event metadata.
- `arize-codex-lab-data`: Phoenix data.

The `/work` Git repository is disposable. No checkout or host directory is mounted. The build context contains package source, declared assets and the lab scripts, not `.git`, `.venv`, host auth or arbitrary repository files. Codex runs as a nonroot user.

The Codex container uses `--security-opt label=disable` to permit its nested Bubblewrap sandbox on SELinux Podman machines. Seccomp, capability limits and the Codex sandbox are enabled. This relaxes SELinux label separation for that container. The smoke check tests a sandboxed shell command without calling a model.

```sh
uv run python scripts/codex-lab/lab.py status
uv run python scripts/codex-lab/lab.py down
```

`down` preserves both volumes. Repeated `up` checks readiness without replacing the pod. A conflicting foreign pod or volume is an error. Do not use these resource names for other work.

## Rebuild

After changing source or lab scripts, run `down`, `build`, `up`, then `smoke`. Authentication and event metadata persist. Existing `~/.codex/config.toml` and `hooks.json` are preserved. Startup rejects malformed files or missing required observer/notify entries. To regenerate these lab files, remove them from the lab shell before `down`, then rebuild. Reapprove changed hooks with `/hooks`. Remove volumes manually only when you intend to delete all stored credentials and traces.

This lab accepts command hook definitions only. Keep the required recorder and notify entries when you edit the isolated configuration.

## Investigation limits

This is a test environment, not a lifecycle migration or proof of reliability. Test interactive and `exec` runs, repeated turns, local tools, hosted web search, cancellation, hook blocking, session resume, compaction and subagents. Inspect identity, usage, final text and terminal-span counts against rollouts before changing production tracing. Native hosted tools can bypass local tool lifecycle events. `Stop` precedes `task_complete` and `notify`, so a transcript parser may need different completion handling.

Linux containers cannot validate macOS Desktop, Keychain, MDM policy or OS-specific hook delivery. Smoke validates local transport and startup only, not authenticated lifecycle events or model behavior.
