# Notify-free finalization design

## Recommendation

Use lifecycle hooks to start a bounded watcher for the current session. Keep rollout parsing. Export a completed turn only after reading its exact `task_complete` record as a complete JSONL line. Preserve the user's `notify` command without wrapping or replacing it.

Delivery is best effort. Each session has a short-lived detached watcher and minimal observation/attempt cursors. The watcher records an attempt before sending through the shared transport. Failed exports are not queued for later retries. A timeout or process failure can lose telemetry. This policy replaces the earlier durable outbox and global reconciliation design.

The runtime is in `tracing/codex/hooks/lifecycle.py`. Historical evidence in this lab applies to its recorded source snapshots. Validate the simplified watcher separately with synthetic protocol, payload, privacy, process, and installation-boundary checks. Live Codex and platform evidence are separate gates.

## Released source evidence

Source version: Codex 0.179.0, commit `def35dcf1e9d26e96d542cbe87d9db15d088cb6b`.

- [`hooks/src/schema.rs`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/hooks/src/schema.rs#L529-L677): hook stdin payloads below.
- [`hooks/src/events/stop.rs`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/hooks/src/events/stop.rs): Stop dispatch and aggregation. A sibling hook can return `{"decision":"block","reason":"Continue the check"}`. Do not treat `stop_hook_active` as terminal proof.
- [`core/src/session/turn.rs`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/session/turn.rs): `TurnCompletionHooks::run_stop`, `run_after_agent`, and `finish` run Stop before the legacy notification. Repeated Stop checkpoints can belong to one turn.
- [`core/src/tasks/mod.rs`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/tasks/mod.rs): terminal processing completes timing, chooses `TurnComplete` or `TurnAborted`, and sends the terminal event. The normal path then explicitly calls `flush_rollout()`. Its comment states that buffering writers need a barrier for the terminal event. Flush failure produces a warning. The abort path also flushes after its terminal event.
- [`hooks/src/events/session_end.rs`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/hooks/src/events/session_end.rs): SessionEnd runs at teardown, uses reason `other`, and has a one-second default and three-second maximum timeout. It is not a per-turn callback.
- [`hooks/src/engine/dispatcher.rs`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/hooks/src/engine/dispatcher.rs): `async: true` handlers are scheduled through the command runtime.
- [`hooks/src/engine/command_runner.rs`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/hooks/src/engine/command_runner.rs): `CommandHookRuntime::shutdown` closes the concurrency semaphore and calls `tasks.abort_all()`. Official asynchronous execution is not a durable worker service.

Stop can expose response and usage records that have already been queued. It cannot establish that another hook will not request continuation. File stability, EOF, a token-count record, a PostModelRequest callback, and SessionEnd are not substitutes for the exact terminal record.

## Exact relevant hook payloads

Types below describe emitted stdin JSON. `string|null` means a JSON string or null. Required fields are listed without `?`.

| Event | Fields |
| --- | --- |
| Stop | `session_id:string`, `turn_id:string`, `transcript_path:string|null`, `cwd:string`, `hook_event_name:"Stop"`, `model:string`, `permission_mode:string`, `stop_hook_active:boolean`, `last_assistant_message:string|null`, `workspace_roots?:string[]` |
| SessionEnd | `session_id:string`, `transcript_path:string|null`, `cwd:string`, `hook_event_name:"SessionEnd"`, `reason:"other"` |
| SessionStart | `session_id:string`, `transcript_path:string|null`, `cwd:string`, `hook_event_name:"SessionStart"`, `model:string`, `permission_mode:string`, `source:string` |
| UserPromptSubmit | `session_id:string`, `turn_id:string`, `transcript_path:string|null`, `cwd:string`, `hook_event_name:"UserPromptSubmit"`, `model:string`, `permission_mode:string`, `prompt:string`, `agent_id?:string`, `agent_type?:string` |
| Interrupt | `session_id:string`, `turn_id:string`, `transcript_path:string|null`, `cwd:string`, `hook_event_name:"Interrupt"`, `model:string`, `permission_mode:string` |

SessionStart and SessionEnd have no `turn_id`. Use them to observe a validated session rollout. Do not copy the most recent turn ID into their payloads. Store session identity and cursor metadata, not hook prompt or response text. The tracing observer returns exit status zero with empty stdout and never requests continuation.

## Minimal state and execution

1. Validate stdin at the edge. Accept only a nonempty session identity and, for turn-specific events, a nonempty turn identity. Resolve a null transcript path later from the validated session identity. Never select the newest arbitrary rollout.
2. Under a short per-session state lock, record the resolved Codex home, session identity, rollout location, observation boundary, and current turn hint. Keep only scan/attempt cursors and the last attempted identity for duplicate suppression. Store no hook content or serialized span payload.
3. Probe and acquire the watcher lifetime lock under that session's state lock. Only one watcher may observe a session at a time. Different sessions can run independently. Detach the process and close inherited input/output descriptors. Python installs use isolated startup with `-I`; frozen builds use the session-addressed worker command. Windows uses detached-process flags and the existing cross-platform file lock, with native runtime verification still required.
4. Read only this session's rollout in bounded chunks. Leave incomplete JSONL records for a later poll, including split UTF-8 sequences. Strictly validate the session and complete matching terminal record before export, including oversized terminal messages. Exclude pre-observation history without repeatedly extracting old turns. Target-turn parsing and payload construction require memory proportional to the recorded content.
5. Parse the complete target turn through its terminal record. Include continuation responses and tools from all Stop checkpoints in that turn. Do not read the next turn into it. Derive timing from rollout data, not the hook timestamp. Preserve the supported span hierarchy and content-logging policy.
6. Under the session state lock, record the attempt cursor before sending. Then acquire the transport lock, reload settings, check trace and installation enablement, build the payload under the current privacy policy, and use the shared sender. A failed attempt is not replayed by a later hook or process. Keep state locks out of parsing, polling, and network requests.
7. Use a 30-second soft watcher deadline. Stop after the requested completion has been attempted, unless a newer session event requires further observation within the budget. A later hook can start another watcher. There are no global session scans, saved delivery payloads, receipt collections, or successor workers. Parsing or an in-flight send can overrun the cooperative deadline.

Use stdlib facilities only in hook/runtime code. Reuse project helpers for file locks and private atomic metadata replacement. Session metadata supports observation and duplicate suppression, not durable delivery recovery.

### Watcher exit race

Serialize hook metadata/start and final request inspection/lifetime release with the same per-session state lock. Check whether a newer hint arrived before exiting. Temporary startup contenders are allowed, but only one watcher may hold the session lifetime lock. A deadline exit may lose work and must not start a successor.

### Delivery and installation boundary

Record the attempt before transport. If the process dies after that update or the send fails, the turn can be lost. Use the repository's shared OTLP transport without a separate lifecycle retry queue.

Refresh tracing, privacy, backend, and cutoff settings before export. The installation-enabled marker and transport lock prevent new sends after uninstall disables transport. Disabling waits for any current send to finish. Preserve the control-file location and live lock inodes during uninstall.

Set the installation flag under the transport lock. Preserve the control file when the explicit flag already matches, so repeated setup does not replace unchanged state. Return the previous effective flag for rollback.

## Terminal policy

For the smallest migration, keep the current completed-turn semantics: `task_complete` authorizes completed-turn export. A terminal completion can carry an error, so preserve that error rather than forcing success.

A `turn_aborted` record is a different terminal outcome. Supporting it requires an explicit parser/export policy for interruption and partial content. An Interrupt hook by itself is not enough. When no valid completion record appears before the watcher exits, export no completed span. Do not fabricate completion or attach its usage to the next turn.

SubagentStop is separate from root Stop. Ignore subagent lifecycle inputs before changing root-session state. Do not infer a root completion from a subagent callback.

## Offline checks and remaining verification

An ephemeral Python stdlib protocol model was run without model, auth, configuration, or repository changes. The RED negative control rejected immediate Stop export. The terminal-gated model passed 120 permutations of repeated Stop, SessionEnd, UserPromptSubmit, and Interrupt hints, repeated hints after completion, continuation before completion, wrong-turn isolation, and an incomplete terminal line. This establishes the modeled gating invariant only. It does not test Codex dispatch, filesystem recovery, OTLP ingestion, or a production implementation.

Validate the simplified watcher with notify/candidate payload parity plus independent literal span attributes, usage, privacy, identity, and parent assertions. Cover continuation, delayed and partial terminals, Unicode/CRLF and oversized records, resumed history, missing identities and paths, concurrent sessions and hooks, prompt completion exit, timeout, failed-send no-retry, settings changes, and the uninstall transport barrier. Exercise the real CLI and installed-wheel detached watcher with project import shadows. Keep these synthetic checks distinct from the historical live runs in `RESULTS.md`.
