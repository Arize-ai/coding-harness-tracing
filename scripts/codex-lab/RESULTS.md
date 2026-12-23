# Notify-free Codex runtime evidence

## Scope and status

Pinned baseline: main `38059db49c0ec9a1c80d64c0685868e571a9ca78`.
Runtime: Codex CLI `0.179.0`, Linux nonroot Podman lab, Phoenix `23.2.0` on host loopback port `6007`.
This report separates completed observations from planned checks. Linux evidence does not establish macOS MDM or Desktop Computer Use runtime support.

Final live ledger: exactly twelve started tasks, including four baseline tasks and eight candidate tasks. Eleven completed and one was deliberately interrupted. No further model task is authorized. All seven completed candidate turns passed same-rollout full OTLP reconstruction and actual Phoenix graph comparison against pinned main, with random IDs and irrelevant ordering only.

## Snapshot provenance

The observations below apply to the source snapshots recorded in each section. They predate the best-effort per-session watcher redesign in [DESIGN.md](DESIGN.md). References to global reconciliation, outboxes, saved retry identities, and explicit reconciliation commands describe that earlier implementation. They do not establish acceptance of the rewritten watcher.

The executable lab smoke check exercises the legacy notify callback and OTLP transport. Validate the session watcher separately with synthetic delayed-completion, CLI, installed-wheel, privacy, and concurrency checks. The twelve-task live budget is exhausted, so new validation must not start model tasks.

## Completed observations

### Readiness without inference

- `codex login status` returned `Logged in using ChatGPT` (exit 0).
- `python3 /opt/lab/inside.py ready` returned exit 0.
- An app-server `initialize` followed by `config/read` returned effective `model=gpt-6-luna` and `model_reasoning_effort=low`. Only these fields were printed. No thread or turn was started by this check.
- The installed baseline `tracing/codex/install.py` SHA-256 equals the file from pinned main: `ef598a1ab90bfc5dd29edc3bb9a6ef4d78d7a5e6dc0d91dcfed80200ac679a7a`.

### Foreign-notify setup conflict on pinned main

In a disposable lab `HOME` and `CODEX_HOME`, create a valid config with a synthetic foreign notifier argv, model settings, and unrelated project trust settings. Run the real installed entry point twice:

```sh
arize-harness setup codex --backend phoenix --non-interactive
```

Both runs returned exit 1. Both preserved the complete original config byte-for-byte, including foreign notifier argv and unrelated settings. Neither created `hooks.json`. Diagnostics explicitly reported that Codex runs one notify program and tracing was not registered.

The initial `/opt/venv` entry point correctly refused setup because it was not a uv/pipx tool install. That refusal did not reproduce the notify conflict. The successful reproduction used a private lab `uv tool install` of an unchanged writable copy of `/opt/source`. The first attempt to build directly from root-owned `/opt/source` failed when setuptools-scm tried to write `core/_version.py`; copying the source into the lab user's private evidence directory resolved this environment issue. No host or active lab hook configuration changed.

Private synthetic evidence remains in the lab home volume under `runtime-evidence/foreign-notify-baseline.json`. Authentication files are excluded.

### Baseline exec new and resume

Both real CLI processes returned exit 0. Each used explicit `gpt-6-luna` and `model_reasoning_effort="low"`, read-only sandbox, and the vetted hook-trust bypass. Resumed rollout context independently confirms the model and low reasoning.

| Case | Model requests | Request attempts | Input | Cached input | Output | Total |
|---|---:|---:|---:|---:|---:|---:|
| exec new | 2 | 2 | 21,224 | 19,281 | 45 | 21,269 |
| exec resume, per-turn delta | 2 | 2 | 23,184 | 22,196 | 49 | 23,233 |

The resumed CLI reports cumulative session usage, not per-turn usage. Its cumulative totals were input 44,408, cached input 41,477, output 94. All four request attempts completed with `attempt_number=1` and no observed retry.

Phoenix contains exactly four spans for this session: two root LLM turn spans and one TOOL child per turn. Both LLM spans contain their exact controlled synthetic input and final response. Both TOOL spans contain their matching synthetic command and output. Their parent IDs match the correct turn. The second LLM usage is the per-turn delta above.

