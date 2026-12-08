#!/bin/bash
# Arize coding harness tracing: MDM install for macOS (Iru Custom Script, runs as root).
# Installs a checksum-verified uv and a system-wide arize-harness, then sets up
# the listed harnesses for every user account that has an email.
# Exit codes: 0 done, 1 install or a user's setup failed, 2 bad input or environment.
#
# Email map file (EMAIL_MAP_FILE): one "username email" pair per line, e.g.
#   alice alice@example.com
# Blank lines and lines starting with # are ignored; the first line for a user wins.
# Without a map entry, the only account on the Mac gets EMAIL from an MDM profile
# plist (EMAIL_PLIST, Iru's Global Variables by default). One of the two sources is required.

# ---------------------------------------------------------------------------
# Settings. IT sets these in the library item; an empty value falls back to
# the environment variable named on the right.
# ---------------------------------------------------------------------------
API_KEY=""          # ARIZE_API_KEY: Arize API key (never printed)
SPACE_ID=""         # ARIZE_SPACE_ID: Arize space ID
OTLP_ENDPOINT=""    # ARIZE_OTLP_ENDPOINT: optional, setup's default when empty
PACKAGE_VERSION=""  # ARIZE_MDM_PACKAGE_VERSION: "latest" for the newest stable release, or an exact version, e.g. 0.1.0
PACKAGE_INDEX=""    # ARIZE_MDM_PACKAGE_INDEX: optional package index URL, for Macs that can't reach pypi.org
UV_SOURCE=""        # ARIZE_MDM_UV_SOURCE: empty for the pinned uv release, or a local uv-<target>.tar.gz
HARNESSES=""        # ARIZE_MDM_HARNESSES: space- or comma-separated, e.g. "claude-code cursor codex"
EMAIL_MAP_FILE=""   # ARIZE_MDM_EMAIL_MAP_FILE: file of "username email" lines
EMAIL_PLIST=""      # ARIZE_MDM_EMAIL_PLIST: MDM profile plist with an EMAIL key; defaults to Iru's global variables
PYTHON_MIRROR=""    # UV_PYTHON_INSTALL_MIRROR: optional mirror for uv's managed Python
LOG_PROMPTS=""      # ARIZE_LOG_PROMPTS: optional, "true" captures prompt text
LOG_TOOL_DETAILS="" # ARIZE_LOG_TOOL_DETAILS: optional, "true" captures tool commands, paths and URLs
LOG_TOOL_CONTENT="" # ARIZE_LOG_TOOL_CONTENT: optional, "true" captures tool output

: "${API_KEY:=${ARIZE_API_KEY:-}}"
: "${SPACE_ID:=${ARIZE_SPACE_ID:-}}"
: "${OTLP_ENDPOINT:=${ARIZE_OTLP_ENDPOINT:-}}"
: "${PACKAGE_VERSION:=${ARIZE_MDM_PACKAGE_VERSION:-}}"
: "${PACKAGE_INDEX:=${ARIZE_MDM_PACKAGE_INDEX:-}}"
: "${UV_SOURCE:=${ARIZE_MDM_UV_SOURCE:-}}"
: "${HARNESSES:=${ARIZE_MDM_HARNESSES:-}}"
: "${EMAIL_MAP_FILE:=${ARIZE_MDM_EMAIL_MAP_FILE:-}}"
: "${EMAIL_PLIST:=${ARIZE_MDM_EMAIL_PLIST:-/Library/Managed Preferences/io.kandji.globalvariables.plist}}"
: "${PYTHON_MIRROR:=${UV_PYTHON_INSTALL_MIRROR:-}}"
: "${LOG_PROMPTS:=${ARIZE_LOG_PROMPTS:-}}"
: "${LOG_TOOL_DETAILS:=${ARIZE_LOG_TOOL_DETAILS:-}}"
: "${LOG_TOOL_CONTENT:=${ARIZE_LOG_TOOL_CONTENT:-}}"

set -u
umask 022

PACKAGE="coding-harness-tracing"
UV_VERSION="0.13.5"
# https://github.com/astral-sh/uv/releases/download/0.13.5/uv-aarch64-apple-darwin.tar.gz.sha256
UV_SHA256_AARCH64="743f85035a1996ecb350659e01cd9faea9709829be09b1b4b03c73eaf3c9cd73"
# https://github.com/astral-sh/uv/releases/download/0.13.5/uv-x86_64-apple-darwin.tar.gz.sha256
UV_SHA256_X86_64="b0f52b0e3945b4107d89024ea38e625683011fbfc05a0d98f9fa2d6dcee28c66"

