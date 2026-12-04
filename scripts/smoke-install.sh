#!/usr/bin/env bash
# Install smoke test: build a wheel from this checkout, install it with
# install.sh --wheel-dir --non-interactive into a throwaway HOME, then check
# that hooks run `arize-harness hook`, and status, update and uninstall. CI's
# unix-offline and linux-distro-offline jobs run this script.
#
#   scripts/smoke-install.sh [harness]      harness defaults to claude
#
#   UV_PYTHON=3.11  build and install with this Python, as CI does
#   SMOKE_KEEP=1    skip the uninstall and keep the throwaway HOME
#   SMOKE_INSTALLER=arize-harness
#                   install the wheel with `uv tool install`, then run
#                   `arize-harness setup` and use arize-harness for status,
#                   update and uninstall --all (default: install.sh)
#   SMOKE_FROM_OLD=1  with install.sh: first make an old-style venv install
#                   with hooks on the venv, then check install.sh moves it over
#   SETUPTOOLS_SCM_PRETEND_VERSION=X   build as version X instead of the
#                   checkout's git version
#
# Never writes to your ~/.claude, ~/.arize or the checkout. See CONTRIBUTING.md.
set -euo pipefail

HARNESS="${1:-claude}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
KEEP="${SMOKE_KEEP:-}"
INSTALLER="${SMOKE_INSTALLER:-install.sh}"
FROM_OLD="${SMOKE_FROM_OLD:-}"
case "$INSTALLER" in install.sh | arize-harness) ;; *)
    echo "smoke-install: SMOKE_INSTALLER must be install.sh or arize-harness; got '$INSTALLER'" >&2
    exit 1
    ;;
esac
if [[ "$FROM_OLD" == 1 && "$INSTALLER" != install.sh ]]; then
    echo "smoke-install: SMOKE_FROM_OLD=1 needs SMOKE_INSTALLER=install.sh" >&2
    exit 1
fi

# The command that runs status, update and uninstall for this installer.
manager() {
    if [[ "$INSTALLER" == arize-harness ]]; then
        echo "$work/home/.local/bin/arize-harness"
    else
        echo "$work/home/.arize/harness/install.sh"
    fi
}

# With SMOKE_KEEP=1, print where the install is and how to inspect it.
kept() {
    [[ -n "${work:-}" ]] || return 0
    local inst
    inst="$(manager)"
    if [[ -x "$inst" ]]; then
        echo "  HOME=$work/home"
        echo "  cd \"$work\" && HOME=\"$work/home\" \"$inst\" status"
    else
        echo "  $work (nothing installed yet)"
    fi
    echo "  rm -rf \"$work\""
}
die() {
    echo "smoke-install: FAIL: $*" >&2
    if [[ "$KEEP" == 1 && -n "${work:-}" ]]; then
        echo "smoke-install: kept for inspection" >&2
        kept >&2
    fi
    exit 1
}
step() { echo; echo "smoke-install: $*"; }

command -v uv >/dev/null || die "uv not found. Install it: https://docs.astral.sh/uv/"

# The build copy below has no .git, so compute the version from the checkout
# and hand it to the build. Done before the throwaway HOME and PIP_CONFIG_FILE,
# so a pip mirror still works. test-in-container.sh passes it in already.
if [[ -z "${SETUPTOOLS_SCM_PRETEND_VERSION:-}" ]]; then
    SETUPTOOLS_SCM_PRETEND_VERSION="$(cd "$ROOT" && uv tool run --quiet --from 'setuptools-scm>=8,<9' python -m setuptools_scm)" ||
        die "could not compute the version from $ROOT"