Both Stop observers saw two `token_count` records but zero `task_complete` records for their own turn. Each subsequent Notify observer saw one `task_complete`. Thus final usage is present before normal Stop in these cases, but terminal completion is not. This does not establish safe finalization for continuation Stop.

Private lab evidence: `runtime-evidence/baseline-exec/` contains complete synthetic rollout, hook metadata, CLI output, summaries, and full Phoenix span JSON. No authentication file is included.

### Baseline TUI new and resume

Both TUI turns reached a real rollout `task_complete` and exported exactly one LLM root plus one matching TOOL child. Exact synthetic inputs, final responses, and tool outputs are present. Both rollout contexts specify `gpt-6-luna` and `low`.

| Case | Model requests | Request attempts | Input | Cached input | Output | Total |
|---|---:|---:|---:|---:|---:|---:|
| TUI new | 2 | 2 | 24,631 | 22,139 | 40 | 24,671 |
| TUI resume | 2 | 2 | 24,923 | 24,769 | 44 | 24,967 |

Both turns again had two token-count records and no completion record at Stop, then one completion record at Notify. All request attempt numbers were 1.

The first TUI launch stopped at the normal Folder access trust screen before any rollout or model request. The next launch approved only the disposable `/work` folder. It retained read-only sandboxing and the explicit model settings. The driver observed terminal completion, tried `/quit`, then terminated each TUI process with SIGTERM (wait status 15). Therefore the evidence establishes completed model turns and exported spans, not clean TUI process exit.

A later no-inference check reopened the completed TUI session without a prompt and sent Ctrl-D at idle. Codex exited with status 0. The rollout task-start count was unchanged at two. Private evidence is `runtime-evidence/baseline-tui/idle-clean-exit.json` and its terminal capture. This verifies normal idle exit, not clean exit of the original turn-driving processes.

Private lab evidence: `runtime-evidence/baseline-tui/` contains full synthetic rollout, terminal captures, hook metadata, and full Phoenix span JSON. An unrelated concurrent lab Notify record was excluded by session ID.

### Live budget accounting

The authorized baseline allocation is exhausted: four model task turns, eight model request attempts, no observed retries. Total per-turn usage is input 93,962, cached input 88,385, output 178, total 94,140. No candidate inference is authorized by this baseline allocation.

Full synthetic rollouts and CLI output remain in the private lab home volume. Replay the same rollouts for differential checks, then run a separately authorized fresh candidate with Arize notify absent and a custom notifier present.

### Phoenix duplicate ingestion with stable IDs

A nonbillable synthetic OTLP experiment sent the same fixed-ID parent-and-tool batch twice through real `send_span`. Both sends returned true. Phoenix `23.2.0` returned exactly two spans, with the expected IDs, parent relationship, LLM/TOOL kinds, and exact synthetic input/output.

- Session: `stable-id-probe-11e46834ac9b4a72be41cc1c5517fc6f`.
- Trace: `670113f43ad9427f82451ef2112b2889`.
- Parent: `5d6ca8ff8d764344`. Tool: `e554adf657084840`.
- Private evidence: `runtime-evidence/stable-id-phoenix-qualified.json`.

An initial separate probe omitted the OpenInference kind attribute and therefore produced unknown span kinds. A second probe used new IDs and explicit OpenInference attributes and passed every check above. Neither probe reused baseline span IDs or called a model.

This establishes duplicate-ID ingestion behavior for the tested Phoenix version. Arize AX was not tested. It does not establish universal exactly-once remote delivery after acknowledgement loss.

### Candidate live batch B: hosted search, continuation, interrupt, recovery, image

All four authorized task slots were used. Before this batch, login and app-server effective settings were checked again without a model task: `gpt-6-luna`, effort `low`. Each live invocation used explicit model/effort flags, read-only sandbox, and the vetted hook-trust bypass. Resumed turn contexts confirm these settings.