# Harness names setup accepts, except copilot, whose hooks are per repo.
SUPPORTED_HARNESSES="claude claude-code codex cursor gemini antigravity opencode omp kiro devin"

# Set only by tests.
SYSTEM_ROOT="${ARIZE_MDM_SYSTEM_ROOT:-}"
CREDENTIALS_DIR="${ARIZE_MDM_CREDENTIALS_DIR:-$SYSTEM_ROOT/Library/Application Support/Arize/harness}"
PLISTBUDDY="${ARIZE_MDM_PLISTBUDDY:-/usr/libexec/PlistBuddy}"

ARIZE_DIR="$SYSTEM_ROOT/opt/arize"
UV_BIN="$ARIZE_DIR/bin/uv"
TOOL_DIR="$ARIZE_DIR/tools"
PYTHON_DIR="$ARIZE_DIR/python"
CACHE_DIR="$ARIZE_DIR/cache"
BIN_DIR="$SYSTEM_ROOT/usr/local/bin"
HARNESS_BIN="$BIN_DIR/arize-harness"

log() { echo "arize-mdm: $*"; }
fail() { log "error: $2" >&2; exit "$1"; }

WORK=""
COMMITTING=0
CREATED=""  # paths this run created, newest first

cleanup() {
    [ -n "$WORK" ] && rm -rf "$WORK"
    return 0
}

# Adds each path that doesn't exist yet to CREATED.
note_missing() {
    local path
    for path in "$@"; do
        [ -e "$path" ] || [ -L "$path" ] || CREATED="$path
$CREATED"
    done
}

