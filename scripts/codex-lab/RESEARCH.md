# Codex lifecycle tracing investigation

Checked on 2026-12-21 against Codex CLI **0.179.0**, the latest stable GitHub and npm release at the time of review, at commit [`def35dcf1e9d26e96d542cbe87d9db15d088cb6b`](https://github.com/openai/codex/tree/def35dcf1e9d26e96d542cbe87d9db15d088cb6b). This is source and documentation evidence, not a completed reliability test.

## Decision

Do not implement payload-only lifecycle tracing. Current Codex still excludes hosted tools from local tool hooks. Test a narrower change: replace the `notify` trigger with lifecycle events, but retain rollout parsing for complete turn data.

Our current Claude integration also reads the transcript at `Stop`. Using the same strategy does not require every field to be present in a hook payload. See [`_handle_stop`](../../tracing/claude_code/hooks/handlers.py).

## Ticket and previous work

- [Arize issue #100381](https://github.com/Arize-ai/arize/issues/100381): an existing notifier prevents Arize registration. Repeated managed setup cannot resolve the conflict. Preserve the existing notifier.
- [PR #40](https://github.com/Arize-ai/coding-harness-tracing/pull/40), merged 2026-05-21: removed a proxy/buffer design and an intermediate lifecycle design. The reported problems were missing built-in tool hooks, inconsistent payloads, hook trust, and usage arriving through `notify` after `Stop`. The replacement reads rollout JSONL when `agent-turn-complete` fires.
- [Issue #101](https://github.com/Arize-ai/coding-harness-tracing/issues/101): the earlier installer treated `notify` argv as multiple callbacks. That did not execute Arize. Current main reports a conflict instead.
- [PR #154](https://github.com/Arize-ai/coding-harness-tracing/pull/154), still open at review: callback chaining rather than lifecycle tracing. The ticket review identifies timeout, independent callback execution, executable-path migration, ownership, and Desktop Computer Use handling as unresolved acceptance cases. It is an alternative, not evidence that lifecycle coverage is fixed.
- [Issue #76](https://github.com/Arize-ai/coding-harness-tracing/issues/76): higher-fidelity trace reconstruction and per-response attribution. Keep that separate from changing the registration trigger.

## What can invalidate the approach

### Tool coverage is still incomplete

The [current hook documentation](https://learn.chatgpt.com/docs/hooks#tool-coverage) excludes hosted tools such as `WebSearch` and direct MCP App calls. Local shell, patches, MCP calls, and many other local function tools have broader coverage now. Do not treat that as complete tool coverage.

The released source confirms this split: [`build_tool_call`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/tools/router.rs#L302-L401) excludes hosted web-search response items, while [`stream_events_utils`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/stream_events_utils.rs#L514-L535) handles them as response items. This invalidates a direct conversion that emits one tool span for each pre/post pair and removes rollout parsing. Related reports: [#20204](https://github.com/openai/codex/issues/20204), [#20616](https://github.com/openai/codex/issues/20616), and [#46373](https://github.com/openai/codex/issues/46373). Open issue status alone is not proof of current behavior.

### A stop event is not yet a proven export boundary

`Stop` is a continuation checkpoint. Another hook can ask Codex to continue. Upstream [tests repeated blocking stops within one turn](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/tests/suite/hooks.rs#L1352). An interruption, model failure, or process kill is not equivalent to a normal stop.

The released source is promising for a lifecycle-triggered rollout reader. [`run_stop_hooks`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/hook_runtime.rs#L496-L517) obtains the transcript through [`hook_transcript_path`](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/session/mod.rs#L6903-L6915), which persists pending rollout records. The writer [flushes those records](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/rollout/src/recorder.rs#L1933-L1943) before returning. This supports visibility of records already queued before the hook, not a completed-turn guarantee. Persistence failures [only produce warnings](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/session/mod.rs#L1869-L1885). Test actual file contents at callback time and missing-file/error cases.

Completed response usage is [recorded](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/session/turn.rs#L4058-L4087), and the final [token-count event is awaited](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/session/turn.rs#L4299-L4305) before sampling returns. Together with transcript persistence, this supports the inference that final response and usage are readable at a normal successful `Stop`. Confirm that at runtime.

The final `task_complete` record is later than `Stop`, and [`notify` also follows Stop](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/session/turn.rs#L1180-L1230). The current Arize parser accepts a turn without that record, but falls back to the last tool end time or turn start for the end timestamp. Reusing it unchanged at `Stop` would give incorrect timing. Finalization must also account for other hooks requesting continuation.

### Model hooks improve usage visibility, but do not replace the transcript

`PreModelRequest` and `PostModelRequest` exist in current Codex. Their [released payload schema](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/hooks/src/events/model_request.rs#L120-L145) includes request, attempt, thread, and turn identity. The post payload includes outcome and nullable usage. They do not provide a complete stream of model content or hosted tool inputs and outputs. Correlate retries by request and attempt identity. Do not assume every attempt has usage. Transcript preparation for these hooks occurs [before the request](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/core/src/hook_runtime/sampling.rs#L83-L149), not as a fresh post-response flush.

### Installation still requires trust

Non-managed hook definitions require explicit trust, and changed definitions require review again. Managed hooks are trusted by policy. An unattended user-level installer cannot assume that writing a hook definition enables tracing. A user hook written by an MDM-launched Arize installer is not automatically a managed Codex hook. See the released [trust decision](https://github.com/openai/codex/blob/def35dcf1e9d26e96d542cbe87d9db15d088cb6b/codex-rs/hooks/src/engine/discovery.rs#L994-L1008).

Use `/hooks` to test normal trust. Use `--dangerously-bypass-hook-trust` only for an explicit test invocation. The Linux lab cannot establish macOS MDM policy behavior, Desktop configuration repair, or Computer Use coexistence.

## Runtime test plan

Keep the production notify exporter as the baseline while recording lifecycle metadata. Do not replace production registration during this investigation.

| Test | Required evidence |
| --- | --- |
| Simple completion, consecutive turns, resumed session | Correct session/turn identity, one terminal export per turn, no response or usage on the next turn |
| Shell success, nonzero exit, parallel shell calls | Correct call identities, input/output, parent relationships, and counts |
| Long-running unified exec and `write_stdin` | Final output belongs to the original call; no early tool completion |
| Native and code-mode patch and MCP calls | Complete tool coverage without counting a wrapper as a second execution |
| Hosted web search and available browser/image tools | Compare lifecycle records against rollout records and emitted tool spans |
| Multiple model calls and retries in one turn | Correct per-attempt usage and turn totals, including failed or cancelled attempts |
| Stop hook requests continuation | No premature final span and no duplicate terminal span |
| Interrupt, model error, normal exit, forced exit | Distinguish delivered events from missing events; define recovery for incomplete turns |
| Delayed rollout writes | Full input, output, and final usage before export; bounded reconciliation if needed |
| Concurrent sessions, repeated/out-of-order events, missing IDs | No state collisions, cross-turn data, or duplicate exports |
| Trusted, untrusted, changed, and managed hooks | Correct activation and visible setup/status behavior |
| Existing notifier and Desktop Computer Use | Original callback and payload behavior unchanged across setup, restart, and removal |

Run both `codex exec` and interactive TUI cases. Inspect record identities and contents, not only callback exit codes or the presence of a Phoenix trace. Record Codex version, model, feature settings, mode, repetitions, observed omissions, and test limitations.

Observer timestamps describe when the observer process ran. Concurrent hooks can start in a different order from source dispatch. Metadata snapshots cannot prove full prompt/output equality. Use controlled, non-sensitive test transcripts for content checks. An authenticated run and a live hosted-tool run are separate from the synthetic Phoenix smoke test.

## Migration acceptance

Proceed only when a notify-free export boundary captures complete turn data in repeated tests, with an explicit recovery strategy for delayed writes and incomplete turns. Preserve existing notifier argv without wrapping or replacing it. Test setup, status, and uninstall with shared ownership rules and concurrent configuration changes.

If `Stop` can precede complete rollout data, a direct switch to synchronous `Stop` export is not acceptable. A bounded deferred reconciliation design would be a separate implementation decision.
