# Notify-free finalization design

## Recommendation

Use lifecycle hooks to enqueue reconciliation, not to export a turn synchronously. Keep rollout parsing. Export a completed turn only after reading its exact `task_complete` record as a complete JSONL line. Preserve the user's `notify` command without wrapping or replacing it.

Use short synchronous hooks and one bounded detached worker per tracing state root. Do not create a permanent process per session. A timeout preserves pending work. A later trusted hook or explicit reconciliation command retries it. Guaranteed eventual delivery after a process kill and no later invocation requires an external scheduler or service. The bounded design cannot provide that guarantee.

The candidate is implemented in `tracing/codex/hooks/lifecycle.py`. Focused tests cover the protocol, durable outbox, privacy, actual process crashes, concurrent workers, and the uninstall transport boundary. Live Codex acceptance and platform checks are separate gates.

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

SessionStart and SessionEnd have no `turn_id`. Use them to reconcile known work or discover terminal turns in a validated session rollout. Do not copy the most recent turn ID into their payloads. Discard prompt and response fields when recording queue metadata. The tracing observer returns exit status zero with empty stdout and never requests continuation.

## Minimal state and execution

1. Validate stdin at the edge. Accept only a nonempty session identity and, for turn-specific hints, a nonempty turn identity. Resolve a null transcript path later from the validated session identity. Never select the newest arbitrary rollout.
2. Under a short coordinator lock, persist pending work keyed by resolved Codex home, session, and turn. Store identities and the rollout location, not hook prompt or response text. Session-level hints request a session scan. UserPromptSubmit covers failures before Stop. Stop, Interrupt, SessionStart, and SessionEnd also request reconciliation.
3. Probe the lifetime lock and spawn under the coordinator. The child acquires its lifetime lock under the same coordinator. Contending startup processes can exist briefly, but only one reconciler holds the lifetime lock. Use a new process session and close inherited input/output descriptors. Frozen builds use `hook codex worker`. Python installs use the lifecycle module entry point. Windows uses detached-process flags and the existing cross-platform file lock, with platform runtime verification still required.
4. Scan at most 4 MiB per session per pass using 64 KiB reads. Persist only metadata, byte offsets, file identity, and a tail digest. Leave an incomplete ordinary line for the next read. Skip oversized record bytes during discovery and retain a tentative turn hint. The strict extractor validates the session and complete matching terminal record before export, including oversized terminal messages. It retains baseline tool-content fidelity. Target-turn parsing and payload construction require memory proportional to the recorded content.
5. Before export, parse the complete target turn through its terminal record. Include continuation responses and tools from all Stop checkpoints in that turn. Do not read the next turn into it. Derive timing from the rollout terminal data, not the hook timestamp. Preserve the existing supported span hierarchy and content-logging policy.
6. Under the session lock, atomically persist an outbox entry containing the complete serialized span batch and stable trace/span identities before sending it. Retry that same batch after failure. Mark acknowledgement durably before retiring pending work. Serialize each turn's export attempt. Do not hold the coordinator lock during network requests or polling.
7. Use a 30-second soft worker deadline, checked between sessions and exports. Each pass permits eight export attempts and 32 sessions, with durable round-robin session and turn cursors. Under the session lock, persist the last attempted turn before transport. Start the next session pass after that turn and wrap around. Permanent failures cannot monopolize later passes, including when one slow send exhausts a worker deadline. `timeout_seconds=0` runs one bounded pass. A scan chunk, target-turn parse, fsync, or in-flight HTTP send can overrun the deadline. HTTP transport has a ten-second timeout. Keep unresolved work for later retry.

Use stdlib facilities only in hook/runtime code. File locks plus atomic replacement and fsync are sufficient building blocks on the Unix lab. Locking and durable storage are separate requirements. Existing project helpers should be reused where applicable.

### Worker exit race