rollback() {
    # Removes only what this run created; an existing install is left as it was.
    [ "$COMMITTING" = 1 ] || return 0
    local path link
    case "
$CREATED" in
        *"
$TOOL_DIR
"*)
            for link in "$BIN_DIR"/*; do
                [ -L "$link" ] || continue
                case "$(readlink "$link")" in "$TOOL_DIR"/*) rm -f "$link" ;; esac
            done
            ;;
    esac
    while IFS= read -r path; do
        [ -n "$path" ] || continue
        case "$path" in
            "$ARIZE_DIR" | "$ARIZE_DIR"/*) rm -rf "$path" ;;
            # Shared folders such as /opt and /usr/local/bin: only if empty.
            *) rmdir "$path" 2>/dev/null ;;
        esac
    done <<EOF_CREATED
$CREATED
EOF_CREATED
    return 0
}

on_exit() {
    local rc=$?
    [ "$rc" != 0 ] && rollback
    cleanup
    exit "$rc"
}
trap on_exit EXIT

sha256_of() { shasum -a 256 "$1" | awk '{print $1}'; }

# ---------------------------------------------------------------------------
# Preflight: checks every input; changes nothing.
# ---------------------------------------------------------------------------
preflight() {
    [ "$(id -u)" = 0 ] || fail 2 "must run as root"
    [ "$(uname -s)" = Darwin ] || fail 2 "macOS only"
    [ -n "$API_KEY" ] || fail 2 "missing API key (API_KEY or ARIZE_API_KEY)"
    [ -n "$SPACE_ID" ] || fail 2 "missing space ID (SPACE_ID or ARIZE_SPACE_ID)"
    [ -n "$PACKAGE_VERSION" ] || fail 2 "missing package version (PACKAGE_VERSION)"

    # Values go single-quoted into each credentials file.
    local v
    for v in "$API_KEY" "$SPACE_ID" "$OTLP_ENDPOINT" "$LOG_PROMPTS" "$LOG_TOOL_DETAILS" "$LOG_TOOL_CONTENT"; do
        case "$v" in
            *"'"* | *\\* | *"
"*) fail 2 "API key, space ID, endpoint and ARIZE_LOG_* values can't contain quotes, backslashes or line breaks" ;;
        esac
    done

    if [ -n "$EMAIL_MAP_FILE" ] && { [ ! -f "$EMAIL_MAP_FILE" ] || [ ! -r "$EMAIL_MAP_FILE" ]; }; then
        fail 2 "email map file missing or unreadable: $EMAIL_MAP_FILE"
    fi
    if [ -z "$EMAIL_MAP_FILE" ] && [ ! -f "$EMAIL_PLIST" ]; then
        fail 2 "no email source: set EMAIL_MAP_FILE or deploy an MDM profile with an EMAIL key ($EMAIL_PLIST)"
    fi

    local h
    HARNESS_LIST=""
    set -f
    for h in $(echo "$HARNESSES" | tr ',' ' '); do
        [ "$h" = claude ] && h=claude-code
        case " $HARNESS_LIST " in *" $h "*) continue ;; esac
        HARNESS_LIST="${HARNESS_LIST:+$HARNESS_LIST }$h"
    done
    [ -n "$HARNESS_LIST" ] || fail 2 "empty harness list (HARNESSES)"
    for h in $HARNESS_LIST; do
        [ "$h" = copilot ] && fail 2 "copilot is not supported: its hooks are per repo"
        case " $SUPPORTED_HARNESSES " in
            *" $h "*) ;;
            *) fail 2 "unknown harness: $h (supported: $SUPPORTED_HARNESSES)" ;;
        esac
    done
    set +f

    # The normalized PEP 440 spelling uv installs and --version prints (no epoch), so the
    # check after installing compares like with like.
    local n='(0|[1-9][0-9]*)'
    local normalized="^$n(\.$n)*((a|b|rc)$n)?(\.post$n)?(\.dev$n)?(\+[a-z0-9]+(\.[a-z0-9]+)*)?$"
    if [ "$PACKAGE_VERSION" = latest ]; then
        REQ="$PACKAGE"
    else
        [[ "$PACKAGE_VERSION" =~ $normalized ]] \
            || fail 2 "PACKAGE_VERSION must be \"latest\" or a normalized version as published on PyPI, such as 0.1.0 or 0.1.0rc1: $PACKAGE_VERSION"
        REQ="$PACKAGE==$PACKAGE_VERSION"
    fi

    case "$(uname -m)" in
        arm64) UV_TARGET=aarch64-apple-darwin; UV_SHA256="$UV_SHA256_AARCH64" ;;
        x86_64) UV_TARGET=x86_64-apple-darwin; UV_SHA256="$UV_SHA256_X86_64" ;;
        *) fail 2 "unsupported CPU: $(uname -m)" ;;
    esac
    return 0
}

# ---------------------------------------------------------------------------
# Staging: downloads and verifies into a temp folder.
# ---------------------------------------------------------------------------
stage_uv() {
    local archive="$WORK/uv.tar.gz"
    if [ -n "$UV_SOURCE" ]; then
        [ -f "$UV_SOURCE" ] || fail 1 "uv file not found: $UV_SOURCE"
        cp "$UV_SOURCE" "$archive" || fail 1 "cannot read uv file: $UV_SOURCE"
    else
        local url="https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-$UV_TARGET.tar.gz"
        curl -fsSL --retry 3 -o "$archive" "$url" || fail 1 "cannot download uv from $url"
    fi
    [ "$(sha256_of "$archive")" = "$UV_SHA256" ] || fail 1 "uv checksum mismatch; nothing installed"
    mkdir "$WORK/uv" && tar -xzf "$archive" -C "$WORK/uv" || fail 1 "cannot unpack uv"
    STAGED_UV="$(find "$WORK/uv" -type f -name uv | head -n 1)"
    [ -n "$STAGED_UV" ] && "$STAGED_UV" --version >/dev/null 2>&1 || fail 1 "unpacked uv does not run"
}

# ---------------------------------------------------------------------------
# Install: uv into /opt/arize/bin, then arize-harness as a system-wide uv tool.
# ---------------------------------------------------------------------------
install_uv() {
    mkdir -p "$ARIZE_DIR/bin" || fail 1 "cannot create $ARIZE_DIR/bin"
    if ! cmp -s "$STAGED_UV" "$UV_BIN"; then
        cp "$STAGED_UV" "$UV_BIN.new" && chmod 0755 "$UV_BIN.new" && mv -f "$UV_BIN.new" "$UV_BIN" \
            || fail 1 "cannot install uv to $UV_BIN"
        log "installed uv $UV_VERSION at $UV_BIN"
    fi
}

# Prints the version the system arize-harness reports, or nothing if it isn't this install's or
# `--version` exits non-zero.
installed_version() {
    case "$(readlink "$HARNESS_BIN" 2>/dev/null)" in "$TOOL_DIR"/*) ;; *) return 0 ;; esac
    local out
    out="$("$HARNESS_BIN" --version 2>/dev/null)" || return 0
    case "$out" in "arize-harness "*) echo "${out#arize-harness }" ;; esac
}

# Runs `uv ARGS...` with the system-wide settings.
uv_run() {
    # UV_NO_CONFIG ignores uv.toml files on the machine.
    (umask 022 && env \
        UV_NO_CONFIG=1 \
        UV_TOOL_DIR="$TOOL_DIR" \
        UV_TOOL_BIN_DIR="$BIN_DIR" \
        UV_PYTHON_INSTALL_DIR="$PYTHON_DIR" \
        UV_PYTHON_PREFERENCE=only-managed \
        UV_COMPILE_BYTECODE=1 \
        UV_CACHE_DIR="$CACHE_DIR" \
        "$UV_BIN" "$@")
}

uv_tool_install() { uv_run tool install --python 3.12 "$@"; }

# Prints the newest stable version matching SPEC that uv resolves for Python 3.12, ignoring
# dependencies. Fails with uv's status: 2 for network or config errors, 1 when nothing matches.
# Caches in $WORK, so a run that installs nothing leaves /opt/arize untouched.
resolve_version() {
    local out
    out="$(printf '%s\n' "$1" | uv_run pip compile - --no-deps --prerelease disallow --python 3.12 \
        --no-header --no-annotate --quiet --cache-dir "$WORK/resolve-cache")" || return
    out="$(printf '%s\n' "$out" | sed -n "s/^$PACKAGE==//p")"
    [ -n "$out" ] || return 1
    echo "$out"
}

system_install() {
    local prev target rc refresh="" repair=""
    prev="$(installed_version)"
    # Installed but not reporting a version: reinstall in place, since a plain install is a no-op.
    [ -n "$prev" ] || [ ! -d "$TOOL_DIR/$PACKAGE" ] || repair=1
    [ -z "$PYTHON_MIRROR" ] || export UV_PYTHON_INSTALL_MIRROR="$PYTHON_MIRROR"
    [ -z "$PACKAGE_INDEX" ] || export UV_DEFAULT_INDEX="$PACKAGE_INDEX"
    # Resolved without installing, so an up-to-date Mac changes nothing. Needs the managed
    # Python an earlier install left.
    if [ "$PACKAGE_VERSION" = latest ] && [ -n "$prev" ]; then
        target="$(resolve_version "$PACKAGE")" || {
            rc=$?
            log "warning: could not resolve the latest $PACKAGE (uv exit $rc); kept $prev" >&2
            return 0
        }
        if [ "$target" != "$prev" ]; then
            # ">=prev,!=prev", since PEP 440's ">prev" excludes prev's post-releases. uv's
            # "no solution" on exit 1 is the expected answer, so its stderr is shown only otherwise.
            rc=0
            resolve_version "$PACKAGE==$target,>=${prev%%+*},!=${prev%%+*}" >/dev/null 2>"$WORK/check.err" || rc=$?
            if [ "$rc" = 1 ]; then
                log "warning: the latest $PACKAGE uv resolves, $target, is older than the installed $prev; kept $prev" >&2
                return 0
            elif [ "$rc" != 0 ]; then
                cat "$WORK/check.err" >&2
                log "warning: could not check $target against the installed $prev (uv exit $rc); kept $prev" >&2
                return 0
            fi
        fi
        PACKAGE_VERSION="$target"
        REQ="$PACKAGE==$target"
        # The install's own cache may hold an index page from before $target was published.
        refresh=1
    fi
    if [ "$prev" = "$PACKAGE_VERSION" ]; then
        log "system install is current: $PACKAGE_VERSION"
        return 0
    fi
    mkdir -p "$BIN_DIR" || fail 1 "cannot create $BIN_DIR"
    if [ "$PACKAGE_VERSION" = latest ]; then
        # First install, or a repair: takes the newest stable release uv resolves.
        if uv_tool_install --prerelease disallow ${repair:+--reinstall} "$REQ" \
            && PACKAGE_VERSION="$(installed_version)" && [ -n "$PACKAGE_VERSION" ]; then
            log "system install ready: $PACKAGE_VERSION at $HARNESS_BIN"
            return 0
        fi
        fail 1 "could not install the latest $PACKAGE, or $HARNESS_BIN doesn't report a version"
    fi
    # A different version replaces the installed one without --force.
    if uv_tool_install ${refresh:+--refresh-package "$PACKAGE"} ${repair:+--reinstall} "$REQ" \
        && [ "$(installed_version)" = "$PACKAGE_VERSION" ]; then
        log "system install ready: $PACKAGE_VERSION at $HARNESS_BIN"
        return 0
    fi
    if [ -n "$prev" ]; then
        # uv resolves before replacing, so a failed resolve leaves $prev in place.
        if [ "$(installed_version)" = "$prev" ]; then
            log "kept the installed $prev"
        elif uv_tool_install --force --reinstall "$PACKAGE==$prev" && [ "$(installed_version)" = "$prev" ]; then
            log "restored the previous $prev"
        else
            log "error: could not restore the previous $prev" >&2
        fi
    fi
    fail 1 "could not install $REQ, or $HARNESS_BIN doesn't report $PACKAGE_VERSION"
}

# ---------------------------------------------------------------------------
# Per-user setup: a credentials file and `arize-harness setup` for each user.
# ---------------------------------------------------------------------------

# Prints "name<TAB>home" for each real account: UID >= 501, not _-prefixed, a shell other than false/nologin, a home folder.
# Returns 1 if dscl cannot list accounts, or 2 if it cannot read one (the rest are still printed).
list_users() {
    local accounts name uid home shell
    accounts="$(dscl . -list /Users UniqueID)" || return 1
    printf '%s\n' "$accounts" | {
        incomplete=0
        while read -r name uid; do
            case "$name" in "" | _*) continue ;; esac
            case "$uid" in "" | *[!0-9]*) continue ;; esac
            [ "$uid" -ge 501 ] || continue
            shell="$(dscl . -read "/Users/$name" UserShell 2>/dev/null)" || { incomplete=1; continue; }
            shell="$(printf '%s\n' "$shell" | sed -n 's/^UserShell: *//p')"
            case "$shell" in "" | */false | */nologin) continue ;; esac
            home="$(dscl . -read "/Users/$name" NFSHomeDirectory 2>/dev/null)" || { incomplete=1; continue; }
            # A value with spaces comes on the next line, indented by one space.
            home="$(printf '%s\n' "$home" | sed -e '1s/^NFSHomeDirectory://' -e 's/^ //' | tr -d '\n')"
            [ -n "$home" ] && [ -d "$home" ] || continue
            printf '%s\t%s\n' "$name" "$home"
        done
        [ "$incomplete" = 0 ] || exit 2
    }
}

