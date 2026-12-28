# Kiro CLI Tracing

Automatic [OpenInference](https://github.com/Arize-ai/openinference) tracing for the Kiro CLI. Spans are exported to [Arize AX](https://arize.com) or [Phoenix](https://github.com/Arize-ai/phoenix). Each traced session emits LLM turns, tool calls, cost in credits, model information, and turn duration. Token counts (`llm.token_count.prompt`, `llm.token_count.completion`) are included only when Kiro CLI reports them — currently Kiro bills via credits, not tokens.

## Setup

The installer prompts for your backend (Phoenix or Arize AX) and project name, writes credentials to `~/.arize/harness/config.json`, and registers hooks in a Kiro agent config under `~/.kiro/agents/<agent>.json` (default agent: `arize-traced`). You can optionally have the installer run `kiro-cli agent set-default <agent>` so the traced agent is used by default.

Pass `--with-skills` to also copy the `manage-kiro-tracing` skill into the current directory's `.agents/skills/` so coding agents in this workspace can help manage Kiro tracing configuration.

### Remote setup

#### macOS / Linux

Install:

```bash
curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- kiro
```

Uninstall:

```bash
curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- uninstall kiro
```

#### Windows (PowerShell)

Install:

```powershell
iwr -useb https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.bat -OutFile $env:TEMP\install.bat
& $env:TEMP\install.bat kiro
```

Uninstall:

```powershell
iwr -useb https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.bat -OutFile $env:TEMP\install.bat
& $env:TEMP\install.bat uninstall kiro
```

### Local setup

```bash
git clone https://github.com/Arize-ai/coding-harness-tracing.git
cd coding-harness-tracing
```

**macOS / Linux**

Install:

```bash
./install.sh kiro
```

Uninstall:

```bash
arize-harness uninstall kiro
```

**Windows (PowerShell)**

Install:

```powershell
install.bat kiro
```

Uninstall:

```powershell
install.bat uninstall kiro
```

## Default Settings

| Setting | Default |
|---------|---------|
| Harness key | `kiro` |
| Project name | `kiro` |
| Phoenix endpoint | `http://localhost:6006` |
| Arize AX endpoint | `otlp.arize.com:443` |
| Default agent name | `arize-traced` |
| Hook config file | `~/.kiro/agents/<agent>.json` |
| Hook events registered | CLI 2.x: `agentSpawn`, `userPromptSubmit`, `preToolUse`, `postToolUse`, `stop`; CLI 3.x: `SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `SessionEnd` |
| Session data | CLI 2.x: `~/.kiro/sessions/cli/`; CLI 3.x: `~/.kiro/sessions/<workspace-hash>/<session-id>/` |
| State directory | `~/.arize/harness/state/kiro/` |
| Pending V3 spans | `~/.arize/harness/state/kiro/outbox/` |
| Log file | `~/.arize/harness/logs/kiro.log` |

## Usage

```bash
# If you set arize-traced as Kiro's default during install:
kiro-cli chat
# Otherwise:
kiro-cli chat --agent arize-traced
```

## Verifying tracing

Run a Kiro session with the traced agent (see [Usage](#usage) above). The installed hooks fire on the lifecycle events supported by your CLI version. CLI 3.x uses PascalCase trigger names, including `SessionStart` in place of `agentSpawn`; `SessionEnd` retries any pending turn spans.

- Errors land in `~/.arize/harness/logs/kiro.log` always; set `export ARIZE_VERBOSE=true` before launching Kiro to also see routine hook activity.
- Confirm spans appear in your configured project in Arize AX or Phoenix.
- Kiro meters in credits, not tokens — cost lands in `kiro.cost.credits` and token-count attributes are omitted when 0 (see [Limitations](#limitations)).

See the [main README's Environment variables section](../../README.md#environment-variables) for the full list of runtime overrides (`ARIZE_TRACE_ENABLED`, `ARIZE_DRY_RUN`, `ARIZE_USER_ID`, etc.).

## Span shape

### LLM span

| Attribute | Description |
|-----------|-------------|
| `session.id` | Kiro session UUID |
| `openinference.span.kind` | `LLM` |
| `input.value` | User prompt |
| `output.value` | Assistant response |
| `llm.output_messages` | Structured assistant response |
| `llm.model_name` | Model ID from Kiro session data (e.g. `auto`) |
| `llm.token_count.prompt` | Prompt token count (when reported, omitted when 0) |
| `llm.token_count.completion` | Completion token count (when reported, omitted when 0) |
| `llm.token_count.total` | Total token count (when reported, omitted when 0) |
| `kiro.cost.credits` | Cost in credits from metering data |
| `kiro.metering_usage` | Full metering usage JSON |
| `kiro.turn_duration_ms` | Turn duration in milliseconds |
| `kiro.agent_name` | Name of the Kiro agent |
| `kiro.context_usage_percentage` | Context window usage percentage |

LLM spans are enriched from Kiro's local session data. CLI 2.x uses `~/.kiro/sessions/cli/<session_id>.json`; CLI 3.x reads `session.json` and `messages.jsonl` from the matching workspace session directory. Since V3 may write usage after the Stop hook returns, tracing atomically saves the span job under `~/.arize/harness/state/kiro/outbox/` before returning. A detached worker waits up to ten seconds for the matching assistant, usage summary, and turn-end records. If they remain incomplete, it sends the available data as a partial span. The job is removed only after a successful send; later hooks, including V3 `SessionEnd`, retry failed deliveries with backoff.

### TOOL span

| Attribute | Description |
|-----------|-------------|
| `tool.name` | Tool name (alias form) |
| `tool.description` | Purpose of the tool call (from `__tool_use_purpose` in tool input) |
| `input.value` | Serialized tool input JSON |
| `output.value` | Serialized tool response JSON |

TOOL spans are parented to the LLM turn they belong to.

## Limitations

- **Token counts are 0.** `input_token_count` and `output_token_count` are reported as 0 in current Kiro CLI versions. Kiro meters in credits instead — see `kiro.cost.credits`. Token count attributes are omitted when 0.
- **FIFO tool matching.** Kiro does not expose a tool-call ID, so pre/post tool events are matched using a FIFO stack. This assumes serial tool execution within a session.
- **Session data read is fail-soft.** V3 session files are an internal storage format that may change between Kiro releases. If the local session record is unavailable or remains incomplete after the ten-second grace period, the LLM span is still emitted with the data available at that point. Cost and duration may be absent.
- **Outbox delivery is at-least-once.** Failed sends remain in the outbox and are retried on later hooks. A process crash after AX accepts a span but before its job is removed can resend the same span ID.

## Uninstall

Uninstall removes hook entries from the agent config. If the `arize-traced` agent was created by the installer, the agent file is deleted. If hooks were added to a pre-existing agent, the hooks are removed but the agent file is preserved.