| Slot | Case | Input tokens | Cached input | Output tokens | Requests | Result |
| --- | --- | ---: | ---: | ---: | ---: | --- |
| B9 | Hosted search and one-shot Stop continuation | 35,919 | 32,285 | 61 | 3 | Completed, exit 0 |
| B10 | Interrupted long command | 11,319 | 8,704 | 43 | 1 | Interrupted, exit 1 |
| B11 | Explicit resume and recovery | 23,042 | 22,804 | 41 | 2 | Completed, exit 0 |
| B12 | Controlled image | 11,341 | 8,704 | 6 | 1 | Completed, exit 0 |

B9 used real `--search`. The CLI recorded a completed hosted search with the controlled query and real results. The durable outer custom `exec` input called `tools.web__run` with `search_query` and response-length arguments. The actual Phoenix TOOL input contains those arguments and query. Its output contains actual result URLs, the title `Example Domain`, and returned page text. These fields match pinned-main reconstruction in full. Current Luna records the hosted call inside custom `exec`, not as a standalone `web_search_call`. The legacy standalone-record branch has fixture coverage only. No dedicated nested WebSearch span was added or observed.

An atomic one-shot Stop observer blocked the first B9 Stop. The initial response was `WEB_INITIAL_DONE_761`; the final response was `CONTINUED_DONE_761`. This consumed one task start and three model requests. Seventy backend-monitor samples observed no span before the durable terminal record. Final export contains the full final response, usage, and hosted result content. The temporary observer was removed after this case. Evidence: `candidate-live-A/web/{summary.json,monitor.json,hosted-content-checks.json,live-phoenix.json}`.

B10 received SIGINT when the long shell command started. The bounded driver finished after 5.64 seconds. The durable record is `turn_aborted` with reason `interrupted`, with no `task_complete`. Phoenix had zero completed spans before recovery, matching pinned-main completed-notify policy. B11 explicitly resumed that thread and completed a new task. Only its LLM root and TOOL child were exported. Assertions verify that its input and tool content contain the recovery fixture, not the aborted command. Its total usage is 23,083 tokens, equal to session cumulative 34,445 minus the aborted task's 11,362. Aborted usage was not charged to the recovery span. Evidence: `candidate-live-A/interrupt/`.

B12 supplied the inspected 64 by 32 red/blue PNG. The real rollout contains one `input_image`, and the response is `red blue`. The actual exported LLM span retains the controlled text input and response exactly as pinned main does, with no TOOL span, image bytes, or invented image attributes. This establishes same-rollout text-retention parity for one image input, not broad multimodal feature support. The first CLI invocation stopped before any thread, task, or model request because `--image` consumed the trailing prompt. The corrected invocation used `--` before the prompt and consumed the still-unused B12 slot. Both captures are retained in `candidate-live-A/image/`.

B9 and B11 each contain two actual spans. B12 contains one. Full OTLP payloads from pinned-main and candidate reconstruction are equal. Independently queried Phoenix reconstruction graphs also match the retained actual live graphs. Counts, parentage, full content, timing, status, usage, privacy fields, and resource/project fields were preserved. Evidence: `runtime-evidence/live-B-replay/comparison.json`.

### Final ledger and trust boundary

Candidate totals: eight started tasks, seven completed, one interrupted, sixteen model requests, all at attempt 1. Per-turn usage totals, including the interrupted task: 187,538 input, 172,334 cached input, 400 output, and 187,938 total tokens. Completed candidate spans contain 176,219 input, 357 output, and 176,576 total tokens. Reasoning and cache-write counts were zero. Four baseline tasks add eight requests, for twelve started tasks and twenty-four model requests overall. The retained actual candidate graphs contain fourteen spans: seven LLM roots and seven TOOL children. Baseline graphs contain eight spans. Reconstruction exports are separate evidence, not extra live tasks.

No model retry occurred. No transport retry or transport failure was observed in these live checks. This is not a measurement of every wire send. Synthetic fixture and process-boundary retry tests are separate evidence. Local terminal acknowledgement and the tested Phoenix graph do not prove universal exactly-once delivery or Arize AX deduplication.

