# Arize Coding Harness Tracing

> **Important: certificate security update.** Existing installations should update to the latest coding-harness-tracing package. On macOS and Linux the updater moves an old `~/.arize/harness/venv` install to a `uv tool` install; on Windows it updates to pip 26.2.2 and certifi 2026.10.23 (install Python 3.11 or later first). Run the updater:
>
> macOS and Linux:
> ```bash
> curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- update
> ```
>
> Windows Command Prompt:
> ```bat
> curl.exe -fsSLo "%TEMP%\arize-install.bat" https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.bat
> call "%TEMP%\arize-install.bat" update
> ```
>
> The updater replaces an older managed Python environment. See the [Python certificate incident notice](https://discuss.python.org/t/information-for-python-users-regarding-emudhra-emsign-ca-certificate-security-incident/109576) for details.
>
> On Windows, the secured pip bootstrap connects directly to `files.pythonhosted.org` with pip configuration disabled. Environments that depend on pip configuration for a private certificate authority or proxy should use the documented `--wheel-dir` offline installation path.

Trace AI coding sessions to [Arize AX](https://arize.com) or [Phoenix](https://github.com/Arize-ai/phoenix) with [OpenInference](https://github.com/Arize-ai/openinference) spans. Each harness integration emits spans for prompts, tool calls, model responses, and session lifecycle events.

Claude Code tracing reconstructs each turn as an `AGENT` span containing per-response `LLM` spans, correlated `TOOL` spans, and a foreground subagent `AGENT` subtree when available. See [Claude Code trace structure and current limitations](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/claude_code/README.md#trace-structure) for details.

## Quick Start

You need the harness you want to trace. On macOS and Linux the installer runs `uv tool install coding-harness-tracing`, installing uv first if it's missing; uv brings its own Python if needed. Windows needs Python 3.11+. The commands below are the three most common installs on macOS and Linux. Each one downloads the installer, asks where to send spans (Phoenix or [Arize AX](https://arize.com)), then writes credentials to `~/.arize/harness/config.json`. For Windows commands and the rest of the supported harnesses, see [Supported Harnesses](#supported-harnesses).

### Claude Code

```bash
curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- claude
```

The installer registers hooks in `~/.claude/settings.json`. Start a session with `claude`, or `claude -p "hello"`. Spans for that session show up in the project you chose.

To install from the Claude marketplace instead:

```bash
claude plugin marketplace add Arize-ai/coding-harness-tracing
claude plugin install claude-code-tracing@coding-harness-tracing
```

That path skips the wizard, so set backend credentials in `~/.claude/settings.json`. See [Claude Code marketplace](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/claude_code/README.md#claude-code-marketplace).

### Codex

```bash
curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- codex
```

The installer registers hooks in `~/.codex/config.toml`. Codex will not run them until you trust them once: start `codex`, run `/hooks`, and approve the `arize-harness hook codex` entries. Then run a session, for example:

```bash
codex exec "explain what this file does" path/to/file.py
```

### Cursor

```bash
curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- cursor
```

The installer registers hooks in `~/.cursor/hooks.json`, which applies to the Cursor IDE and the Cursor CLI for your user. Use either as usual; agent activity produces spans in the project you chose.

Cursor 2.5+ can install from the marketplace instead. In a Cursor agent chat, run:

```text
/add-plugin Arize-ai/coding-harness-tracing
```

The plugin skips the wizard. Run the bundled `manage-cursor-tracing` skill once to write credentials. See [Cursor plugin install](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/cursor/README.md#plugin-install).

## Supported Harnesses

| Harness Integration | Install command | Name |
|---------------------|-----------------|------|
| [Claude Code CLI / Agent SDK](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/claude_code/README.md) | [macOS / Linux](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/claude_code/README.md#macos--linux) · [Windows](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/claude_code/README.md#windows-powershell) | `claude` |
| [Claude Code CLI / Agent SDK](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/claude_code/README.md) | [Claude Plugin](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/claude_code/README.md#claude-code-marketplace) | `claude-code-tracing` |
| [OpenAI Codex CLI](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/codex/README.md) | [macOS / Linux](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/codex/README.md#macos--linux) · [Windows](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/codex/README.md#windows-powershell) | `codex` |
| [Cursor IDE / CLI](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/cursor/README.md) | [macOS / Linux](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/cursor/README.md#macos--linux) · [Windows](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/cursor/README.md#windows-powershell) | `cursor` |
| [Cursor IDE / CLI](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/cursor/README.md) | [Cursor Plugin](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/cursor/README.md#plugin-install) | `cursor-tracing` |
| [Devin](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/devin/README.md) | [macOS / Linux](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/devin/README.md#macos--linux) · [Windows](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/devin/README.md#windows-powershell) | `devin` |
| [GitHub Copilot (VS Code + CLI)](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/copilot/README.md) | [macOS / Linux](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/copilot/README.md#macos--linux) · [Windows](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/copilot/README.md#windows-powershell) | `copilot` |
| [Gemini CLI](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/gemini/README.md) | [macOS / Linux](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/gemini/README.md#macos--linux) · [Windows](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/gemini/README.md#windows-powershell) | `gemini` |
| [Kiro CLI](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/kiro/README.md) | [macOS / Linux](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/kiro/README.md#macos--linux) · [Windows](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/kiro/README.md#windows-powershell) | `kiro` |
| [Google Antigravity CLI / IDE](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/antigravity/README.md) | [macOS / Linux](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/antigravity/README.md#macos--linux) · [Windows](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/antigravity/README.md#windows-powershell) | `antigravity` |
| [Opencode CLI](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/opencode/README.md) | [macOS / Linux](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/opencode/README.md#macos--linux) · [Windows](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/opencode/README.md#windows-powershell) | `opencode` |
| [Oh My Pi (omp)](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/omp/README.md) | [macOS / Linux](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/omp/README.md#macos--linux) · [Windows](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/omp/README.md#windows-powershell) | `omp` |

> **Each install link opens the ready-to-paste command for your OS — copy it and run it in a terminal**

> Installing Claude Code tracing via the Claude marketplace? See [Claude Code Tracing](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/claude_code/README.md#claude-code-marketplace) for the marketplace-specific flow — backend credentials must be set directly in `~/.claude/settings.json` since the install wizard is skipped.

> Installing Cursor tracing via the Cursor marketplace? The `cursor-tracing` plugin registers all hook events automatically; run the bundled `manage-cursor-tracing` skill once after install to write backend credentials to `~/.arize/harness/config.json`. See [Cursor IDE Tracing](https://github.com/Arize-ai/coding-harness-tracing/blob/main/tracing/cursor/README.md#plugin-install) for the full flow.

### Setup walkthrough

The installer involves a brief interactive setup. The steps below run in order. To skip all of them, see [Non-interactive install](#non-interactive-install).

#### 1. Backend selection

Choose where spans should be sent:

- **1) Phoenix** — your own Phoenix instance.
- **2) Arize AX** — the hosted Arize platform.

#### 2. Credentials

Prompts depend on the backend:

- **Phoenix:**
    - endpoint (defaults to `http://localhost:6006`)
    - optional API key (leave blank for no auth)
- **Arize AX:**
    - [Arize API key](https://arize.com/docs/ax/security-and-settings/api-keys)
    - Space ID (found in Arize settings tab along with api keys)
    - OTLP endpoint (defaults to `otlp.arize.com:443` — only override for hosted/dedicated instances).

If you've already configured another harness against the same backend, the installer offers a **copy-from** menu so you can reuse those credentials instead of re-entering them.

#### 3. User ID (optional)

A free-form identifier attached to every span as `user.id`. Useful when multiple teammates share the same backend. Leave blank to skip. If the entered ID is blank or is not an email address, Arize AX also checks `ARIZE_USER_ID` when choosing the project default.

#### 4. Project name

The project that groups spans for this harness. Arize AX defaults to `<harness>/<email>`, using the first email address found in this order:

1. The user ID entered during installation.
2. `ARIZE_USER_ID`.
3. The saved `harnesses.<harness>.user_id`.
4. The saved top-level `user_id`.
5. `git user.email`.

Values that are not email addresses are skipped. If no email is found, the default is the harness name and the installer prints commands that set an email. Phoenix defaults to the harness name. Selecting an email for the project does not change the saved user ID.

Press Enter to accept the default or type another project name. A saved `harnesses.<harness>.project_name`, then a top-level `project_name` in `config.json`, beats the generated default, so reinstalling keeps the saved project. The installer ignores the project variables in the environment (`ARIZE_PROJECT_NAME`, `PHOENIX_PROJECT`, `PHOENIX_PROJECT_NAME`): harness settings export them into every agent session. A typed project name wins over every default.

#### 5. Content logging

Three Y/n opt-outs that apply to **all** harnesses:

- Log user prompts?
- Log what tools were asked to do (commands, file paths, URLs)?
- Log what tools returned (file contents, command output)?

You're only asked these the first time you install a harness — subsequent installs reuse the existing `logging:` block. You can edit them later in `~/.arize/harness/config.json`.

### Non-interactive install

Pass `--non-interactive` (or `-y`) to skip every prompt above and use the resolution rules below. A missing required value is an error rather than a prompt. Use this mode from a script, from CI, or when a coding agent drives the install.

Values come from the environment.

```bash
./install.sh claude --non-interactive
```

| Variable | Default | Description |
|----------|---------|-------------|
| `ARIZE_API_KEY` + `ARIZE_SPACE_ID` | — | Arize AX credentials. Both required for the Arize backend. |
| `PHOENIX_ENDPOINT`, `PHOENIX_API_KEY` | `http://localhost:6006` | Phoenix endpoint and optional API key. |
| `ARIZE_BACKEND` | inferred | `arize` or `phoenix`. Inferred when unset: a space ID means Arize AX, a Phoenix endpoint means Phoenix. When both are present, or an Arize key appears with only a Phoenix endpoint, the install stops and asks you to set this rather than guess — guessing would discard one backend's credentials. |
| `ARIZE_USER_ID` | — | Optional `user.id` on every span. Also an email source for the Arize AX project default when the entered install user ID is blank or is not an email address. |
| `ARIZE_OTLP_ENDPOINT` | `otlp.arize.com:443` | Override for hosted/dedicated Arize instances. |
| `ARIZE_LOG_PROMPTS` | `false` | Set `true` to capture prompt text. |
| `ARIZE_LOG_TOOL_DETAILS` | `false` | Set `true` to capture tool commands, file paths and URLs. |
| `ARIZE_LOG_TOOL_CONTENT` | `false` | Set `true` to capture tool output. |
| `ARIZE_LOG_SKILL_DETAILS` | `false` | Set `true` to capture skill arguments, output (including a loaded SKILL.md body), descriptions and error messages. |
| `ARIZE_LOG_SKILL_NAMES` | `false` | Set `true` to send the skill name in `skill.name` and the span's input. When `false`, `skill.name` and the name in the input and descriptions read `<redacted (N chars)>`; output text that mentions it is covered only by `ARIZE_LOG_SKILL_DETAILS`. |
| `ARIZE_WHEEL_DIR` | — | Install from local wheels in this directory, with no network and no remote code execution. Same as `--wheel-dir`. Supported by `install.sh` and `install.bat` alike; `install.sh` needs uv and Python 3.11+ already on the machine for it. |
| `ARIZE_KIRO_AGENT` | `arize-traced` | Kiro only — which agent to install hooks into. |
| `ARIZE_KIRO_SET_DEFAULT` | `false` | Kiro only — also make that agent Kiro's default. |

Content logging is **off by default here**, unlike the interactive wizard where each question except skill details defaults to yes. A `[Y/n]` default is a person declining to change an answer they were shown; the same default unattended would capture prompts, commands and file contents that nobody agreed to — and `update` runs non-interactively whenever there is no terminal. Set the `ARIZE_LOG_*` variables you want to `true`.

Skill spans follow only `ARIZE_LOG_SKILL_DETAILS` and `ARIZE_LOG_SKILL_NAMES`, including Claude Code permission spans for the `Skill` tool; the tool flags no longer apply to them, and tools a skill calls are ordinary tool spans under the tool flags. Skill spans are identified for Claude Code, OpenCode and Gemini (`activate_skill`) only; in other harnesses, skill calls are ordinary tool spans under the tool flags.

The API key is never echoed. The installer reports only that it found one and where it came from. Resolved settings include their source, such as `$VAR`, `saved project`, or `default`, so a wrong-credentials install is diagnosable:

```
[arize] Backend: Arize AX at otlp.arize.com:443 (from default)
[arize]   space ID: my-space (from $ARIZE_SPACE_ID)
[arize]   API key: found (from $ARIZE_API_KEY)
[arize] Project name: codex/dev@example.com (from default)
```

An API key on its own is rejected as ambiguous, since both backends use one.

**Re-running setup over a saved harness replaces its backend.** A non-interactive `arize-harness setup <harness>` for a harness that is already configured rewrites its `target`, `endpoint`, `api_key` and `space_id` from the environment, so re-running it rotates keys. Nothing is inferred on this path:

- `ARIZE_BACKEND` (or `--backend`) is required.
- Phoenix needs `PHOENIX_ENDPOINT`. `PHOENIX_API_KEY` is optional, with a warning when it is unset.
- Arize AX needs `ARIZE_API_KEY` and `ARIZE_SPACE_ID`. `ARIZE_OTLP_ENDPOINT` defaults to `otlp.arize.com:443`, with a warning.
- `ARIZE_USER_ID`, when set, replaces the saved user ID. When it is unset, the saved one is kept.
- Logging settings and the project name are kept; see [Project name](#4-project-name).

If a required value is missing, setup exits non-zero and changes nothing. Interactive setup keeps the saved backend, as before.

### Updating

`install.sh update` (`curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- update`) upgrades the `uv tool` install and re-registers every harness already in `config.json`. Re-registering runs each harness's setup, so in a terminal it still asks for each project name, exactly as before.

An old `~/.arize/harness/venv` install is moved over by `install.sh update` or any `install.sh <harness>`: every configured harness, and each Kiro agent with hooks on the venv, is set up from the `uv tool` install first, and only then are the venv and old source files removed. `config.json`, `state/`, `logs/`, `manifest.json` and `claude_plugin/` stay. If the old tree contains skills, `tracing/` also stays so links in other projects keep working. If any setup fails, the old install is left as it was. If a hook file still runs the venv after that, the venv is kept and the file is named.

Migration also keeps the old install and exits with an error if it cannot inspect a registration file or directory. Fix its permissions or format, then retry the update.

`--with-skills` copies a harness's skills to `.agents/skills/` in the current directory. When setup runs again for that harness, it refreshes skills previously installed there even without the flag, including replacing old links with copies. Skills belonging to other projects remain in place.

`install.sh` doesn't save a copy of itself, and moving an old install over removes the old tree's `~/.arize/harness/install.sh`. Afterwards, use `arize-harness status` and `arize-harness uninstall`, and the curl command for `update`. `install.sh` refuses to touch an `arize-harness` installed another way, such as with pipx, as a binary, or system-wide.

Full uninstall stops if the old venv is still present: Copilot hooks in other repositories, or other old hooks, may still use it. Run `arize-harness uninstall copilot` in each repository where Copilot tracing was installed, and remove any other hooks that still use the old venv. Once those hooks are cleaned up, run `arize-harness uninstall --all --confirm-legacy-hooks-cleaned`, or add `--confirm-legacy-hooks-cleaned` to `install.sh uninstall`. The confirmation is needed even if Copilot is no longer listed in the shared config, because the installer does not track every repository.

With no terminal to answer on — CI, a cron job, a script — it takes the stored values instead of failing. Credentials aren't re-read on that path, even though a non-interactive `setup` replaces them; only the project name is confirmed, and it keeps whatever is in `config.json`.

`arize-harness update` changes nothing: it prints the command that updates the install it runs from (`uv tool upgrade coding-harness-tracing`, `pipx upgrade coding-harness-tracing`, `install.bat update`, re-running `install.sh`, or downloading a new binary) and exits non-zero. Hooks run the command link, so no re-setup is needed after an upgrade.

### System-wide install (macOS, Linux)

An admin can install once per machine, as root, into folders every user can read. Each user then runs `arize-harness setup <harness>`. Their hooks run the shared `arize-harness`, and their config and logs go in their own `~/.arize/harness`. Nothing is installed in their home folder.

Point all three uv folders outside any home folder. If `UV_PYTHON_INSTALL_DIR` is not set, uv leaves the Python in root's home, which other users can't read.

```bash
sudo sh -c 'umask 022 && \
  UV_TOOL_DIR=/opt/arize/tools \
  UV_TOOL_BIN_DIR=/usr/local/bin \
  UV_PYTHON_INSTALL_DIR=/opt/arize/python \
  UV_PYTHON_PREFERENCE=only-managed \
  UV_COMPILE_BYTECODE=1 \
  uv tool install --python 3.12 coding-harness-tracing'
```

| Variable / flag | Why |
|-----------------|-----|
| `UV_TOOL_DIR` | The tool's environment, e.g. `/opt/arize/tools`. |
| `UV_TOOL_BIN_DIR` | The `arize-harness` link, on every user's `PATH`, e.g. `/usr/local/bin`. |
| `UV_PYTHON_INSTALL_DIR` | uv's Python, e.g. `/opt/arize/python`, instead of root's home. |
| `--python 3.12` or `UV_PYTHON_PREFERENCE=only-managed` | Use a uv-managed Python 3.11+, not an older system one. |
| `UV_COMPILE_BYTECODE=1` | Compile bytecode at install time. Users can't write `__pycache__` in root-owned folders, so without it every hook run recompiles. |
| `umask 022` | Leave the installed files readable by every user. |

Each user then runs, for example:

```bash
arize-harness setup claude
```

`status` and `uninstall` act on that user's own files only. `uninstall --all` removes that user's hooks and `~/.arize/harness`. It leaves the system install and other users' files alone. With a [system config](#system-config-macos), it keeps the user's personal `config.json`.

`arize-harness update` on a system install changes nothing. It prints the upgrade command with the install's own folders filled in, and exits non-zero. For the install above, the command is:

```bash
sudo sh -c 'umask 022 && UV_TOOL_DIR=/opt/arize/tools UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON_INSTALL_DIR=/opt/arize/python UV_COMPILE_BYTECODE=1 uv tool upgrade coding-harness-tracing'
```

Windows has no system-wide install.

### System config (macOS)

On macOS, root can write one config for the machine instead of each user running the setup prompts. It lives at `/Library/Application Support/Arize/harness/config.json`, owned by `root:wheel` with mode `0644`. All local accounts can read it, including its export credential; only root can write it. It has the same shape as `~/.arize/harness/config.json`. Top-level `target`, `endpoint`, `api_key`, `space_id` and `project_name` apply to every harness, and a `harnesses.<harness>` entry overrides them for that harness:

```json
{
  "target": "arize",
  "endpoint": "otlp.arize.com:443",
  "api_key": "...",
  "space_id": "...",
  "user_id": "dev@example.com",
  "logging": {"prompts": false, "tool_details": false, "tool_content": false, "skill_details": false, "skill_names": false},
  "harnesses": {"claude-code": {"project_name": "claude-code/dev@example.com"}}
}
```

**Hooks read one file.** The system config takes priority over
`~/.arize/harness/config.json`. Personal config is preserved and ignored while
system config exists. Environment variables keep their existing overrides.
Per-harness settings override global defaults inside the selected file.

Root writes system config; the user registers hooks against it:

```bash
sudo env ARIZE_BACKEND=arize ARIZE_API_KEY=... ARIZE_SPACE_ID=... ARIZE_USER_ID=dev@example.com \
  arize-harness setup -y --scope system --harnesses claude-code cursor
arize-harness setup --scope system --sync -y
```

| Command | Run as | Effect |
|---------|--------|--------|
| `setup [<harness>] --scope system` | root | Writes system settings and the optional harness's project. Registers no hooks. |
| `setup --scope system --harnesses <names...>` | root | Replaces the complete managed harness list in one config write. |
| `setup --scope system --sync -y` | user | Registers or repairs enabled hooks, removes disabled managed hooks, and records retryable results. |
| `setup <harness>` | user | Uses system configuration when present; otherwise configures the personal installation. |
| `uninstall --scope system` | root | Removes the system config. |
| `uninstall <harness>` or `--all`, with `--scope system` | user | Removes hooks and runtime files while preserving personal config. |

`status` identifies the active config and reports per-user managed setup state.
Each user can turn off tracing for the managed harnesses with `disable-tracing`; see [Toggling tracing](#toggling-tracing).
For automatic GUI login setup with MDM, see the
[macOS deployment guide](scripts/mdm/macos/README.md).

### Checking what's installed

`status` reports which harnesses are configured and whether their hooks are actually wired into the harness's own settings file — the two things that have to both be true for traces to appear.

```bash
arize-harness status
arize-harness status --json    # machine-readable
```

`--json` is the one to use from a script or a coding agent — you can gate on the exit code without parsing output:

| Exit | Meaning |
|------|---------|
| `0` | every configured harness is wired up |
| `1` | nothing configured |
| `2` | configured, but at least one harness's hooks are missing; or the config can't be read, or managed setup failed |

The JSON payload carries the same verdict as `"healthy"`, plus `"unregistered"` listing any harness whose hooks are missing. It contains no secrets — an API key appears only as `"api_key_present": true` — so it is safe to paste into a bug report.

```
Harnesses:
  claude-code
    project:  claude-code
    backend:  arize → otlp.arize.com:443
    space:    my-space
    API key:  present
    hooks:    registered (/Users/me/.claude/settings.json)
```

`hooks: NOT registered` means credentials are saved but the harness was never wired up (or something removed the hooks), or the `arize-harness` its hooks run no longer exists (`missing:` names it) — re-run the install for that harness.

### Running a hook by hand

`arize-harness hook` runs the same handler as the matching `arize-hook-*` command. Every hook entry setup writes runs `'<path>' hook <harness> [<event>]`, where `<path>` is the `arize-harness` that ran setup: the `uv tool` or `pipx` command link (`~/.local/bin/arize-harness`), or the binary. Re-running `arize-harness setup <harness>` replaces the entries older installs wrote (the `~/.arize/harness/venv` `arize-hook-*` commands) and leaves your own hooks alone.

```bash
arize-harness hook --list                  # every harness and event it accepts
arize-harness hook claude pre-tool-use     # one handler per event: name the event
arize-harness hook cursor                  # one handler for every event: no event argument
```

Claude Code, Codex, Copilot, Gemini, and Antigravity take an event name. Cursor, Kiro, OpenCode, OMP, and Devin take none, and any further arguments go to the handler. Event data is passed the way the harness passes it to the hook: as JSON on stdin, except Codex, which takes it as the last argument (`arize-harness hook codex notify '<json>'`).

A mistyped harness or event exits 0, so it never blocks the harness, and is written to the log described under `ARIZE_LOG_FILE` below.

### Toggling tracing

Use `arize-harness disable-tracing claude-code` to turn off tracing for Claude Code.
Run `arize-harness enable-tracing claude-code` to resume tracing. Use `--all` in place of the harness name to change all tracing integrations installed for your user.

**MDM and system-scope installs.** Users can turn off tracing that an administrator deployed. The switch is a per-user file, `~/.arize/harness/settings/<harness>.json`, so `disable-tracing` needs no root access and changes nothing in the administrator's system config. It applies to that user only. `setup --scope system --sync` and MDM re-runs keep an existing `ARIZE_TRACE_ENABLED` value, so a user's choice survives later syncs. Administrators can't turn tracing back on for a user who has disabled it. The command doesn't tell the administrator. `status` shows `tracing: off (file: …)` for that user.

Each harness reads its tracing switch from its own settings file, `~/.arize/harness/settings/<harness>.json`, where `<harness>` is the name `arize-harness status` lists (`claude-code`, `codex`, `cursor`, …). Every file has the same format:

```json
{"env": {"ARIZE_TRACE_ENABLED": "false"}}
```

Hooks read the file on every call, so manual edits can take effect in running sessions. The CLI also marks a cutoff for exports after a tracing change so hooks can omit older spans when tracing resumes. Spans already in transmission can still arrive.
After a CLI tracing change, Codex needs a rollout record with a reliable start time to determine whether a turn falls after the cutoff.

Precedence, highest first:

1. `ARIZE_TRACE_ENABLED` in `<harness>.json`
2. The `ARIZE_TRACE_ENABLED` environment variable (only while the file doesn't set it)
3. On

If the file exists but can't be read or parsed, or an `env` value isn't a string, tracing is off for that harness.

For every harness except Claude Code and Codex, the first hook run, setup or install creates a missing `<harness>.json` with `ARIZE_TRACE_ENABLED` copied from the environment that process sees, or `"true"`. From then on the file is the source of truth: change it there to switch tracing. Setup and install never overwrite an existing value. Hooks only see the environment of the app that launched them, so a variable exported in a terminal doesn't reach an app opened from the Dock.

**Claude Code and Codex.** The `env` block holds every Arize env var for their hooks, not just the toggle, and overrides the shell environment. For Claude Code it also overrides Arize env vars in any `.claude/settings*.json`, so set them in `claude-code.json`.

Earlier releases kept these values in `~/.claude/settings.json` (`env`) and `~/.codex/arize-env.sh`. They move to `claude-code.json` and `codex.json` like this:

- Setup, or the first hook run after an upgrade, copies the Arize keys into the new file.
- A hook run then removes `arize-env.sh`, keeping any lines it didn't move. Setup removes the copied keys from `settings.json`, since Claude Code may be writing that file during a session. The leftovers have no effect.
- If the copy fails, nothing is removed and the old file is still read.
- `arize-harness status` reads the old file until the new one exists, and never moves anything.

Re-running setup or MDM sync keeps an existing `ARIZE_TRACE_ENABLED` value. It refuses to overwrite a settings file it can't read. For Codex, it sets `ARIZE_USER_ID` to the configured user ID, or removes it when none is set.

`arize-harness status` shows each harness's value and where it came from:

```text
tracing:  off (file: ~/.arize/harness/settings/codex.json)
tracing:  off (file: ~/.codex/arize-env.sh)
tracing:  on (env: ARIZE_TRACE_ENABLED)
tracing:  on (default)
tracing:  unknown, could not read settings (~/.arize/harness/settings/gemini.json)
```

### Environment variables

Most settings live in `.arize/harness/config.json`, but a small set of env vars affect runtime behavior on every harness. The installers wire most of these for you; set them yourself when you want to override behavior for a single session or debug locally.

| Variable | Default | Description |
|----------|---------|-------------|
| `ARIZE_TRACE_ENABLED` | `true` | Fallback when a harness's settings file doesn't set it. See [Toggling tracing](#toggling-tracing). |
| `ARIZE_VERBOSE` | `false` | Enables `[arize] ...` log lines in `~/.arize/harness/logs/<harness>.log`. Errors are always logged; verbose adds routine activity (hook fires, span emits, state transitions). |
| `ARIZE_DRY_RUN` | `false` | Build spans but skip the backend send. Useful for confirming hook wiring without writing data. |
| `ARIZE_USER_ID` | — | Attached to every span as `user.id`. Mirrors the `user_id` field in `config.json`; env wins if both are set. |
| `ARIZE_PROJECT_NAME` | per-harness | Overrides `harnesses.<name>.project_name` from `config.json` for a single session. **Arize backend only** — ignored on the Phoenix backend (use `PHOENIX_PROJECT` there). |
| `ARIZE_LOG_FILE` | per-harness | Path the harness writes its log to. Adapters default to `~/.arize/harness/logs/<harness>.log`. When this is unset, an `arize-harness` error that names no known harness is logged to `~/.arize/harness/logs/arize-harness.log`. |
| `ARIZE_TRACE_DEBUG` | `false` | Dump raw hook payloads as JSON under `~/.arize/harness/state/<harness>/debug/`. Codex hooks use this for span-tree inspection. |
| `OTEL_RESOURCE_ATTRIBUTES` | — | Standard OTel attribute string (`team=payments,environment=prod`) added to every span. Overrides `config.json` `attributes`/`harnesses.<name>.attributes` on key collision; set per-harness by placing it in that harness's settings env block. |

**Backend overrides** (set if you want env to take priority over `config.json` for a single run):

| Variable | Description |
|----------|-------------|
| `ARIZE_API_KEY`, `ARIZE_SPACE_ID`, `ARIZE_OTLP_ENDPOINT` | Arize AX credentials and endpoint. |
| `PHOENIX_ENDPOINT`, `PHOENIX_API_KEY` | Phoenix endpoint and (optional) API key. |
| `PHOENIX_PROJECT`, `PHOENIX_PROJECT_NAME` | Project override on the **Phoenix backend** (mirrors `ARIZE_PROJECT_NAME` for Arize). `PHOENIX_PROJECT` wins if both are set; both override `harnesses.<name>.project_name`. |

> Claude Code and Codex hooks also read env vars from the `env` block of `~/.arize/harness/settings/<harness>.json`, which overrides the shell environment.

## Links

- [Arize AX](https://arize.com)
- [Phoenix](https://github.com/Arize-ai/phoenix)
- [OpenInference](https://github.com/Arize-ai/openinference)

## Contributing

Contributions are welcome — see [CONTRIBUTING.md](https://github.com/Arize-ai/coding-harness-tracing/blob/main/CONTRIBUTING.md) for development setup, the contribution process, and the CLA

## License

[Apache 2.0](https://github.com/Arize-ai/coding-harness-tracing/blob/main/LICENSE)
