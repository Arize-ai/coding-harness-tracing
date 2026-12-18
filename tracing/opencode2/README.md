# opencode2 Tracing

Automatic [OpenInference](https://github.com/Arize-ai/openinference) tracing for [OpenCode V2](https://opencode.ai) terminal coding sessions. Spans are exported to [Arize AX](https://arize.com) or [Phoenix](https://github.com/Arize-ai/phoenix).

`opencode2` is the OpenCode V2 harness target. The existing `opencode` target remains the V1 implementation.

## What gets traced

One trace per **turn** (one user prompt → the assistant response → session idle). Each trace preserves the requesting prompt and subagent hierarchy:

| Span | Kind | Notes |
|------|------|-------|
| `Turn` | CHAIN | Root span. `input.value` is the user prompt; `output.value` is the assistant's final text. |
| `LLM: <model>` | LLM | Child of `Turn` (or child subagent `AGENT`). Carries model/provider, token counts, cache read/write tokens, cost, reasoning text (`llm.reasoning`), and sanitized error status/message (`status.code`/`status.message`). |
| `<tool>` | TOOL | Child of the requesting `LLM`, with sanitized input/output and tool-specific attributes. |
| `Agent: <name>` | AGENT | Child of a `subagent` tool call when the child session and `parentID` are available. Nested subagents are included. |

## Architecture

1. **TypeScript plugin shim** (`~/.config/opencode/plugins/arize-tracing.ts`) uses the OpenCode V2 plugin API. It subscribes to `session.step.ended`, `session.execution.succeeded`, `session.execution.failed`, and `session.idle`, reads session snapshots through `ctx.session`, and sends a V1-shaped snapshot to the Python reconciler.
2. **Python snapshot reconciler** (`arize-harness hook opencode2`) reuses the shared OpenCode reconciler with separate `opencode2` config, state, and log namespaces. It emits `Turn → LLM → TOOL → AGENT → child LLM/TOOL` spans, deduplicated by message and tool-call IDs.

## Setup

The installer prompts for the backend (Phoenix or Arize AX) and project name, writes credentials to `~/.arize/harness/config.json` under `harnesses.opencode2`, and installs the plugin at `~/.config/opencode/plugins/arize-tracing.ts`.

### macOS / Linux

```bash
curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- opencode2
```

Uninstall:

```bash
curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- uninstall opencode2
```

### Windows (PowerShell)

```powershell
iwr -useb https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.bat -OutFile $env:TEMP\install.bat
& $env:TEMP\install.bat opencode2
```

Uninstall:

```powershell
& $env:TEMP\install.bat uninstall opencode2
```

### Local setup

```bash
git clone https://github.com/Arize-ai/coding-harness-tracing.git
cd coding-harness-tracing
./install.sh opencode2
```

Uninstall removes the plugin file only when it carries the Arize header marker and removes the `harnesses.opencode2` config block.

> **Migration note:** OpenCode V2 also discovers `~/.config/opencode/plugin/`. If you previously installed the V1 `opencode` harness, uninstall `opencode` or remove its `arize-tracing.ts` plugin before installing `opencode2` so OpenCode doesn't load both shims.

## Default settings

| Setting | Default |
|---------|---------|
| Harness key | `opencode2` |
| Project name | `opencode2` |
| Phoenix endpoint | `http://localhost:6006` |
| Arize AX endpoint | `otlp.arize.com:443` |
| Plugin file | `~/.config/opencode/plugins/arize-tracing.ts` |
| Lifecycle events forwarded | `session.step.ended`, `session.execution.succeeded`, `session.execution.failed`, `session.idle` |
| Span tree | `Turn` (CHAIN) → `LLM` → `TOOL`; subagent tools may contain `AGENT` → child `LLM`/`TOOL` |
| Trace granularity | one trace per turn |
| State directory | `~/.arize/harness/state/opencode2/` |
| Log file | `~/.arize/harness/logs/opencode2.log` |

## Verifying tracing

Run any OpenCode V2 session as usual. Check the configured project in Arize AX or Phoenix.

- Reconciler errors and stderr are written to `~/.arize/harness/logs/opencode2.log`; plugin diagnostics are written to `~/.arize/harness/logs/opencode2-plugin.log`.
- Set `ARIZE_VERBOSE=true` before launching OpenCode to see routine reconciler activity.
- Set `ARIZE_TRACE_DEBUG=true` to dump raw snapshot payloads under `~/.arize/harness/state/debug/`.
- Set `ARIZE_TRACE_ENABLED=false` to disable tracing.

## Limitations

- Subagent linking relies on the `subagent` tool's `state.metadata.sessionID` and the child session's `parentID`. If either is absent, the reconciler does not invent a parent link.
- Prompt-file attachment capture is disabled by default. Set `ARIZE_OPENCODE2_CAPTURE_ATTACHMENTS=true` to capture metadata (name, MIME type, source type, size, sanitized URI). Inline text capture is also off unless `ARIZE_OPENCODE2_ATTACHMENT_TEXT_MAX_CHARS` is set to a positive limit (max 1 MB).

System-prompt and tool-definition capture is disabled by default. Set `ARIZE_OPENCODE2_CAPTURE_CONTEXT=true` to include them as `input.system` and `input.tools`.