else
    # core/_version.py keeps an override exactly as given, while the wheel's
    # metadata is normalized, so accept only the normalized form.
    normalized="$(uv tool run --quiet --from 'setuptools-scm>=8,<9' python -c \
        'import sys; from packaging.version import Version; print(Version(sys.argv[1]))' \
        "$SETUPTOOLS_SCM_PRETEND_VERSION")" ||
        die "could not check SETUPTOOLS_SCM_PRETEND_VERSION=$SETUPTOOLS_SCM_PRETEND_VERSION (not a PEP 440 version?)"
    [[ "$normalized" == "$SETUPTOOLS_SCM_PRETEND_VERSION" ]] ||
        die "set SETUPTOOLS_SCM_PRETEND_VERSION=$normalized, the normalized form of $SETUPTOOLS_SCM_PRETEND_VERSION"
fi
export SETUPTOOLS_SCM_PRETEND_VERSION
echo "smoke-install: building version $SETUPTOOLS_SCM_PRETEND_VERSION"

work="$(mktemp -d "${TMPDIR:-/tmp}/smoke-install.XXXXXX")"
work="$(cd "$work" && pwd -P)"
[[ "$KEEP" == 1 ]] || trap 'rm -rf "$work"' EXIT
# copilot's installer writes .github/hooks/ under the cwd; stay out of the repo.
cd "$work"

# install.sh uses the first python3 on PATH, so put UV_PYTHON's there.
if [[ -n "${UV_PYTHON:-}" ]]; then
    py="$(uv python find "$UV_PYTHON" 2>/dev/null)" ||
        { uv python install "$UV_PYTHON" && py="$(uv python find "$UV_PYTHON")"; } ||
        die "no Python matching UV_PYTHON=$UV_PYTHON"
    mkdir -p "$work/bin"
    ln -s "$py" "$work/bin/python3"
    export PATH="$work/bin:$PATH"
else
    py="$(command -v python3)" || die "python3 not found"
fi
echo "smoke-install: $HARNESS via $INSTALLER with $("$py" --version 2>&1) ($py)"

