---
name: manage-codex-tracing
description: Set up and configure Arize tracing for OpenAI Codex CLI sessions. Use for Codex tracing setup, Arize AX or Phoenix configuration, enabling or disabling tracing, and troubleshooting.
---

# Manage Codex tracing

## Architecture

Use the lifecycle integration for Codex CLI 0.179.0. Register these observers in `~/.codex/hooks.json`, or `$CODEX_HOME/hooks.json` when set:

| Codex event | Installed command suffix |
| --- | --- |
| SessionStart | `hook codex session-start` |
| UserPromptSubmit | `hook codex user-prompt-submit` |
| Stop | `hook codex stop` |
| Interrupt | `hook codex interrupt` |
| SessionEnd | `hook codex session-end` |

Each command uses the absolute path of the persistent `arize-harness` installation. The short observers record pending reconciliation. A bounded detached worker reads the session rollout and exports a root LLM span with TOOL children after the exact turn's durable `task_complete` record. Content, tools, timing, and token usage come from that completed turn. Stop can precede completion or request continuation, so it is not terminal proof.

Preserve foreign `notify` argv exactly, including Computer Use callbacks. Use the installer to migrate recognized tracing-owned notify and legacy hook entries. Do not wrap or chain callbacks. This integration has no notify fallback.

Export uses the shared standard-library HTTP sender: Phoenix OTLP protobuf and Arize AX OTLP JSON. Hook processes do not need third-party dependencies.

## Setup

Ask which backend the user needs and whether a working configuration exists. Use the relevant path only. Keep credentials out of conversations, command output, and diagnostics. Enter credentials locally through the setup wizard or the user's approved secret mechanism.

### Phoenix

Use the user's existing Phoenix endpoint. For a new local instance, install Phoenix or use a container:

```bash
docker run -p 6006:6006 arizephoenix/phoenix:latest
```

The default local endpoint is `http://localhost:6006`. For remote Phoenix, obtain the endpoint and any required API key from the administrator.

### Arize AX

Obtain the API key and space ID through Arize settings. For an on-premises deployment, obtain the OTLP endpoint from the administrator. The default endpoint is `otlp.arize.com:443`.

### Register tracing

From a persistent installation, run:

```bash
arize-harness setup codex
```

Choose the backend and project. To install the management skill in the current workspace, use `arize-harness setup codex --with-skills`.

Setup merges backend settings into `~/.arize/harness/config.json` and runtime overrides into `~/.arize/harness/settings/codex.json`. It preserves unrelated settings and an existing tracing toggle. If `CODEX_HOME` is set, expand it to an existing directory before setup. Setup validates `hooks.json` and `config.toml` before configuration writes and serializes setup and uninstall across processes.

Setup checks `codex --version` before configuration changes, including legacy notify removal. It requires a stable Codex CLI version of at least 0.179.0. Missing, old, failed, timed-out, unknown, or prerelease version probes cause a nonzero exit. Upgrade with `npm install -g @openai/codex@latest`, check the version locally, then rerun setup. Do not bypass this check for dry runs or managed per-user setup and sync. Root system-policy provisioning is exempt because it does not install local hooks.

Use the installer rather than manually replacing `hooks.json`. Preserve user groups, matchers, commands, unknown fields, and foreign notify argv. Setup removes only recognized owned registrations. A failed configuration update restores the prior registration and backend settings.

## Trust and verification

1. Start `codex`.
2. Run `/hooks` and approve the five tracing observers.
3. Run `arize-harness status --json` to check registration.
4. Complete a real turn and check its spans in the configured project.

Registration means that the expected commands exist. Status reports hook activation as unverified because it cannot prove Codex trust. Setup does not grant trust. Changed hooks or installations can require approval again. Before approval, lifecycle collection is inactive.

Arize managed setup distributes and reconciles user registration. It does not make those hooks policy-trusted in Codex. Use the supported Codex managed-hook policy separately where required.

## Runtime settings

Merge string values into the `env` block of `~/.arize/harness/settings/codex.json`. Preserve unrelated fields. For example:

```json
{"env": {"ARIZE_TRACE_ENABLED": "false"}}
```

| Variable | Use |
| --- | --- |
| `ARIZE_TRACE_ENABLED` | Enable or disable tracing. Setup preserves an existing value. |
| `ARIZE_LOG_PROMPTS` | Control prompt and assistant text logging. |
| `ARIZE_LOG_TOOL_DETAILS` | Control tool input logging. |
| `ARIZE_LOG_TOOL_CONTENT` | Control tool output logging. |
| `ARIZE_USER_ID` | Add `user.id` to spans. |
| `ARIZE_PROJECT_NAME` | Override the saved Arize AX project at runtime. |
| `PHOENIX_PROJECT`, `PHOENIX_PROJECT_NAME` | Override the saved Phoenix project. `PHOENIX_PROJECT` takes precedence. |
| `ARIZE_VERBOSE` | Enable routine diagnostic activity. |

Setup ignores runtime project overrides. Reinstall preserves the saved project unless the user enters a replacement. Consult the main environment-variable reference for other shared settings.

## Recovery and troubleshooting

Check `~/.arize/harness/logs/codex.log` for errors and `~/.arize/harness/state/codex/lifecycle/` for pending work. Use a later trusted lifecycle event or run `arize-harness hook codex reconcile` to retry pending reconciliation. A bounded worker cannot guarantee delivery after a process kill with no later invocation. A lost export acknowledgement can cause a retry after server acceptance. Stable span IDs do not prove transport exactly-once delivery.

If registration is missing, rerun setup. If activation is unverified, inspect `/hooks` in Codex. If spans are missing, check the tracing toggle, backend endpoint, project, and authentication. Preserve pending state and worker locks during diagnosis.

## Uninstall

```bash
arize-harness uninstall codex
```

Uninstall removes owned registration and backend entries. It preserves unrelated hooks, changed entries, foreign notify argv, pending state, and lock files.

## Lifecycle watcher scope

Lifecycle observers start a bounded watcher for one main-thread session. The watcher waits for the exact matching, newline-complete `task_complete` rollout record before exporting the LLM span and TOOL children. Stop and Interrupt alone do not close a turn. Watchers stop after completion or a 30-second cooperative deadline. A delayed terminal with no later lifecycle event can be lost.

Delivery is best effort. The attempt cursor advances before transport. Failed or interrupted sends are not replayed on later hooks or process restarts. There is no delivery queue or global recovery command. With tracing disabled, observers do not spawn watchers or record new observations. Watchers refresh tracing and privacy settings before sending.

Inputs with a nonempty `agent_id` are ignored. Missing, null, or empty `agent_id` values use main-thread handling. Nested subagent spans are outside this runtime's scope.