Every candidate model task used the hook-trust bypass. Status reported registration present and activation unverified. One bounded plain TUI launch, without a prompt or bypass, displayed `Hooks need review` and `19 hooks are new or changed`, with review, trust, and continue-without-trusting options. No hook was dispatched and no approval was selected. Ctrl-D did not dismiss that modal, so the driver terminated it at the bound. Task count was twelve before and after, and config/hooks bytes were unchanged. Normal approved hook dispatch and managed hook policy are not proved by this probe. Evidence: `candidate-live-A/plain-trust-probe/`.

The exact foreign notifier argv was preserved. No Arize notify callback or temporary blocking observer is registered. Original active lab and host configuration were not changed. Full prompts, results, rollouts, and authentication stayed in the authorized private lab. Final ledger: `runtime-evidence/candidate-live-A/live-ledger-final.json`.

Verification commands run for this evidence:

- `python3 /home/codex/runtime-evidence/compare_replay.py timing-replay`: PASS.
- `python3 /home/codex/runtime-evidence/compare_live_A.py live-A-replay exec tui`: PASS.
- `python3 /home/codex/runtime-evidence/compare_live_A.py live-B-replay web interrupt image`: PASS.
- `uv run pre-commit run --files scripts/codex-lab/RESULTS.md`: PASS for preceding evidence commits; repeated for this final update.
- `git diff --check -- scripts/codex-lab/RESULTS.md`: PASS for preceding evidence commits; repeated for this final update.

### Candidate live batch A: exec and TUI new/resume

Frozen production commit: `69eef68`, installed handler hash as recorded below. Immediately before the batch, real login, CLI version, and app-server `initialize` plus `config/read` passed without a model task. Effective model was `gpt-6-luna`, effort `low`. All four invocations, including resumes, supplied these settings explicitly. Durable turn contexts confirm them. Read-only sandbox and the vetted hook-trust bypass were used.

Four candidate tasks completed. Exec new/resume returned 0. TUI new/resume each completed and exited 0 after Ctrl-D, without a further task start. The ledger now contains eight started tasks: four baseline and four candidate. Nine candidate model requests used attempt 1. No retry occurred.

| Slot | Case | Input tokens | Cached input | Output tokens | Requests |
| --- | --- | ---: | ---: | ---: | ---: |
| A5 | Exec new, long yield and continuation | 32,213 | 30,047 | 84 | 3 |
| A6 | Exec resume, concurrent dispatch and nonzero command | 23,878 | 22,687 | 69 | 2 |
| A7 | TUI new | 24,753 | 22,196 | 48 | 2 |
| A8 | TUI resume | 25,073 | 24,907 | 48 | 2 |

Usage is per-turn delta, not cumulative session usage. All reasoning and cache-write token counts were zero.

A5 durable custom `exec` input calls `tools.exec_command` with `yield_time_ms:1000`. Its output contains session ID `85593`. The next custom `exec` input calls `tools.write_stdin` with that ID and returns the full controlled output with exit 0. A6 durable input uses `Promise.all` for two `tools.exec_command` calls. Their outputs contain exit codes 0 and 7. This proves concurrent dispatch, not measured execution overlap for these short commands. An initial interpretation of CLI event order as sequential execution was incorrect. Attribution matches pinned main: one TOOL span for each outer custom `exec` call, without separate nested helper spans.

The actual installed candidate graphs contain nine spans: four LLM roots and five TOOL children. For each saved rollout, pinned-main notify reconstruction and frozen-candidate lifecycle reconstruction produced identical complete OTLP payloads after random IDs and irrelevant ordering only. Independently queried Phoenix reconstruction graphs also match the retained actual live graphs, including input, response, usage, tool content, timing, status, and parent relationships. Exec has five spans and TUI has four. Every Stop observer snapshot had zero `task_complete` records. Final graphs contain the final response and usage. Local acknowledged terminal state and the tested Phoenix graph do not establish universal exactly-once remote delivery. Arize AX deduplication was not tested.

The exact foreign notifier argv was preserved, with no Arize notify callback. Original lab and host configuration were not changed. Private evidence: `runtime-evidence/candidate-live-A/{exec,tui}/`, `candidate-live-A/live-ledger.json`, and `runtime-evidence/live-A-replay/comparison.json`. This was the batch A checkpoint, before separate batch B authorization.