step "building the wheel"
# Build from a copy, so build/ and *.egg-info never land in the checkout.
# Root-level dirs are filtered here rather than with tar --exclude, which on
# macOS would also drop nested dirs with the same names.
mkdir -p "$work/src" "$work/wheels"
top=()
shopt -s dotglob nullglob
for path in "$ROOT"/*; do
    case "${path##*/}" in .git | .claude | .venv | venv | build | dist) ;; *) top+=("${path##*/}") ;; esac
done
shopt -u dotglob nullglob
tar -C "$ROOT" -cf - --exclude='*.egg-info' --exclude=__pycache__ --exclude=node_modules "${top[@]}" |
    tar -C "$work/src" -xf -
uv build --quiet --wheel --out-dir "$work/wheels" "$work/src" || die "uv build failed"
wheel=("$work/wheels"/*.whl)
[[ ${#wheel[@]} -eq 1 && -f "${wheel[0]}" ]] || die "expected exactly one wheel in $work/wheels"

# --wheel-dir installs with --no-index, so fetch the wheel's dependencies, plus
# pip for SMOKE_FROM_OLD's venv and certifi for the arize-harness installer. Uses a
# fixed ephemeral pip, since a uv-created venv has none. uv fetches this first,
# so no vulnerable pip participates in the download.
uv run --quiet --python "$py" --with pip==26.2.2 --no-project --isolated \
    python -m pip download --quiet --disable-pip-version-check \
    --only-binary :all: -d "$work/wheels" "${wheel[0]}" pip==26.2.2 certifi==2026.10.23 ||
    die "could not download the dependency wheels"
ls -1 "$work/wheels"

# Use the throwaway HOME, and drop settings that could load code or wheels from
# outside the wheel dir (PYTHONPATH, PIP_*, pip.conf) and hide a broken wheel.
# Done after the download, so a pip mirror still works there. UV_PYTHON stays.
export HOME="$work/home"
mkdir -p "$HOME"
unset CODEX_HOME DEVIN_PROJECT_DIR PYTHONPATH PYTHONHOME PYTHONSTARTUP PYTHONUSERBASE VIRTUAL_ENV
while IFS= read -r var; do unset "$var"; done < <(compgen -v | grep -E '^(ARIZE|PHOENIX|OTEL|PIP)_' || true)
export PIP_CONFIG_FILE=/dev/null

# setup refuses installs under the temp dir, so move the temp dir inside $work.
mkdir -p "$work/tmp"
export TMPDIR="$work/tmp" TEMP="$work/tmp" TMP="$work/tmp"

creds="$work/creds.env"
printf '%s\n' ARIZE_API_KEY=ci-not-a-real-key ARIZE_SPACE_ID=ci-space > "$creds"
installed="$HOME/.arize/harness"
mgr="$(manager)"

# Both installers make a uv tool install, so hooks register the uv tool command link.
export UV_TOOL_DIR="$HOME/.local/share/uv/tools" UV_TOOL_BIN_DIR="$HOME/.local/bin"
pyenv="$UV_TOOL_DIR/coding-harness-tracing/bin/python"
if [[ "$INSTALLER" == arize-harness ]]; then
    step "installing the wheel with uv tool install"
    uv tool install --quiet --offline --no-index --find-links "$work/wheels" --python "$py" \
        --with certifi "${wheel[0]}" ||
        die "uv tool install from $work/wheels failed"
    step "installing with arize-harness setup $HARNESS --non-interactive"
    ARIZE_ENV_FILE="$creds" "$mgr" setup "$HARNESS" --non-interactive ||
        die "arize-harness setup $HARNESS exited $?"
else
    if [[ "$FROM_OLD" == 1 ]]; then
        step "making an old venv install of $HARNESS, as install.sh used to"
        old_module="tracing.${HARNESS}.install"
        [[ "$HARNESS" == claude ]] && old_module="tracing.claude_code.install"
        "$py" -m venv "$installed/venv" || die "could not create the old venv"
        "$installed/venv/bin/python" -m pip install --quiet --disable-pip-version-check --no-index \
            --find-links "$work/wheels" coding-harness-tracing || die "could not install into the old venv"
        ARIZE_ENV_FILE="$creds" ARIZE_NONINTERACTIVE=1 "$installed/venv/bin/python" -m "$old_module" install ||
            die "old venv install of $HARNESS failed"
        # A stand-in for the repo checkout old installs extracted next to the venv.
        mkdir -p "$installed/core" && touch "$installed/pyproject.toml"
        [[ -f "$installed/config.json" ]] || die "the old install wrote no config.json"
        grep -rqsF "$installed/venv/" "$HOME"/.[a-z]* --exclude-dir=.arize ||
            die "the old install's hooks don't run from its venv, so the move would prove nothing"
        # Setup replaces a saved backend from the environment only when told which one.
        export ARIZE_BACKEND=arize
    fi
    step "installing with install.sh $HARNESS --wheel-dir --non-interactive"
    ARIZE_ENV_FILE="$creds" "$ROOT/install.sh" "$HARNESS" --wheel-dir "$work/wheels" --non-interactive ||
        die "install.sh $HARNESS exited $?"
fi

step "checking the install"
"$mgr" status --json > "$work/status.json" ||
    { rc=$?; cat "$work/status.json"; die "status --json exited $rc (1 = nothing configured, 2 = hooks missing)"; }
echo "status --json: healthy"

# Exit 0 only means the configured harnesses are healthy, so also check this one
# is listed with its hooks registered. claude's config key is claude-code.
config_key="$HARNESS"
[[ "$HARNESS" == claude ]] && config_key=claude-code
"$py" - "$work/status.json" "$config_key" <<'EOF' ||
import json, sys
status = json.load(open(sys.argv[1]))
sys.exit(not any(h["name"] == sys.argv[2] and h["registered"] is True for h in status["harnesses"]))
EOF
    { cat "$work/status.json"; die "status --json does not list $config_key with its hooks registered"; }
echo "$HARNESS is configured and its hooks are registered"

# Hooks must run `arize-harness hook`; a uv tool install must not use a venv path at all.
"$pyenv" -I "$ROOT/scripts/smoke_hook_commands.py" "$HOME" "$work" --no-venv ||
    die "a harness config runs something other than arize-harness hook"
echo "harness configs run only arize-harness hook"

if [[ "$FROM_OLD" == 1 ]]; then
    [[ ! -e "$installed/venv" ]] || die "install.sh left the old venv in $installed"
    [[ -f "$installed/config.json" ]] || die "install.sh removed config.json while moving the old install"
    echo "the old venv install was moved over, keeping config.json"
fi

[[ ! -e "$installed/pyproject.toml" && ! -e "$installed/.git" ]] ||
    die "$installed holds a source tree. Wheel mode must not fetch the repo"
echo "no source tree in $installed"

# -I: read the venv's install only, never the cwd or PYTHON* settings.
reported="$("$pyenv" -I -c "import core; print(core.version())")" ||
    die "core.version() failed in the installed environment"
[[ "$reported" == "$SETUPTOOLS_SCM_PRETEND_VERSION" ]] ||
    die "installed package reports version $reported, but $SETUPTOOLS_SCM_PRETEND_VERSION was built"
echo "installed package reports version $reported, as built"

if [[ "$INSTALLER" == arize-harness && "$(uname)" == Darwin ]]; then
    "$pyenv" -c "import certifi" 2>/dev/null ||
        die "certifi is not installed, so hooks would fail SSL verification on macOS"
    echo "certifi installed for the macOS SSL fix"
fi

if [[ "$INSTALLER" == arize-harness ]]; then
    step "checking that update prints the upgrade command"
    if "$mgr" update > "$work/update.log" 2>&1; then
        cat "$work/update.log"
        die "update exited 0. It must only print the upgrade command"
    fi
    grep -q "uv tool upgrade coding-harness-tracing" "$work/update.log" ||
        { cat "$work/update.log"; die "update did not print the uv tool upgrade command"; }
    echo "update printed the upgrade command and changed nothing"
else
    step "updating from the local wheelhouse"
    ARIZE_ENV_FILE="$creds" ARIZE_NONINTERACTIVE=1 "$mgr" update --wheel-dir "$work/wheels" ||
        die "wheel-based update exited $?"
    "$mgr" status --json > "$work/status-after-update.json" ||
        { rc=$?; cat "$work/status-after-update.json"; die "status after update exited $rc"; }
    echo "wheel-based update completed and remained healthy"
fi

if [[ "$KEEP" == 1 ]]; then
    echo
    echo "smoke-install: OK ($HARNESS via $INSTALLER), kept for inspection (uninstall skipped)"
    kept
    exit 0
fi

step "uninstalling"
uninstall_all=(uninstall)
[[ "$INSTALLER" == arize-harness ]] && uninstall_all=(uninstall --all)
"$mgr" "${uninstall_all[@]}" > "$work/uninstall.log" 2>&1 ||
    { rc=$?; cat "$work/uninstall.log"; die "uninstall exited $rc"; }
if [[ "$INSTALLER" == arize-harness ]]; then
    [[ ! -e "$installed" ]] ||
        { cat "$work/uninstall.log"; ls -la "$installed"; die "$installed survived uninstall --all"; }
    "$mgr" --version > /dev/null ||
        { cat "$work/uninstall.log"; die "uninstall --all broke the running arize-harness"; }
    echo "uninstall --all removed $installed and kept arize-harness"
else
    [[ ! -e "$installed" ]] ||
        { cat "$work/uninstall.log"; ls -la "$installed"; die "$installed survived the uninstall"; }
    [[ ! -e "$UV_TOOL_DIR/coding-harness-tracing" && ! -e "$UV_TOOL_BIN_DIR/arize-harness" ]] ||
        { cat "$work/uninstall.log"; die "the uv tool install survived the uninstall"; }
    echo "uninstall removed $installed and the uv tool"
fi

echo
echo "smoke-install: OK ($HARNESS via $INSTALLER${FROM_OLD:+, from an old install})"
