# Codex tracing and installation parity contract

## Scope and evidence

Baseline: main commit `38059db49c0ec9a1c80d64c0685868e571a9ca78`.
Codex source pin: CLI `0.179.0`, commit `def35dcf1e9d26e96d542cbe87d9db15d088cb6b`.
This contract separates **baseline behavior** from **migration acceptance**. A baseline defect is not a requirement to reproduce that defect.
Architecture is open. Preserve foreign `notify` argv without wrapping, chaining, replacing, or deleting it. Do not implement production changes from this document alone.

Production references below name files and functions at the baseline commit. The reviewed checkout had no differences in `core/`, `tracing/codex/`, `tests/core/`, or `tests/tracing/codex/` against that commit. Runtime lifecycle evidence is separate from parser unit tests and synthetic OTLP smoke tests. See [RESEARCH.md](RESEARCH.md) for pinned upstream links and runtime limitations.

## 1. Exact baseline span contract

Source: `tracing/codex/hooks/handlers.py`, `_extract_turn_from_rollout`, `_build_and_send_spans`, `_send_legacy_single_span`; `core/common.py`, `build_span`, `build_multi_span`.

### Shape, count, and identity

- One accepted `agent-turn-complete` notify invocation produces one export payload: one root LLM span and N TOOL children. No other notify type produces spans.
- Normal root name is `Turn N`, where N is the number of `task_started` records encountered through the requested turn, with a fallback of 1. `trace.number` is that number as a string.
- N children means one child per extracted `function_call`, `custom_tool_call`, or `web_search_call`, not per callback or model request. Unmatched calls still produce children. Outputs alone do not produce children.
- All spans in a payload share a random 32-hex-character trace ID. Each span has a random 16-hex-character span ID. Each child references the root span ID. The root omits `parentSpanId`.
- `session.id` is the notify thread ID on root and children. Root also has `codex.thread_id` and, when nonempty, `codex.turn_id`. Children do not automatically inherit these latter attributes.
- Child name and `tool.name` equal the extracted tool name. A nonempty call ID produces both `tool.id` and `codex.tool.call_id`.
- Resource `service.name` is `codex`. Instrumentation scope is `arize-codex-plugin`. OpenInference kind attributes are `LLM` and `TOOL`. Both resolve to OTLP INTERNAL kind (1), not separate OTLP LLM/TOOL enum values.
- Baseline has no durable duplicate suppression. Repeating a notify creates fresh IDs and another payload. Do not confuse one invocation's count with an exactly-once delivery guarantee.
- A `spawn_agent` function call is one tool child. Baseline does not reconstruct a nested agent trace or link a child thread's root into the parent's trace.

### Root attributes

Always supplied by the normal Codex builder:

| Attribute | Value/type |
| --- | --- |
| `session.id`, `codex.thread_id` | Thread ID, string |
| `trace.number` | Turn ordinal, string |
| `project.name` | Target-aware configured project, else `codex` |
| `openinference.span.kind` | `LLM` |
| `input.value` | Prompt after prompt privacy policy |
| `output.value` | Assistant output after prompt privacy policy, else `(No response)` |
| `llm.system` | Model-family/provider resolution below |

Conditional attributes:

- `codex.turn_id`, `user.id`, `llm.model_name`, `codex.approval_mode`, `codex.sandbox_mode`: only when their values are nonempty.
- `codex.cwd`: full recorded working directory. `codex.workspace`: its basename. Both are absent when cwd is empty.
- `codex.turn.duration_ms`: recorded task duration when not `None`, including zero.
- `llm.provider`: lowercased string provider, only when nonempty. Missing/null/non-string provider must not become a fabricated provider.
- Nonempty redacted prompt: `llm.input_messages.0.message.role=user` and `.content` equal to `input.value`.
- Nonempty redacted assistant output: `llm.output_messages.0.message.role=assistant` and `.content` equal to that output. The `(No response)` display fallback does not itself create an assistant message.
- Observed usage fields map as specified below. `codex.token_usage` is a JSON string of the extracted usage object, including `model`.