### Final installed installer smoke

Read the installer child's retained `runtime-evidence/final-installed-installer-smoke/latest-result.json` and `run-7gr830kp/summary.json`: PASS. Real installed setup, repeated setup, status, and uninstall returned 0. Setup with malformed hooks returned 1 and preserved valid files. Checks cover the exact foreign notifier, user hooks, five owned synchronous registrations, idempotent setup, unverified activation, owned-only uninstall, and disabled transport. This used a separate HOME/CODEX_HOME with PYTHONPATH cleared and no authentication or model calls.

Parent-reported final quality gates for `69eef68`: native focused tests 297 passed and 1 xfailed, full nonroot Linux tests 3,633 passed, 5 skipped, 34 deselected and 1 xfailed, and all-files pre-commit passed. These gates were run by the parent, not repeated for this evidence-only documentation change.

### Timing fallback parity fix verified

Commit `69eef686cde81e9f26a18368c6b9d8d4f323cffc` removes the candidate-only strict completion timestamp fallback. The installed `handlers.py` SHA-256 is `c3ca239b54a4a9fb3077f10533577e645a77dfdaa1d64512fc847f1cb594ba6a`. Lifecycle and installer hashes below are unchanged.

The same private uv tool installation was refreshed with `--reinstall`. Installed handler bytes match the frozen source. The isolated candidate config and original active lab config were byte-identical before and after installation. Existing candidate setup, foreign notifier, and private authentication were reused.

All four saved real turns passed another complete OTLP payload and independently queried Phoenix graph comparison against pinned main. Both exec and TUI cases contained four spans per variant. Only random IDs and irrelevant ordering were normalized. The first backend query passed. No payload was resent. Evidence: `runtime-evidence/timing-install.json` and `runtime-evidence/timing-replay/comparison.json`.

This was a pre-live checkpoint. The later authorized live batches are reported above.

### Historical pre-live production snapshot readiness

Final production snapshot: lifecycle commit `f2d03b9` plus installer commit `f1fa398`. The later `5225a53` change adds tests and design notes only.

SHA-256:

- `lifecycle.py`: `c10d343390cbed8c1eb242647f23f2cc2070647192bf5e6ca6c1fa8fca7d35e2`.
- `handlers.py`: `9232c2737d486b6b0e86e9d7a321bd84c358c0867fe942a09355c6a3ea2d2ce3`.
- `install.py`: `9b69de8fb36576da7729d082bf68638184bec8e467bf178f7c81fd92ec520082`.

All four saved real baseline turns again passed full OTLP and Phoenix graph comparison with IDs/order normalization only. The first immediate backend query ran before asynchronous ingestion was visible and failed its count assertion. A later query of the same retained IDs passed without resending. Evidence: `runtime-evidence/final-replay/comparison.json`.

The final snapshot was installed through a private uv tool installation. Real setup ran twice in an isolated candidate HOME/CODEX_HOME, both returning 0. It preserved the exact existing foreign-notifier argv. No Arize notify callback is present. Real status returned 0 with registration true, activation unverified, tracing enabled, all three content logging flags true, and no credential configured for local Phoenix. The original active lab config was unchanged. Authorized lab authentication was copied privately with mode 0600 and was not printed. Evidence: `runtime-evidence/candidate-live-A/setup-result.json` and `status.json`.

No candidate model task has started at this checkpoint. The remaining ledger allocates four candidate exec/TUI new/resume tasks, then four separately authorized cases: hosted WebSearch combined with one-shot Stop continuation, interrupted task, resumed recovery, and one multimodal task. Interrupted and resumed tasks consume separate slots. The total cap is twelve started tasks, including the four completed baseline tasks.

No-inference preparation passed for a one-shot blocking Stop observer and an interrupt-driver synthetic child. The inspected multimodal fixture is a 64 by 32 RGB PNG, 113 bytes, with red on the left and blue on the right. All preparation files are retained privately in the lab evidence directory. Pinned Codex source shows that a blocking Stop resumes the current active turn, but live task-start accounting must still enforce the cap.