Enqueue-then-spawn with a nonblocking worker lock has a lost-wakeup race: the current worker can make its final scan, a new hook can enqueue, the candidate worker can fail to acquire the lifetime lock, and the current worker can then exit.

Serialize enqueue/start and worker empty-check/exit with the same coordinator lock. On exit, recheck the generation and release the lifetime lock before releasing the coordinator lock. On startup, probe under the coordinator and acquire the worker lifetime lock under that coordinator in the child. This permits temporary startup contenders but prevents concurrent reconciliation. A bounded-runtime exit deliberately can leave pending work.

### Export guarantee

A local outbox prevents concurrent or crash-induced regeneration of different terminal identities. It cannot provide exactly-once remote ingestion: a backend can accept a batch before the process loses the acknowledgement. Stable IDs give retries a consistent identity. Backend deduplication must be checked separately. Do not promise one physical remote record without that evidence.

Stored outbox content follows the logging policy at construction. Before a retry, reload configuration and remove newly disallowed prompt or tool content, even when tracing is disabled. Redaction is monotonic and preserves IDs. The installation-enabled tombstone and transport lock prevent new sends after uninstall disables transport. Disabling waits for any current send to finish. Keep the state directory and lock inodes during uninstall.

Set the installation flag under both transport and coordinator locks. Preserve the control file when the explicit flag already matches, so repeated setup does not replace unchanged managed state. Return the previous effective flag for rollback.

## Terminal policy

For the smallest migration, keep the current completed-turn semantics: `task_complete` authorizes completed-turn export. A terminal completion can carry an error, so preserve that error rather than forcing success.

A `turn_aborted` record is a different terminal outcome. Supporting it requires an explicit parser/export policy for interruption and partial content. An Interrupt hook by itself is not enough. A killed turn with no terminal record stays pending or becomes a local diagnostic after retention expiry. Do not fabricate a completed span or attach its usage to the next turn.

SubagentStop is separate from root Stop. Do not infer a root completion from a subagent callback. Recovery scanning must preserve the parser's existing session and subagent attribution rules.

## Offline checks and remaining verification

An ephemeral Python stdlib protocol model was run without model, auth, configuration, or repository changes. The RED negative control rejected immediate Stop export. The terminal-gated model passed 120 permutations of repeated Stop, SessionEnd, UserPromptSubmit, and Interrupt hints, repeated hints after completion, continuation before completion, wrong-turn isolation, and an incomplete terminal line. This establishes the modeled gating invariant only. It does not test Codex dispatch, filesystem recovery, OTLP ingestion, or a production implementation.

`tests/tracing/codex/test_notify_free_parity.py` now covers 60 cases, including canonical notify/candidate parity with logging enabled and disabled, continuation data, malformed records, null paths, missing IDs and Stop hints, delayed partial terminal lines, copied identities across Codex homes, large tool and terminal records, rotation, cutoff, privacy tightening, retry identity, unchanged installation flags, and fair progress past eight permanently failing outboxes in one session. WebSearch coverage exercises paired `web_search_end` and `web_search_call` records for search queries and open-page URLs with logging enabled and disabled. It checks exact TOOL names, inputs, status output, call IDs, parent relationships, timestamps, terminal gating, no duplicate export, and notify parity. It includes missing, integer, and invalid `completed_at` values. Without an integer completion time, preserve the notify fallback: latest tool end time, or turn start when there are no tools. Strict terminal gating must not replace this fallback with the terminal record timestamp. No-tool cases also check missing, string, and boolean completion times. Fairness checks cover both export-count and deadline limits, preserve identical retry payloads, and reject duplicate sends after acknowledgement. Actual subprocess checks cover eight concurrent workers, detached hook execution, a crash after enqueue, a kill after remote acceptance, and disabling transport while a local HTTP request is blocked. These checks use synthetic rollouts and a local OTLP receiver, not a live model. Remaining gates include live continuation parity, final installed-wheel verification, Windows execution, and additional crash injection around filesystem replacement.