`_llm_identity` matches o1/o3/o4 as model-name tokens, then the ordered `MODEL_FAMILY_SYSTEMS` table in `core/constants.py`. A model-family match takes precedence over provider. Otherwise `openai` and `azure` providers imply system `openai`, missing provider also implies `openai`, and another provider supplies the custom lowercase system. Preserve this distinction between model family and host.

### Tool attributes and content

Always: `openinference.span.kind=TOOL`, `tool.name`, `input.value`, `output.value`, `session.id`.
Conditional: cwd/workspace and call-ID attributes described above.
Tool input uses `ARIZE_LOG_TOOL_DETAILS`. Tool output uses `ARIZE_LOG_TOOL_CONTENT`. Root prompt and assistant output both use `ARIZE_LOG_PROMPTS`.

| Durable record | Tool name | Input | Output and pairing |
| --- | --- | --- | --- |
| `function_call` | `name`, else `function_call` | Raw `arguments` string | `function_call_output.output`, matched by `call_id` |
| `custom_tool_call` | `name`, else `custom_tool_call` | Raw `input` string | `custom_tool_call_output.output`, matched by `call_id` |
| `web_search_call`, action `open_page` | `open_page` | Action URL | Response-item `status` |
| Other `web_search_call` action | `web_search` | Action query | Response-item `status` |

Hosted web-search call ID/start come from the most recent unmatched preceding `web_search_end` event, paired by emission order. Without it, call ID is empty and the response-item time is the start. This is the baseline's limited hosted-tool fidelity, not a guarantee of full web results or all hosted action types.
Local tool hooks cannot replace these rollout-derived hosted spans. Unified exec and `write_stdin` remain separate durable function calls in the baseline. Baseline does not merge their outputs into one execution span.

### Turn selection, content, and timing

- Find the first `sessions/**/rollout-*-<session_id>.jsonl` under active Codex home. `CODEX_HOME` is expanded and must name an existing directory when explicitly set. Default root is `~/.codex/sessions`.
- Read `session_meta.model_provider` before the target turn. Match `turn_context.turn_id` to obtain model, cwd, approval policy, and sandbox policy type.
- Enter the target at matching `task_started.turn_id`. Stop parsing at the next `task_started`. Do not attach the next turn's text, calls, or usage to the target.
- Prompt comes from legacy `event_msg/user_message.message` or paginated `item_completed` with `item.type=UserMessage`. Join nonempty text content parts with newlines. Later nonempty prompt records overwrite earlier ones.
- Latest nonempty `agent_message.message` supplies assistant output. A nonempty `task_complete.last_agent_message` overwrites it when encountered. Baseline processing continues after task_complete until next task_started/EOF.
- Task start/end use `started_at`/`completed_at` integer seconds when their second differs from the outer event timestamp. Otherwise preserve the outer timestamp's millisecond precision. End uses task_complete only when completed_at is an integer. Preserve separately recorded duration_ms.
- Function/custom child start is the call record time, end is its output record time. Missing/zero child start falls back to root start. Missing/zero child end falls back to child start. Hosted timing is described above.
- Export timestamps are millisecond values multiplied by 1,000,000 and encoded as decimal nanosecond strings. Baseline does not clamp reversed timestamps.
- Missing root end falls back to greatest child end, else root start. Missing root start uses current time only without an export cutoff; with a cutoff or unreadable cutoff settings, use zero so the old/undated turn cannot pass the cutoff. A remaining zero end uses current time.
- Malformed JSON lines are skipped. Missing file, empty turn ID, unmatched turn, or file read error returns no extracted turn. EOF after task_started is accepted even without task_complete. This last behavior is unsafe as a new finalization test.

### Usage

Sum integer `last_token_usage` values within the selected turn. If `total_token_usage` is a dictionary equal to the preceding token-count snapshot in that turn, skip the repeated event. Without total snapshots, sum every event. Preserve observed zero. Omit unobserved fields rather than filling them with zero.

