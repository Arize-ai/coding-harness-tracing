#!/bin/bash
# Arize Coding Harness Tracing installer.
#
# Installs the coding-harness-tracing package as a uv tool, then runs
# `arize-harness setup`. Moves an old venv install over to the uv tool install.
#
# Usage:
#   curl -sSL .../install.sh | bash -s -- claude [--with-skills] [--version X] [-y]
#   install.sh status [--json] | update | uninstall [<harness>]

set -euo pipefail

PACKAGE="coding-harness-tracing"
REPO_GIT_URL="https://github.com/Arize-ai/coding-harness-tracing.git"
UPDATE_CMD="curl -sSL https://raw.githubusercontent.com/Arize-ai/coding-harness-tracing/main/install.sh | bash -s -- update"
INSTALL_DIR="${HOME}/.arize/harness"
VENV_DIR="${INSTALL_DIR}/venv"
INSTALL_VERSION="${ARIZE_INSTALL_VERSION:-}"
INSTALL_BRANCH="${ARIZE_INSTALL_BRANCH:-}"
# When set, install from local wheels in this directory, with no network.
WHEEL_DIR="${ARIZE_WHEEL_DIR:-}"
# Set only by tests: a local uv-<target>.tar.gz in place of the release download.
UV_SOURCE="${ARIZE_UV_SOURCE:-}"

UV_VERSION="0.13.5"
# Where a uv this script installs goes, the same place uv's own installer uses.
UV_INSTALL_BIN="${XDG_BIN_HOME:-$HOME/.local/bin}"

# Top-level names of the repo checkout old installs extracted into INSTALL_DIR.
OLD_TREE_NAMES=(
    .agents .claude .claude-plugin .cursor .cursor-plugin .git .githooks .github .gitignore
    .goreleaser.yml .pre-commit-config.yaml CLA.md CODE_OF_CONDUCT.md CONTRIBUTING.md
    DEVELOPMENT.md LICENSE README.md benchmark build claude-code-tracing claude_code_tracing cmd
    codecov.yml codex-tracing codex_tracing copilot_tracing core cursor-tracing cursor_tracing docs
    install-ax-trace.ps1 install-ax-trace.sh install.bat install.sh marketplace.json plugins
    pyproject.toml scripts signatures skills-lock.json tests tracing uv.lock vscode-extension
    venv venv.previous
)

# -- Terminal helpers --------------------------------------------------------
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; BOLD='\033[1m'; NC='\033[0m'
[[ -n "${NO_COLOR:-}" ]] || [[ ! -t 1 ]] && { RED=""; GREEN=""; YELLOW=""; BLUE=""; BOLD=""; NC=""; }

info()   { echo -e "${GREEN}[arize]${NC} $*"; }
warn()   { echo -e "${YELLOW}[arize]${NC} $*"; }
err()    { echo -e "${RED}[arize]${NC} $*" >&2; }
header() { echo -e "\n${BOLD}${BLUE}$*${NC}\n"; }
command_exists() { command -v "$1" &>/dev/null; }
usage_error() { err "$*"; exit 2; }

WORK=""
trap '[[ -z "$WORK" ]] || rm -rf "$WORK"' EXIT

# TTY input for curl|bash scenarios
_tty_in=""
if [[ -t 0 ]]; then _tty_in="/dev/stdin"
elif (exec 3< /dev/tty) 2>/dev/null; then exec 3<&-; _tty_in="/dev/tty"; fi

# Under `curl | bash` stdin is the script, so setup reads the terminal, or nothing.
run_with_tty() {
    if [[ -n "$_tty_in" ]]; then
        "$@" < "$_tty_in"
    else
        "$@" < /dev/null
    fi
}

# Downloads never use a CA bundle named by the environment
# (an old install's sitecustomize.py pointed these at the pre-distrust bundle).
without_ca_overrides() { env -u SSL_CERT_FILE -u REQUESTS_CA_BUNDLE -u CURL_CA_BUNDLE -u PIP_CERT -u GIT_SSL_CAINFO "$@"; }