# Sets IRU_EMAIL and IRU_USER, the one account it goes to, from the plist and list_users output $1.
pick_iru_user() {
    IRU_EMAIL=""
    IRU_USER=""
    [ -f "$EMAIL_PLIST" ] || return 0
    IRU_EMAIL="$("$PLISTBUDDY" -c "Print :EMAIL" "$EMAIL_PLIST" 2>/dev/null)" || IRU_EMAIL=""
    [ -n "$IRU_EMAIL" ] || return 0
    # The plist's USERNAME is the Iru username, not a macOS short name, so only a lone account qualifies.
    local count
    count="$(printf '%s\n' "$1" | grep -c .)"
    if [ "$count" = 1 ]; then
        IRU_USER="${1%%$(printf '\t')*}"
    elif [ "$count" -gt 1 ]; then
        log "not using the Iru email: $count user accounts, so the assigned user is unknown"
    fi
}

# Prints user $1's email, or nothing. The map file wins; then the Iru email for IRU_USER only.
email_for() {
    local email=""
    if [ -n "$EMAIL_MAP_FILE" ]; then
        email="$(awk -v user="$1" '{ sub(/\r$/, "") } /^[ \t]*(#|$)/ { next } $1 == user { print $2; exit }' "$EMAIL_MAP_FILE")"
    fi
    if [ -z "$email" ] && [ -n "$IRU_USER" ] && [ "$1" = "$IRU_USER" ]; then
        email="$IRU_EMAIL"
    fi
    [ -z "$email" ] || echo "$email"
}