| Rollout field | Extracted usage key | Span attribute |
| --- | --- | --- |
| `input_tokens` | `prompt_tokens` | `llm.token_count.prompt` |
| `output_tokens` | `completion_tokens` | `llm.token_count.completion` |
| `total_tokens` | `total_tokens` | `llm.token_count.total` |
| `cached_input_tokens` | `cached_input_tokens` | `llm.token_count.prompt_details.cache_read` |
| `cache_write_input_tokens` | `cache_write_input_tokens` | `llm.token_count.prompt_details.cache_write` |
| `reasoning_output_tokens` | `reasoning_output_tokens` | `llm.token_count.completion_details.reasoning` |

Derive `non_cached_input_tokens=max(input-cached,0)` only when both components were observed. It appears in `codex.token_usage`, not a separate standard token attribute. Do not sum cumulative totals as per-call usage. Do not replace turn totals with the last request's usage or count the same request again from lifecycle and rollout sources.

### Fallback and errors

When rollout or target turn cannot be found, notify fallback emits one root named `Turn`, no children, no trace.number, and zero duration at current time. It includes `codex.notify_fallback="true"`, `llm.system=codex`, thread/turn IDs, project, optional user, redacted notify input/output, and indexed messages. It omits unknown model/provider/usage. `_send_legacy_single_span` suppresses this undated fallback when an export cutoff exists or cannot be read.

All baseline Codex spans use default OTLP status code 1 (OK). A nonzero shell exit, denied tool, model failure, interruption, or aborted turn is not converted into ERROR by this builder. The notify entry point catches exceptions and logs them without a stdout protocol response. A send failure is logged; the handler has no persistent retry queue. Treat these as limits, not affirmative guarantees of error coverage.

### Multimodal boundary