# -- Python discovery (--wheel-dir only: uv can't download a Python offline) --
find_python() {
    local candidates=(python3 python /usr/bin/python3 /usr/local/bin/python3 "$HOME/.local/bin/python3")
    [[ -d "$HOME/.pyenv/shims" ]] && candidates+=("$HOME/.pyenv/shims/python3")
    [[ -x "/opt/homebrew/bin/python3" ]] && candidates+=("/opt/homebrew/bin/python3")
    local p resolved
    for p in "${candidates[@]}"; do
        if [[ "$p" == /* ]]; then resolved="$p"
        else resolved=$(command -v "$p" 2>/dev/null || true); fi
        [[ -z "$resolved" || ! -f "$resolved" ]] && continue
        "$resolved" -c "import sys; assert sys.version_info >= (3, 11)" 2>/dev/null && { echo "$resolved"; return 0; }
    done
    return 1
}

# -- uv ------------------------------------------------------------------------
UV=""

# Sets UV to a uv already on this machine.
find_uv() {
    local c
    c=$(command -v uv 2>/dev/null) && [[ -x "$c" ]] && { UV="$c"; return 0; }
    [[ -x "${UV_INSTALL_BIN}/uv" ]] && { UV="${UV_INSTALL_BIN}/uv"; return 0; }
    return 1
}

# Prints "<target> <sha256>" for this platform's uv release archive.
uv_release() {
    local os arch libc=gnu
    os=$(uname -s); arch=$(uname -m)
    case "$os/$arch" in
        Darwin/arm64)  echo "aarch64-apple-darwin 743f85035a1996ecb350659e01cd9faea9709829be09b1b4b03c73eaf3c9cd73" ;;
        Darwin/x86_64) echo "x86_64-apple-darwin b0f52b0e3945b4107d89024ea38e625683011fbfc05a0d98f9fa2d6dcee28c66" ;;
        Linux/*)
            compgen -G "/lib/ld-musl-*" >/dev/null && libc=musl
            case "$arch/$libc" in
                x86_64/gnu)          echo "x86_64-unknown-linux-gnu f68d291c75783122dad58ab77def0e13f3233f358731db5d6d7e8715603b928f" ;;
                aarch64/gnu|arm64/gnu) echo "aarch64-unknown-linux-gnu 4bb69cf95ed13f23713bb7bc09f241896ea0c75b7c557e615a20604b82f9c403" ;;
                x86_64/musl)         echo "x86_64-unknown-linux-musl 57ef9d9ccb01fb1bd998df995b0dd221b52f7d7841fbea93f2d4463bf61fb7a9" ;;
                aarch64/musl|arm64/musl) echo "aarch64-unknown-linux-musl 7906c79adb21c81abd559841ba76bb1d9af9d791acac7a041b2972e03ae16538" ;;
                *) return 1 ;;
            esac
            ;;
        *) return 1 ;;
    esac
}

sha256_of() {
    if command_exists sha256sum; then sha256sum "$1" | awk '{print $1}'
    elif command_exists shasum; then shasum -a 256 "$1" | awk '{print $1}'
    else return 1; fi
}

download() {
    if command_exists curl; then without_ca_overrides curl -fsSL --retry 3 -o "$2" "$1"
    elif command_exists wget; then without_ca_overrides wget -qO "$2" "$1"
    else err "Neither curl nor wget found; cannot download uv"; return 1; fi
}

# Downloads the pinned uv, checks it, and only then installs it to UV_INSTALL_BIN.
install_pinned_uv() {
    local release target sha archive staged
    release=$(uv_release) || { err "No uv build for $(uname -s) $(uname -m). Install uv yourself: https://docs.astral.sh/uv/"; exit 1; }
    target=${release% *}; sha=${release#* }
    WORK=$(mktemp -d "${TMPDIR:-/tmp}/arize-uv.XXXXXX")
    archive="$WORK/uv.tar.gz"
    if [[ -n "$UV_SOURCE" ]]; then
        cp "$UV_SOURCE" "$archive" || { err "Cannot read $UV_SOURCE"; exit 1; }
    else
        info "Downloading uv ${UV_VERSION}..."
        download "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-${target}.tar.gz" "$archive" \
            || { err "Could not download uv ${UV_VERSION}"; exit 1; }
    fi
    local actual; actual=$(sha256_of "$archive") || { err "Neither sha256sum nor shasum found; cannot check uv"; exit 1; }
    [[ "$actual" == "$sha" ]] || { err "uv ${UV_VERSION} failed its checksum; nothing was installed"; exit 1; }
    mkdir "$WORK/uv" && tar -xzf "$archive" -C "$WORK/uv" || { err "Could not unpack uv"; exit 1; }
    staged=$(find "$WORK/uv" -type f -name uv | head -n 1) || true
    [[ -n "$staged" ]] && "$staged" --version >/dev/null 2>&1 || { err "The downloaded uv does not run"; exit 1; }
    mkdir -p "$UV_INSTALL_BIN"
    cp "$staged" "${UV_INSTALL_BIN}/uv.new" && chmod 0755 "${UV_INSTALL_BIN}/uv.new" \
        && mv -f "${UV_INSTALL_BIN}/uv.new" "${UV_INSTALL_BIN}/uv" || { err "Could not install uv to ${UV_INSTALL_BIN}"; exit 1; }
    UV="${UV_INSTALL_BIN}/uv"
    info "Installed uv ${UV_VERSION} at ${UV}"
}

ensure_uv() {
    find_uv && return 0
    install_pinned_uv
}

# -- Install types -------------------------------------------------------------

# uv's tool folders; uv's defaults when there is no uv to ask.
tool_dir() {
    [[ -n "$UV" ]] && "$UV" tool dir 2>/dev/null && return 0
    echo "${UV_TOOL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/uv/tools}"
}
tool_bin_dir() {
    [[ -n "$UV" ]] && "$UV" tool dir --bin 2>/dev/null && return 0
    echo "${UV_TOOL_BIN_DIR:-${XDG_BIN_HOME:-$HOME/.local/bin}}"
}

# The uv tool install's command link; hooks are registered with this path.
tool_harness() { echo "$(tool_bin_dir)/arize-harness"; }

uv_tool_installed() { [[ -f "$(tool_dir)/${PACKAGE}/uv-receipt.toml" ]]; }

venv_python() { [[ -x "${VENV_DIR}/bin/python" ]] && echo "${VENV_DIR}/bin/python"; }

old_install_present() { [[ -d "$VENV_DIR" || -f "${INSTALL_DIR}/pyproject.toml" || -d "${INSTALL_DIR}/.git" ]]; }

resolve_path() {
    local p="$1" link n=0
    while [[ -L "$p" && $n -lt 20 ]]; do
        link=$(readlink "$p")
        case "$link" in /*) p="$link" ;; *) p="$(dirname "$p")/$link" ;; esac
        n=$((n + 1))
    done
    echo "$p"
}

# Sets OTHER_PATH and OTHER_KIND for an arize-harness that is neither this
# script's uv tool install nor the old venv.
OTHER_PATH=""; OTHER_KIND=""
find_other_install() {
    OTHER_PATH=""; OTHER_KIND=""
    local venv p real prefix
    for venv in "${PIPX_HOME:-$HOME/.local/share/pipx}/venvs/${PACKAGE}" "$HOME/.local/pipx/venvs/${PACKAGE}"; do
        if [[ -f "$venv/pipx_metadata.json" ]]; then
            OTHER_PATH="$venv/bin/arize-harness"; OTHER_KIND="a pipx install"; return 0
        fi
    done
    p=$(command -v arize-harness 2>/dev/null) || return 1
    real=$(resolve_path "$p")
    [[ "$p" == "$(tool_harness)" || "$real" == "$(resolve_path "$(tool_harness)")" ]] && return 1
    case "$real" in "$VENV_DIR"/*) return 1 ;; esac
    prefix=$(cd "$(dirname "$real")/.." 2>/dev/null && pwd) || prefix=""
    OTHER_PATH="$p"
    if [[ -n "$prefix" && -f "$prefix/uv-receipt.toml" && ! -w "$prefix" ]]; then OTHER_KIND="a system-wide uv tool install"
    elif [[ -n "$prefix" && -f "$prefix/uv-receipt.toml" ]]; then OTHER_KIND="a uv tool install in another tool folder"
    elif [[ -n "$prefix" && -f "$prefix/pipx_metadata.json" ]]; then OTHER_KIND="a pipx install"
    elif [[ "$(head -c 2 "$real" 2>/dev/null)" != "#!" ]]; then OTHER_KIND="a binary install"
    else OTHER_KIND="an install made some other way"; fi
}

# -- Harness name mapping ----------------------------------------------------
#
# Accepts the CLI name and the config key; they differ only for Claude Code.
# The directory is the old venv's module path, used for its uninstall.
harness_dir() {
    case "$1" in
        claude|claude-code)  echo "tracing/claude_code" ;;
        codex)   echo "tracing/codex" ;;
        copilot) echo "tracing/copilot" ;;
        cursor)  echo "tracing/cursor" ;;
        gemini)  echo "tracing/gemini" ;;
        kiro)    echo "tracing/kiro" ;;
        antigravity) echo "tracing/antigravity" ;;
        opencode) echo "tracing/opencode" ;;
        omp)     echo "tracing/omp" ;;
        devin)   echo "tracing/devin" ;;
        *)       return 1 ;;
    esac
}

config_key() { [[ "$1" == claude ]] && echo claude-code || echo "$1"; }

# -- Install -------------------------------------------------------------------

SETUP_ARGS=()

# Installs or upgrades the uv tool, from PyPI, a git branch, or WHEEL_DIR.
uv_tool_install() {
    local spec="$PACKAGE" args=(tool install --upgrade)
    if [[ -n "$INSTALL_BRANCH" ]]; then spec="git+${REPO_GIT_URL}@${INSTALL_BRANCH}"
    elif [[ -n "$INSTALL_VERSION" ]]; then spec="${PACKAGE}==${INSTALL_VERSION}"; fi
    if [[ -n "$WHEEL_DIR" ]]; then
        args+=(--offline --no-index --find-links "$WHEEL_DIR" --python "$WHEEL_PYTHON")
        info "Installing ${spec} from ${WHEEL_DIR}..."
        UV_PYTHON_DOWNLOADS=never without_ca_overrides "$UV" "${args[@]}" "$spec" \
            || { err "Failed to install ${PACKAGE} from ${WHEEL_DIR}"; exit 1; }
    else
        info "Installing ${spec}..."
        without_ca_overrides "$UV" "${args[@]}" "$spec" || { err "Failed to install ${spec}"; exit 1; }
    fi
    AH=$(tool_harness)
    [[ -x "$AH" ]] || { err "uv installed ${PACKAGE} but ${AH} is missing"; exit 1; }
    local bin; bin=$(dirname "$AH")
    case ":$PATH:" in
        *":$bin:"*) ;;
        *) warn "${bin} is not on your PATH; add it with: export PATH=\"${bin}:\$PATH\" (or run \`${UV} tool update-shell\`)" ;;
    esac
}

# Checks every input that could stop the install, before anything changes.
WHEEL_PYTHON=""
preflight_install() {
    if [[ -n "$WHEEL_DIR" ]]; then
        find_uv || { err "--wheel-dir installs with no network, so it needs uv on this machine: https://docs.astral.sh/uv/. Nothing was changed."; exit 1; }
        WHEEL_PYTHON=$(find_python) || { err "--wheel-dir needs Python 3.11+ on this machine. Nothing was changed."; exit 1; }
    else
        find_uv || true
    fi
    uv_tool_installed && return 0
    if find_other_install; then
        err "arize-harness is already installed at ${OTHER_PATH} (${OTHER_KIND}). install.sh manages only its own uv tool install. Nothing was changed."
        exit 1
    fi
}

setup_flags() {
    [[ "${ARIZE_NONINTERACTIVE:-}" == 1 ]] && echo --non-interactive
    return 0
}

# Prints the config keys of the configured harnesses, converting a legacy config.yaml first.
configured_harnesses() {
    "$(tool_dir)/${PACKAGE}/bin/python" -I -c '
from core.config import migrate_yaml_config
from core.setup import list_installed_harnesses
migrate_yaml_config()
print("\n".join(list_installed_harnesses()))'
}

# Prints old hook files; fails if any candidate registration cannot be inspected.
old_hook_files() {
    "$(tool_dir)/${PACKAGE}/bin/python" -I -c '
from core.setup import is_old_venv_hook
from core.setup.status import _REGISTRATION, registration_values
import sys
files = set()
for harness in _REGISTRATION:
    if harness == "copilot":
        continue
    try:
        registrations = registration_values(harness, strict=True)
    except (OSError, ValueError) as exc:
        path = getattr(exc, "filename", None)
        print(f"Cannot inspect registration for {harness}" + (f": {path}" if path else ""), file=sys.stderr)
        sys.exit(1)
    for path, values in registrations:
        if values is None:
            print(f"Cannot inspect registration file: {path}", file=sys.stderr)
            sys.exit(1)
        if any(is_old_venv_hook(value) for value in values):
            files.add(str(path))
print("\n".join(sorted(files)))'
}

# Re-runs setup for each harness in $1 except $2; prints the ones that failed.
# Copilot is skipped: its hooks live in each repo, not the current folder.
reregister() {
    local keys="$1" skip="$2"; shift 2
    local key failed=""
    for key in $keys; do
        [[ "$key" == "$skip" || "$key" == copilot ]] && continue
        info "Re-registering ${key}..." >&2
        ARIZE_KEEP_SAVED_BACKEND=1 ARIZE_SKIP_SKILL_REFRESH=1 run_with_tty "$AH" setup "$key" "$@" >&2 || failed="${failed} ${key}"
    done
    echo "$failed"
}

# Re-runs Kiro setup for each agent file in $1, since setup alone moves only the default agent.
reregister_kiro_agents() {
    local file name failed=""
    while IFS= read -r file; do
        [[ "$file" == */.kiro/agents/*.json ]] || continue
        name=$(basename "$file" .json)
        info "Re-registering kiro agent ${name}..." >&2
        ARIZE_KIRO_AGENT="$name" ARIZE_KIRO_SET_DEFAULT=false ARIZE_KEEP_SAVED_BACKEND=1 ARIZE_SKIP_SKILL_REFRESH=1 \
            run_with_tty "$AH" setup kiro --non-interactive >&2 || failed="${failed} kiro:${name}"
    done <<< "$1"
    echo "$failed"
}

# Removes the old venv and source tree, retaining skill targets and user state.
remove_old_install() {
    local name
    local keep_tracing=""
    if compgen -G "${INSTALL_DIR}/tracing/*/skills" >/dev/null; then
        keep_tracing=1
        info "Keeping ${INSTALL_DIR}/tracing for existing skill links."
    fi
    local had_script=""
    [[ -f "${INSTALL_DIR}/install.sh" ]] && had_script=1
    for name in "${OLD_TREE_NAMES[@]}"; do
        [[ "$name" != tracing || -z "$keep_tracing" ]] || continue
        rm -rf "${INSTALL_DIR:?}/${name}"
    done
    rm -rf "${INSTALL_DIR}"/*.egg-info
    info "Removed the old venv install from ${INSTALL_DIR}"
    if [[ -n "$had_script" ]]; then
        info "${INSTALL_DIR}/install.sh went with it: use \`arize-harness status\` and \`arize-harness uninstall\`, and \`${UPDATE_CMD}\` to update."
    fi
}

# Moves an old install over once setup has run from the uv tool: every other
# configured harness is re-registered first, so none is left on the old venv.
migrate_old_install() {
    old_install_present || return 0
    local keys failed old
    keys=$(configured_harnesses) || { err "Kept the old install in ${INSTALL_DIR}: could not list its harnesses."; exit 1; }
    failed=$(reregister "$keys" "$1" --non-interactive)
    old=$(old_hook_files) || { err "Kept the old install in ${INSTALL_DIR}: could not check which hooks still run it."; exit 1; }
    if [[ -z "$failed" && -n "$old" ]]; then
        failed=$(reregister_kiro_agents "$old")
        old=$(old_hook_files) || { err "Kept the old install in ${INSTALL_DIR}: could not check which hooks still run it."; exit 1; }
    fi
    if [[ -n "$failed" ]]; then
        err "Kept the old install in ${INSTALL_DIR}: re-registering${failed} failed. Fix that, then run \`${UPDATE_CMD}\`."
        exit 1
    fi
    if [[ -n "$old" ]]; then
        warn "Kept the old venv: hooks in $(echo $old) still run it. Run \`${AH} setup <harness>\` for each, then run \`${UPDATE_CMD}\`."
        return 0
    fi
    if [[ " $(echo $keys) " == *" copilot "* && -d "$VENV_DIR" ]]; then
        warn "Kept the old venv: Copilot hooks in each repo still run it. Run \`${AH} setup copilot\` in each of those repos, delete ${VENV_DIR}, then run \`${UPDATE_CMD}\`."
        return 0
    fi
    remove_old_install
}

install_harness() {
    local cmd="$1"
    [[ -z "${2:-}" ]] || usage_error "Unexpected argument: $2"
    harness_dir "$cmd" >/dev/null || { err "Unknown harness: ${cmd}"; usage; exit 1; }
    # Without a terminal, setup uses saved values and the environment instead of prompting.
    [[ -n "$_tty_in" ]] || export ARIZE_NONINTERACTIVE=1
    header "Installing ${cmd} tracing"
    preflight_install
    ensure_uv
    uv_tool_install
    local flags; flags=$(setup_flags)
    run_with_tty "$AH" setup "$cmd" ${SETUP_ARGS[@]+"${SETUP_ARGS[@]}"} $flags \
        || { err "arize-harness setup ${cmd} failed"; exit 1; }
    migrate_old_install "$(config_key "$cmd")"
}

# -- status / uninstall / update ----------------------------------------------

cmd_status() {
    find_uv || true
    local vp
    if uv_tool_installed; then "$(tool_harness)" status ${JSON}
    elif vp=$(venv_python); then "$vp" -m core.setup.status ${JSON}
    elif find_other_install; then "$OTHER_PATH" status ${JSON}
    else err "Nothing installed"; exit 1; fi
}

# The old venv's own uninstall: each harness's installer, then a full wipe.
old_venv_uninstall() {
    local vp="$1" only="${2:-}" key dir
    if [[ -n "$only" ]]; then
        dir=$(harness_dir "$only")
        run_with_tty "$vp" -m "${dir//\//.}.install" uninstall
        return
    fi
    while IFS= read -r key; do
        [[ -z "$key" ]] && continue
        dir=$(harness_dir "$key") || { warn "Unknown harness: ${key} (skipping)"; continue; }
        info "Uninstalling ${key} tracing..."
        run_with_tty "$vp" -m "${dir//\//.}.install" uninstall || warn "${key} uninstall failed (continuing)"
    done <<< "$("$vp" -c 'from core.setup import list_installed_harnesses as L; print("\n".join(L()))' 2>/dev/null || true)"
    "$vp" -m core.setup.wipe
}

cmd_uninstall() {
    local harness="$1" vp
    if [[ -n "$harness" ]]; then
        harness_dir "$harness" >/dev/null || { err "Unknown harness: ${harness}"; usage; exit 1; }
    fi
    if [[ -z "$harness" && -d "$VENV_DIR" && -z "$CONFIRM_LEGACY_HOOKS_CLEANED" ]]; then
        err "Kept the installation: an old venv may still be used by hooks, including Copilot hooks in other repositories."
        err "Run 'arize-harness uninstall copilot' in each affected repository (or 'install.sh uninstall copilot' for an old install), and remove any other hooks using the old venv."
        err "Then run 'install.sh uninstall --confirm-legacy-hooks-cleaned'."
        exit 1
    fi
    find_uv || true
    if uv_tool_installed; then
        if [[ -n "$harness" ]]; then "$(tool_harness)" uninstall "$harness"; return; fi
        if [[ -n "$CONFIRM_LEGACY_HOOKS_CLEANED" ]]; then
            "$(tool_harness)" uninstall --all --confirm-legacy-hooks-cleaned
        else
            "$(tool_harness)" uninstall --all
        fi
        if [[ -n "$UV" ]]; then "$UV" tool uninstall "$PACKAGE"
        else warn "uv not found; remove the ${PACKAGE} uv tool with \`uv tool uninstall ${PACKAGE}\`"; fi
        # Left by a migration that stopped before removing it.
        [[ ! -d "$VENV_DIR" ]] || rm -rf "$INSTALL_DIR"
        info "Uninstall complete."
    elif vp=$(venv_python); then
        [[ -n "$harness" ]] || header "Full uninstall"
        old_venv_uninstall "$vp" "$harness"
    elif [[ -z "$harness" ]] && old_install_present; then
        warn "Venv not found; removing ${INSTALL_DIR}"
        rm -rf "$INSTALL_DIR"
        info "Uninstall complete."
    elif find_other_install; then
        if [[ -n "$harness" ]]; then "$OTHER_PATH" uninstall "$harness"; return; fi
        "$OTHER_PATH" uninstall --all
        info "${OTHER_PATH} is ${OTHER_KIND}; remove the package itself the way it was installed."
    else
        err "Nothing installed"; exit 1
    fi
}

cmd_update() {
    header "Updating ${PACKAGE}"
    find_uv || true
    if ! uv_tool_installed && ! old_install_present; then
        if find_other_install; then
            err "${OTHER_PATH} is ${OTHER_KIND}, which install.sh doesn't manage. Nothing was changed."
            "$OTHER_PATH" update || true
        else
            err "Nothing installed. Run install.sh <harness> first."
        fi
        exit 1
    fi
    preflight_install
    # Without a terminal, re-registering uses stored values instead of prompting.
    [[ -n "$_tty_in" ]] || export ARIZE_NONINTERACTIVE=1
    ensure_uv
    if uv_tool_installed && [[ -z "$WHEEL_DIR$INSTALL_VERSION$INSTALL_BRANCH" ]]; then
        # Keeps the requirement the tool was installed with, such as a pinned version.
        info "Upgrading ${PACKAGE}..."
        without_ca_overrides "$UV" tool upgrade "$PACKAGE" || { err "Failed to upgrade ${PACKAGE}"; exit 1; }
        AH=$(tool_harness)
        [[ -x "$AH" ]] || { err "uv upgraded ${PACKAGE} but ${AH} is missing"; exit 1; }
    else
        uv_tool_install
    fi
    if old_install_present; then
        migrate_old_install ""
    else
        local keys failed flags; flags=$(setup_flags)
        keys=$(configured_harnesses) || { err "Could not list the configured harnesses"; exit 1; }
        failed=$(reregister "$keys" "" $flags)
        [[ -z "$failed" ]] || warn "Re-registering${failed} failed"
    fi
    info "Update complete."
}

usage() {
    cat <<'EOF'

Arize Coding Harness Tracing Installer

Usage: install.sh <command> [flags]

Commands:
  claude      Install and configure tracing for Claude Code / Agent SDK
  codex       Install and configure tracing for OpenAI Codex CLI
  copilot     Install and configure tracing for GitHub Copilot (VS Code + CLI)
  cursor      Install and configure tracing for Cursor IDE
  gemini      Install and configure tracing for Gemini CLI
  kiro        Install and configure tracing for Kiro CLI
  antigravity Install and configure tracing for Google Antigravity CLI/IDE
  opencode    Install and configure tracing for opencode
  omp         Install and configure tracing for Oh My Pi (omp)
  devin       Install and configure tracing for Devin CLI
  status      Report configured harnesses and whether their hooks are wired up
  update      Upgrade coding-harness-tracing and re-register all harnesses
  uninstall <harness>   Tear down one harness
  uninstall             Full wipe: every harness, ~/.arize/harness and the uv tool

Each install command installs coding-harness-tracing with `uv tool install`
(installing uv first if it is missing), then runs `arize-harness setup`. An old
install in ~/.arize/harness/venv is moved over once setup succeeds.

Flags:
  --version X           Install coding-harness-tracing==X (ARIZE_INSTALL_VERSION)
  --branch NAME         Install from a git branch (ARIZE_INSTALL_BRANCH)
  --wheel-dir DIR       Install from local wheels in DIR with no network
                        (ARIZE_WHEEL_DIR). Needs uv and Python 3.11+ already
                        on the machine.
  --with-skills         Copy harness skills into .agents/skills/
  --confirm-legacy-hooks-cleaned  With full uninstall: confirm hooks using the old venv were removed
  --json                With `status`: emit machine-readable JSON. Exit code is
                        0 all wired up, 1 nothing configured, 2 hooks missing.
  --non-interactive, -y Ask nothing; use defaults, saved values, and settings
                        from the environment. Missing required values are an
                        error. Also used when there is no terminal to ask on.
  Other flags, such as --backend arize|phoenix, are passed to arize-harness setup.

Non-interactive install:
  Values come from the environment.

  ARIZE_API_KEY, ARIZE_SPACE_ID     Arize AX credentials (both required)
  PHOENIX_ENDPOINT, PHOENIX_API_KEY Phoenix credentials
  ARIZE_BACKEND                     arize|phoenix (default: inferred — a space
                                    ID means Arize AX, a Phoenix endpoint
                                    means Phoenix)
  ARIZE_USER_ID                     Optional user ID stamped on spans
  ARIZE_OTLP_ENDPOINT               Override otlp.arize.com:443
  ARIZE_LOG_PROMPTS                 Set true to capture prompt text (off here)
  ARIZE_LOG_TOOL_DETAILS            Set true to capture tool commands and paths
  ARIZE_LOG_TOOL_CONTENT            Set true to capture tool output
  ARIZE_LOG_SKILL_DETAILS           Set true to capture skill arguments and output
  ARIZE_LOG_SKILL_NAMES             Set true to capture skill names

EOF
}

# -- Main dispatch -----------------------------------------------------------
JSON=""
CONFIRM_LEGACY_HOOKS_CLEANED=""
main() {
    local cmd="${1:-}"; shift || true
    local subcmd=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --non-interactive|-y) export ARIZE_NONINTERACTIVE=1 ;;
            --json) JSON="--json" ;;
            --with-skills) SETUP_ARGS+=(--with-skills) ;;
            --confirm-legacy-hooks-cleaned) CONFIRM_LEGACY_HOOKS_CLEANED=1 ;;
            --version|--branch|--wheel-dir|--backend)
                [[ $# -ge 2 && -n "$2" ]] || usage_error "$1 needs a value"
                case "$1" in
                    --version) INSTALL_VERSION="$2" ;;
                    --branch) INSTALL_BRANCH="$2" ;;
                    --wheel-dir) WHEEL_DIR="$2" ;;
                    --backend) SETUP_ARGS+=(--backend "$2") ;;
                esac
                shift
                ;;
            -*) SETUP_ARGS+=("$1") ;;
            *) [[ -z "$subcmd" ]] && subcmd="$1" || usage_error "Unexpected argument: $1" ;;
        esac
        shift
    done

    [[ -n "$INSTALL_BRANCH" && -n "$INSTALL_VERSION" ]] && usage_error "--branch and --version can't be used together"
    [[ -n "$INSTALL_BRANCH" && -n "$WHEEL_DIR" ]] && usage_error "--branch and --wheel-dir can't be used together"
    if [[ -n "$CONFIRM_LEGACY_HOOKS_CLEANED" && ( "$cmd" != uninstall || -n "$subcmd" ) ]]; then
        usage_error "--confirm-legacy-hooks-cleaned is only for full uninstall"
    fi
    if [[ -n "$WHEEL_DIR" ]]; then
        [[ -d "$WHEEL_DIR" ]] || { err "--wheel-dir needs a directory; got '${WHEEL_DIR}'"; exit 1; }
        WHEEL_DIR="$(cd "$WHEEL_DIR" && pwd)"
        compgen -G "${WHEEL_DIR}/coding_harness_tracing-*.whl" >/dev/null \
            || { err "No coding_harness_tracing-*.whl in ${WHEEL_DIR}"; exit 1; }
    fi

    case "$cmd" in
        claude|codex|copilot|cursor|gemini|kiro|antigravity|opencode|omp|devin)
            install_harness "$cmd" "$subcmd"
            ;;
        status|update|uninstall)
            [[ ${#SETUP_ARGS[@]} -eq 0 ]] || usage_error "Unknown flag for ${cmd}: ${SETUP_ARGS[0]}"
            case "$cmd" in
                status) [[ -z "$subcmd" ]] || usage_error "Unexpected argument: ${subcmd}"; cmd_status ;;
                update) [[ -z "$subcmd" ]] || usage_error "Unexpected argument: ${subcmd}"; cmd_update ;;
                uninstall) cmd_uninstall "$subcmd" ;;
            esac
            ;;
        -h|--help|help) usage ;;
        "") usage; exit 1 ;;
        *) err "Unknown command: ${cmd}"; usage; exit 1 ;;
    esac
}

main "$@"
