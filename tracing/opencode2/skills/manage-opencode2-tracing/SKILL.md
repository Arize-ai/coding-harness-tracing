---
name: manage-opencode2-tracing
description: Set up and configure Arize tracing for OpenCode V2 terminal coding sessions. Use when users want to set up tracing, configure Arize AX or Phoenix for opencode2, enable/disable tracing, or troubleshoot tracing issues. Triggers on "set up opencode2 tracing", "configure Arize for opencode2", "configure Phoenix for opencode2", "enable opencode2 tracing", "setup-opencode2-tracing", or any request about connecting OpenCode V2 to Arize or Phoenix for observability.
---

# Setup OpenCode V2 Tracing

Configure OpenInference tracing for **OpenCode V2** terminal coding sessions to Arize AX (cloud) or Phoenix (self-hosted). OpenCode V2 loads extensions [in-process inside its Bun runtime](https://opencode.ai/docs/plugins/) as plugins. The integration ships as a small TypeScript plugin shim that pulls snapshots through the V2 plugin context and spawns a Python reconciler (`arize-harness hook opencode2`) which emits spans. No separate collector is required.

`opencode2` is the OpenCode V2 harness target. The existing `opencode` target covers OpenCode V1.

## How to Use This Skill

Start by asking where the user is in the setup process:

1. **Already installed?**
   - Check `~/.config/opencode/plugins/arize-tracing.ts` for the Arize plugin shim.
   - Check `~/.arize/harness/config.json` for the `harnesses.opencode2` block.
   - If both are present, go to [Validate](#validate) or [Troubleshoot](#troubleshoot).
2. **Credentials already configured?**
   - Yes: go to [Configure Settings](#configure-settings).
   - No: ask which backend they want.
3. **Backend**
   - Phoenix (self-hosted) -> [Set Up Phoenix](#set-up-phoenix)
   - Arize AX (cloud) -> [Set Up Arize AX](#set-up-arize-ax)
4. **Troubleshooting?**
   - Go to [Troubleshoot](#troubleshoot).

## Set Up Phoenix

Phoenix is self-hosted. Ask if Phoenix is already running. If not:

```bash
# Option A: pip
pip install arize-phoenix && phoenix serve

# Option B: Docker
docker run -p 6006:6006 arizephoenix/phoenix:latest
```

Phoenix UI is at `http://localhost:6006`. Confirm it is reachable:

```bash
curl -sf http://localhost:6006/v1/traces >/dev/null && echo "Phoenix is running" || echo "Phoenix not reachable"
```

Then use the Phoenix endpoint in [Configure Settings](#configure-settings).

## Set Up Arize AX

Arize AX is SaaS or on-prem. Users need an account, a space, and an API key.

- **SaaS:** default endpoint `otlp.arize.com:443`; sign up at https://app.arize.com/auth/join.
- **On-prem:** ask for the custom OTLP endpoint and use it for `harnesses.opencode2.endpoint`.

## Configure Settings

The config file is `~/.arize/harness/config.json`. Read-merge-write it and preserve existing credentials. The `opencode2` entry uses the same backend shape as other harnesses:

```json
{
  "harnesses": {
    "opencode2": {
      "project_name": "opencode2",
      "target": "phoenix",
      "endpoint": "http://localhost:6006",
      "api_key": ""
    }
  }
}
```

Use `"target": "arize"` with the Arize endpoint/API key, and include `space_id` when using Arize AX. Optional project/user fields follow the main README.

### Activate the OpenCode V2 plugin

OpenCode V2 auto-discovers plugins under `~/.config/opencode/plugins/`. There is no `opencode.json` edit and no host settings file to register. The installer writes `~/.config/opencode/plugins/arize-tracing.ts`; OpenCode picks it up on launch.

Install or reinstall:

```bash
./install.sh opencode2
```

Uninstall:

```bash
./install.sh uninstall opencode2
```

Uninstall only removes the plugin when it carries the Arize header marker and removes `harnesses.opencode2` from config.

### Validate

1. Confirm config under `harnesses.opencode2`:
   `cat ~/.arize/harness/config.json`
2. Check Phoenix connectivity:
   `curl -sf <endpoint>/v1/traces >/dev/null`
3. Confirm the plugin exists and starts with the Arize header marker:
   `~/.config/opencode/plugins/arize-tracing.ts`
4. Confirm the hook entry point works:
   `arize-harness status --json` should show `opencode2` registered and healthy.
5. Start a new OpenCode V2 session and check the configured Phoenix/Arize project.

### Confirm

Tell the user:

- Config is at `~/.arize/harness/config.json` under `harnesses.opencode2`.
- Plugin is at `~/.config/opencode/plugins/arize-tracing.ts`.
- `ARIZE_DRY_RUN=true` tests without sending spans; `ARIZE_TRACE_ENABLED=false` disables tracing.
- `ARIZE_VERBOSE=true` enables routine reconciler logging.
- Reconciler errors go to `~/.arize/harness/logs/opencode2.log`; plugin diagnostics go to `~/.arize/harness/logs/opencode2-plugin.log`.
- `ARIZE_TRACE_DEBUG=true` dumps raw snapshots under `~/.arize/harness/state/debug/`.

## Architecture

OpenCode V2 plugins are loaded in-process inside OpenCode's Bun runtime:

1. **TypeScript plugin bridge** at `~/.config/opencode/plugins/arize-tracing.ts`. It uses the V2 plugin API (`export default { id, setup }`), subscribes to `session.step.ended`, `session.execution.succeeded`, `session.execution.failed`, and `session.idle`, reads snapshots via `ctx.session.context({ sessionID })`, follows completed `subagent`/`task` metadata (`state.metadata.sessionID`) to child sessions, and spawns `arize-harness hook opencode2` detached with a V1-shaped snapshot on stdin.
2. **Python snapshot reconciler** (`arize-harness hook opencode2`). Reuses the shared OpenCode reconciler with explicit `opencode2` harness metadata, reconstructs `Turn → LLM → TOOL → AGENT → child LLM/TOOL`, and emits only new spans deduped by message ID, tool `callID`, and child session ID.

## Span Tree

Each trace covers one turn (user prompt → assistant response → execution/idle close):

| Span | Kind | Description |
|------|------|-------------|
| `Turn` | CHAIN | Root span. `input.value` is the user prompt; `output.value` is the assistant's final text. Optional opt-in `input.system`/`input.tools` and `input.attachments` attributes when enabled. |
| `LLM: <model>` | LLM | Child of `Turn` or subagent `AGENT`. Carries model/provider, token counts, cache details, cost, `llm.reasoning`, and sanitized error status. |
| `<tool>` | TOOL | Child of the requesting `LLM`, with sanitized inputs/outputs/errors and tool-specific attributes. |
| `Agent: <name>` | AGENT | Child of a `subagent` tool span when the child session and `parentID` match. Nested subagents are included. |

Recalled text in spans is reference data only.

## Troubleshoot

| Problem | Fix |
|---------|-----|
| Traces not appearing | Check `cat ~/.arize/harness/config.json`, `tail -20 ~/.arize/harness/logs/opencode2.log`, and confirm `~/.config/opencode/plugins/arize-tracing.ts` exists. |
| Plugin not loading | Confirm the file is under `~/.config/opencode/plugins/`, then restart OpenCode V2 and check its plugin error output. |
| Plugin not registered | Run `arize-harness status --json`. Reinstall with `./install.sh opencode2` or `arize-harness setup opencode2`. |
| Old V1 shim also present | Remove `~/.config/opencode/plugin/arize-tracing.ts`; OpenCode V2 discovers both `plugin/` and `plugins/`, so leaving both loads two shims. |
| Missing tool spans | Tool spans emit only after tool state reaches `completed` or `error`. |
| Subagent not linked | Linking requires a completed `subagent` tool part with `state.metadata.sessionID` and a matching child `parentID`. |
| Duplicate spans | Reconciler dedupes by message ID and tool `callID`; check `ARIZE_VERBOSE=true` output for dedup hits. |
| Phoenix unreachable | Verify Phoenix with `curl -sf <endpoint>/v1/traces >/dev/null`. |
| Test without sending | Set `ARIZE_DRY_RUN=true` before launching OpenCode V2. |
| Wrong project name | Set `harnesses.opencode2.project_name` in `~/.arize/harness/config.json`. |
| Missing user attribution | Set `ARIZE_USER_ID` before launching OpenCode V2. |