# True if $1 has one @, not at either end, and no quote or backslash.
usable_email() {
    case "$1" in
        *"'"* | *\\* | @* | *@ | *@*@*) return 1 ;;
        *@*) return 0 ;;
    esac
    return 1
}

# Writes user $1's credentials file for email $2 unless it is already current.
write_credentials() {
    local user="$1" email="$2"
    local file="$CREDENTIALS_DIR/$user.env" tmp="$CREDENTIALS_DIR/.$user.env.new"
    rm -f "$tmp"
    # Staged in the root-only credentials folder, where uninstall.sh finds it if this run is killed.
    (
        # Chained with &&: set -e has no effect in a subshell tested by ||.
        umask 077 && exec >"$tmp" \
            && echo "ARIZE_BACKEND=arize" \
            && echo "ARIZE_API_KEY='$API_KEY'" \
            && echo "ARIZE_SPACE_ID='$SPACE_ID'" \
            && { [ -z "$OTLP_ENDPOINT" ] || echo "ARIZE_OTLP_ENDPOINT='$OTLP_ENDPOINT'"; } \
            && echo "ARIZE_USER_ID='$email'" \
            && { [ -z "$LOG_PROMPTS" ] || echo "ARIZE_LOG_PROMPTS='$LOG_PROMPTS'"; } \
            && { [ -z "$LOG_TOOL_DETAILS" ] || echo "ARIZE_LOG_TOOL_DETAILS='$LOG_TOOL_DETAILS'"; } \
            && { [ -z "$LOG_TOOL_CONTENT" ] || echo "ARIZE_LOG_TOOL_CONTENT='$LOG_TOOL_CONTENT'"; }
    ) || { rm -f "$tmp"; return 1; }
    if [ -f "$file" ] && [ ! -L "$file" ] && cmp -s "$tmp" "$file" \
        && [ "$(stat -f '%Su:%Sg %Lp' "$file")" = "root:wheel 400" ] \
        && [ "$(ls -led "$file" | sed -n 's/^ *[0-9][0-9]*: //p')" = "user:$user allow read" ]; then
        rm -f "$tmp"
        return 0
    fi
    # Owner, mode and ACL go on after the move, which replaces the file; until then only root can read it.
    mv -f "$tmp" "$file" || { rm -f "$tmp"; return 1; }
    chown root:wheel "$file" && chmod 0400 "$file" && chmod -N "$file" && chmod +a "$user allow read" "$file" \
        || return 1
    log "wrote credentials for $user"
}