Baseline paginated UserMessage extraction retains text parts and discards image, file, PDF, and other non-text parts. It exports no indexed image/file content, bytes, MIME types, or image token details. Retain text parity without claiming multimodal parity. Any added multimodal representation needs a separate fixture and applicable [OpenInference content conventions](https://openinf.dev/spec/attributes/semantic-conventions.html), including privacy policy for URLs and inline data. Do not serialize arbitrary content objects as a substitute.

## 2. Shared privacy and export contract

Source: `core/common.py`, `_Env`, `apply_harness_env`, `resolve_trace`, `redact_content`, `_trace_export_allowed`, `send_span`; `core/config.py`, `effective_config_path`.

- Apply `settings/codex.json` env values before checking tracing. Saved trace toggle takes precedence over process env, then default on. An unreadable existing settings file disables tracing. Preserve legacy env migration behavior and owner-only settings writes.
- Each logging flag resolves process env, then effective config logging block, then true. Disabled content becomes `<redacted (N chars)>`, including indexed messages. Prompt policy covers both user and assistant text. Tool detail/content switches are independent.
- Baseline `ARIZE_TRACE_DEBUG=true` writes raw notify/extracted objects before redaction. This can bypass content logging settings. Migration acceptance requires disabled-content sentinels absent from logs, debug files, state/queue files, and exports. Record this as a deliberate safety correction, not exact debug parity.
- Do not include credentials or raw unknown CLI arguments in diagnostics. A persistent reconciler must not retain unredacted content merely to retry export. Restrict state permissions and retention.
- At send time reread trace switch and `trace_export_after_ns`. When disabled or settings are invalid/unreadable, discard. With a cutoff, every span start must be at or after it. Reject the entire parent/child payload if any member fails. A deliberate discard returns success so it is not retried.
- A tracing off/on transition establishes an export boundary. Recovery must not replay old or undated turns across it. Recheck privacy and enablement before delayed export, not only at hook arrival.
- Resolve project and backend through shared code. Phoenix endpoint env wins over AX key+space env, then use effective harness configuration. Select system configuration before personal configuration without merging. An unreadable system config must not silently select the personal file.
- Preserve optional user identity precedence and custom attributes. Global custom attributes, harness attributes, then `OTEL_RESOURCE_ATTRIBUTES` form the custom layer. Explicit builder attributes take precedence over that layer. Keep JSON scalar types.
- Phoenix: HTTP POST binary protobuf to normalized `/v1/traces`, resource `openinference.project.name`, optional bearer token. AX: HTTP POST OTLP JSON, injected project routing and harness project type, bearer token and space header. Use shared transport rather than a second backend implementation.
- Network timeout is 10 seconds per POST. Baseline attempts once, accepts 2xx, logs failures, and returns bool. Dry-run performs no POST. New retry behavior needs bounded retention, stop/restart semantics, and tests. A timeout can occur after server acceptance, so exactly-once backend delivery cannot be inferred from a local sent flag.

## 3. Installation, ownership, trust, and managed setup

Source: `tracing/codex/install.py`, `install_legacy.py`, `_toml.py`, `constants.py`; `core/setup/runner.py`, `managed.py`, `status.py`; `core/config.py`.

### Preserve existing setup behavior

- Resolve active Codex home per operation. Invalid explicit CODEX_HOME must fail without modifying default home. Strictly parse existing Codex TOML and shared config before mutation. Do not replace malformed user files with empty objects.
- Use the persistent `arize-harness` path and shared CLI routing. Baseline notify argv is `[absolute-path, "hook", "codex", "notify"]`. Temporary uvx/pipx-run installs must not register paths that will disappear. Preserve POSIX quoting and Windows argv/path handling when choosing a new registration format.
- Preserve target-aware project, backend identity, existing logging settings, disabled trace toggle, unrelated settings keys, and optional user ID updates. Optional skills installation must not become required for tracing.
- Repeat setup and uninstall without duplicate registrations or loss of unrelated entries. Dry-run must not write files.
- Baseline refuses a foreign notifier with NotRegistered, while preserving its argv. Migration must remove this conflict by a separate registration source, not by changing that notifier. Presence of foreign notify must neither block independent lifecycle registration nor imply lifecycle readiness.
- Clean only recognized Arize-owned current/legacy entries. Baseline `_strip_arize_hooks` handles grouped and flat TOML entries for SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, PermissionRequest, Stop, preserving foreign siblings. It does not establish ownership of all future lifecycle entries or an entire hooks file.
- Preserve foreign OTEL configuration. Legacy cleanup has documented heuristic limits, including the loopback-exporter false-positive test. Do not broaden those heuristics to claim ownership of user hooks, exporters, or Desktop Computer Use configuration.
- Uninstall removes only owned registrations, harness config entry, owned environment artifacts, and owned skill links/files. Preserve changed managed entries and unrelated user content. A lifecycle migration needs explicit ownership records for its newly written entries.

### Acceptance beyond baseline

Protect the whole read/modify/write operation with a shared setup/uninstall lock, not just a final rename. Test concurrent setup/setup and setup/uninstall. Use atomic replacement and failure recovery. Keep a working prior installation or restore it after failed replacement. Do not report success after partial registration or trust failure. Document whether an active Codex process must reload configuration or restart.

Do not assume that a syntactically valid hook file is executable by Codex. Non-managed hook definitions require explicit trust. Changes to a definition can invalidate prior trust. Only hooks actually discovered as managed are policy-trusted. An Arize installer launched by MDM that writes a user hook has not thereby created a Codex-managed hook.

Status must distinguish configuration present, command available, trusted/active, pending review, and failed/unsupported activation where observable. Do not infer trust from a path substring or from a prior successful setup. Test trusted, untrusted, changed, missing-command, malformed-config, and managed-policy cases. Never persist a trust-bypass flag as the production solution.

Arize managed setup is a separate contract: effective system policy takes precedence over personal config; validate the complete desired harness/backend set before user mutation; run only for eligible user accounts; serialize operations; save `pending` before mutation; save `ready` only on success or `error` on failure; retry partial work on the next synchronization; remove stale managed registrations when policy removes the harness. Repeated sync with a foreign notify must converge without overwriting it. Preserve personal configuration while system policy is present. MacOS policy/MDM and Desktop Computer Use need platform tests outside this Linux lab.

## 4. Finalization sources and recovery

Pinned source reasoning is documented with line links in [RESEARCH.md](RESEARCH.md). The following are design constraints, not an implemented architecture.

| Source | Viable use | Limit |
| --- | --- | --- |
| `Stop` | Wake a rollout reconciler and record a candidate checkpoint | Another Stop hook can continue the same turn; repeated Stop is not terminal |
| `PostModelRequest` | Request/attempt identity, outcome, optional usage cross-check | Not full content/hosted-tool coverage; transcript path preparation is not a post-response flush guarantee |
| Durable `task_complete` | Strongest recorded normal turn-end marker, final output, completed time, duration | Occurs after Stop; file write/flush can lag or fail; requires a later reader |
| Next turn / session-end / later process start | Retry pending prior-turn reconciliation | May never occur; cannot be the only low-latency completion route |
| `Interrupt`, request error, process exit | Record an abnormal candidate and reconcile evidence | Not equivalent to task_complete; forced kill may deliver no hook |
| Notify | Differential baseline only | Must not be required, wrapped, chained, or modified for the migration |

Normal Stop obtains a transcript path through a persistence/flush path. Final sampling usage is awaited before the normal Stop path, which supports visibility of already queued response/usage records. Persistence can fail with only a warning. This does not prove finality because another hook can continue. Nor does it provide task_complete timing, which comes later.

A viable candidate is lifecycle-triggered reconciliation of durable rollout records, with a bounded post-Stop wait or a separately managed reader, plus persistent recovery at a later opportunity. A synchronous Stop hook cannot simply wait forever for a record that Codex emits only after the hook returns. A deferred child process is not automatically durable across process exit, sandbox limits, or OS shutdown. Choose and test its lifetime explicitly before implementation.

Required state invariants:

1. Key work by effective Codex home, actual thread/session, and turn identity. A transcript path alone is insufficient. Separate subagent thread identity from its parent session. Missing IDs must not fall back to a shared `unknown` turn.
2. Persist candidate state and immutable evidence position safely. Duplicate/reordered hooks must converge. Re-read partial final JSONL lines after append, rotation, truncation, or restart. Treat growing EOF as incomplete evidence.
3. Keep a candidate open through continuation Stop and later model/tool activity. Do not publish an immutable terminal span from the first Stop, a quiet interval alone, or the baseline parser's non-None return.
4. Require observed final evidence before normal terminal export, including all available prompt, response, tools, usage, and recorded completion time. Keep model retries and tools attributed to their own turn and call identities.
5. Lock/claim one terminal build per identity. Persist stable export IDs before retry so network ambiguity does not create a new trace each time. State the backend duplicate-delivery limit rather than claiming transport exactly-once.
6. Define bounded behavior for permanently missing task_complete, interruption, model failure, and forced kill. Either keep an explicitly recoverable incomplete record or emit a separately specified incomplete/error result. Do not fabricate successful completion, usage, or a task duration. Any extra spans/status attributes require approved expectations distinct from exact baseline.
7. Recheck trace enablement, cutoff, privacy, and backend configuration at recovery/export. Keep old turns ineligible after off/on. Expose bounded pending/failure diagnostics without content or credentials.

## 5. Differential fixture and verification plan

Use synthetic rollout/payload fixtures, not authenticated model calls. Load the pinned baseline in an isolated process or package root and capture the argument to its shared sender. Feed the same durable data to the candidate through real lifecycle entry points with controlled timestamps. Do not change the shared checkout to main. Clear PYTHONPATH when testing installed wheels.

Normalize only random trace/span IDs with a graph-preserving mapping, attribute ordering, and object-key ordering inside JSON-string attributes. Compare root/child count, names, roles, parent edges, types, session/turn/call IDs, all content fields, observed/missing usage, timestamps, scope/resource, and status. Do not strip differences in timing, counts, output, or redaction to make parity pass. Record approved baseline corrections as separate assertions.

| Fixture family | Required assertions |
| --- | --- |
| Plain legacy and paginated prompts; empty output; missing rollout | Exact normal/fallback fields and omissions, newline joining, indexed messages, no fabricated provider/usage |
| Consecutive and resumed turns; concurrent homes/sessions; subagent thread | Stable identity mapping, correct ordinal, no next-turn contamination, one terminal build per eligible turn |
| Serial/parallel shell, failure, patch, MCP, Code Mode, spawn_agent | Call/output pairing, complete raw args/output, correct tool count/parents, baseline OK status explicitly distinguished from new error policy |
| Hosted search/open_page; unpaired search-end; other hosted actions | Baseline hosted spans retained even without pre/post hooks; unsupported action fidelity documented |
| Unified exec plus delayed write_stdin output | Per-record baseline spans retained, no premature closure or duplicate execution from hook and transcript sources |
| Multiple model requests, retry/error/cancel, repeated total snapshots | Sum deltas once, observed zero preserved, unknown absent, optional cache-write/reasoning fields, noncached derivation |
| Fractional start/end timestamps, integer task times, missing/late task_complete | Exact completed timing when present, no last-tool fallback mistaken for new terminal evidence |
| Blocking/continuation Stop followed by more calls and a second Stop | No early terminal export; final response/usage includes continuation; exactly one terminal build |
| Delayed file creation, partial last line, append after early callback, truncation, unreadable/missing/nonregular path | Bounded handling, later reconciliation, no blocking FIFO read, no cross-turn fallback |
| Repeated/out-of-order callbacks, concurrent workers, crash before/after send, restart recovery | Claims/IDs persist, no duplicate terminal construction; acknowledge POST acceptance ambiguity |
| Interrupt, model error, graceful exit, kill with no final hook | Explicit incomplete/recovery policy, no invented successful terminal result |
| Image/PDF plus text and disabled-content sentinels | Baseline text-only boundary explicit; no accidental payload serialization or privacy leak |
| Privacy flag matrix, trace off/on, malformed settings, export cutoff | No disabled content in spans/logs/debug/state; no old/undated export or orphan child |
| Phoenix/AX env/config precedence, custom attributes, dry-run, failing HTTP | Exact shared routing/wire encoding/resource fields, secret-safe errors, bounded send/retry behavior |
| Fresh/repeated/upgrade/uninstall/dry-run; custom/invalid CODEX_HOME | Owned registration behavior, unrelated content unchanged, invalid input fails before mutation |
| Foreign notify including Desktop callback; mixed/changed hook groups | Foreign argv and invocation behavior unchanged, no chaining, no deleting foreign or changed entries |
| Trusted/untrusted/changed/managed hook definitions; restart | Honest activation/status, normal trust review, no persisted trust bypass |
| Concurrent setup/removal; injected replacement failure | Valid final config, foreign content intact, nonzero failure, prior installation usable/restored |
| Managed policy add/remove/failure/retry; macOS policy/Desktop cases | Desired-state convergence, pending/error persistence, personal settings preserved; platform limitations reported |

Existing anchors: `tests/tracing/codex/test_codex_hook.py` covers turn extraction, text-only paginated input, function/custom/hosted pairing, usage rebroadcasts, identity attributes, redaction, fallback, and cutoff timing. `test_codex_adapter.py` covers tracing requirements. `test_install_codex.py` covers CODEX_HOME, notify ownership, strict TOML, foreign entries, legacy migration, settings, dry-run, and idempotence. Shared checks include `tests/core/test_common.py`, `test_backend_rotation.py`, `test_otlp_proto.py`, `test_runner.py`, `test_status.py`, `test_mdm_sync.py`, and `test_system_config.py`.

Before production acceptance, run focused fixtures, the non-slow repository gate, pre-commit, real CLI success/failure tests, and isolated installed-wheel setup/status/update/uninstall. Use `uv` for commands. Report unsupported platform, trust, Desktop, and authenticated/runtime cases as unverified rather than treating synthetic Phoenix delivery as lifecycle proof.