### Safety snapshot replay and installed hook smoke

The same four real baseline turns passed a second complete OTLP and Phoenix graph comparison after lifecycle safety changes. Only random trace/span identities and irrelevant ordering were normalized. All content, timing, usage, privacy, status, resource fields, and parent relationships matched. Evidence: `runtime-evidence/safety-replay/comparison.json`.

Safety snapshot SHA-256:

- `lifecycle.py`: `68e56025f6a4e26ea5353aaba5e4a6c3f2641cec44d89d8664137b6e5ef035a7`.
- `handlers.py`: `a50b328f9bc2a335045195f047796277fcbb7efbed664d158c64f111e19c5c97`.

A private uv tool installation of that snapshot then exercised the real `arize-harness hook codex stop` entry point with `PYTHONPATH` cleared. It used a separate synthetic HOME, CODEX_HOME, state, and Phoenix project. No model was called.

The Stop process returned 0 after approximately 50 ms and spawned the actual detached worker. No spans appeared before a delayed terminal record. After appending `task_complete`, Phoenix contained exactly one LLM span and one TOOL child, with correct parentage, full controlled input, final response `EX_DONE_761`, and total usage 21,269. Repeated Stop and explicit reconcile returned 0 and did not create duplicate spans.

Malformed JSON returned 0 under the hook's fail-open policy. Diagnostics excluded distinctive credential and prompt sentinels. Private evidence: `runtime-evidence/installed-safety-smoke/result.json`.

These checks establish snapshot payload parity and installed hook/worker behavior for the tested delayed-completion case. They do not substitute for the conditionally authorized fresh candidate model runs or replay against the final committed revision.

### Exact four-turn rollout replay

The captured exec and TUI rollouts were replayed without model calls in separate baseline and candidate Python processes. Each process used a private `HOME`, `CODEX_HOME`, and state directory. Both variants exported to the separate Phoenix project `codex-exact-replay`, so project fields were equal without normalization.

The baseline process used the original installed pinned-main notify handler. The candidate process used a copied source snapshot, persisted a real SessionEnd hint, then called `reconcile_pending(..., timeout_seconds=0)` twice. Automatic worker spawning was disabled only in this replay driver to control the single-pass check. Transport used real `send_span` in both processes while retaining complete payload copies.

Candidate source SHA-256:

- `lifecycle.py`: `18f5549fb1c838dedb6736c2f40af1d68d0584a33868650f920f57b7b5ee9d95`.
- `handlers.py`: `debed42e252d7aa4855ca4865deab28caadb9bd771abb61542391e3c8f1edba6`.

For all four recorded turns, full OTLP payloads matched after graph-preserving mapping of random trace/span IDs and irrelevant attribute/span ordering. Counts, parent relationships, timing, status, all content, model, token/cache usage, privacy fields, and project/resource fields were not removed or changed for comparison. Each candidate session sent only two payloads despite the second reconciliation pass.

Independent Phoenix queries also matched the complete baseline and candidate span graphs: four spans per exec session and four per TUI session, per variant. The comparison included backend span kinds, status, times, full attributes, usage, and parent relationships. Private evidence is under `runtime-evidence/exact-replay/`, including raw payloads, canonical payloads, empty difference files, full Phoenix graphs, and both comparison summaries.

This establishes replay parity for the captured cases at the recorded candidate snapshot. It does not exercise installed candidate hook dispatch, background worker startup, new live candidate events, or the remaining runtime cases.

## Pending acceptance evidence

- Real macOS MDM and Desktop Computer Use behavior was not exercised.
- Normal interactive approval followed by approved hook dispatch, and managed hook policy, were not proved. Candidate model runs used the vetted bypass.
- Arize AX deduplication and universal exactly-once remote delivery were not tested.
- Live hosted search used current Luna custom-exec nesting. The standalone legacy `web_search_call` branch has fixture coverage only. Image evidence covers pinned-main text retention for one controlled image.

These limits require explicit user acceptance or separate authorized platform verification.