# Runs `arize-harness setup <harness> -y` as user $1 (home $2) for each listed harness.
setup_harnesses() {
    local user="$1" home="$2" h rc=0
    set -f
    for h in $HARNESS_LIST; do
        if ! (cd "$home" && sudo -H -u "$user" env HOME="$home" ARIZE_ENV_FILE="$CREDENTIALS_DIR/$user.env" \
            "$HARNESS_BIN" setup "$h" -y </dev/null); then
            log "error: setup $h failed for $user" >&2
            rc=1
        fi
    done
    set +f
    return "$rc"
}

# Sets up every real account with an email; returns 1 if any user failed.
setup_users() {
    local users user home email rc=0 found=0 lookup=0
    users="$(list_users)" || lookup=$?
    [ "$lookup" != 1 ] || fail 1 "cannot list user accounts"
    if [ ! -d "$CREDENTIALS_DIR" ]; then
        mkdir -p "$CREDENTIALS_DIR" && chmod 0755 "$CREDENTIALS_DIR" || fail 1 "cannot create $CREDENTIALS_DIR"
    fi
    if [ "$lookup" = 0 ]; then
        pick_iru_user "$users"
    else
        # A missing account could be the only other one, so no account can be the lone one.
        IRU_USER=""
        log "error: cannot read every user account; not using the Iru email" >&2
        rc=1
    fi
    while IFS="$(printf '\t')" read -r user home; do
        [ -n "$user" ] || continue
        found=1
        email="$(email_for "$user")"
        if [ -z "$email" ]; then
            log "skipping $user: no email"
            continue
        fi
        if ! usable_email "$email"; then
            log "error: skipping $user: not a usable email: $email" >&2
            rc=1
            continue
        fi
        if ! write_credentials "$user" "$email"; then
            log "error: cannot write credentials for $user" >&2
            rc=1
            continue
        fi
        setup_harnesses "$user" "$home" || rc=1
    done <<EOF_USERS
$users
EOF_USERS
    [ "$found" = 1 ] || log "no user accounts found"
    return "$rc"
}

main() {
    preflight
    WORK="$(mktemp -d "${TMPDIR:-/tmp}/arize-mdm.XXXXXX")" || fail 1 "cannot create a temp folder"
    stage_uv

    note_missing "$SYSTEM_ROOT/opt" "$SYSTEM_ROOT/usr" "$SYSTEM_ROOT/usr/local" "$ARIZE_DIR" "$ARIZE_DIR/bin" "$TOOL_DIR" "$PYTHON_DIR" "$CACHE_DIR" "$BIN_DIR"
    COMMITTING=1
    install_uv
    system_install
    COMMITTING=0

    # Past the commit window: a user's failure never rolls back the system install.
    setup_users
    exit "$?"
}

main "$@"
