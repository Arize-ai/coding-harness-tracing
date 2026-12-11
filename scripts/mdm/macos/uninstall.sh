#!/bin/bash
# Arize coding harness tracing: MDM uninstall for macOS (Iru Custom Script, runs as root).
# Runs `arize-harness uninstall --all --scope system` as each user, which keeps their own config.json,
# then removes the system config and the system install.
# Exit codes: 0 done, 1 a user's uninstall or a removal failed, 2 bad environment.

# ---------------------------------------------------------------------------
# Settings. IT sets these in the library item; an empty value falls back to
# the environment variable named on the right.
# ---------------------------------------------------------------------------
FORCE=""  # ARIZE_MDM_FORCE: 1 removes the system install even if a user's uninstall failed

: "${FORCE:=${ARIZE_MDM_FORCE:-}}"

set -u

# Set only by tests.
SYSTEM_ROOT="${ARIZE_MDM_SYSTEM_ROOT:-}"
# Removed by `arize-harness uninstall --scope system`; by hand only when the system install is gone.
SYSTEM_CONFIG="$SYSTEM_ROOT/Library/Application Support/Arize/harness/config.json"

# Same paths as install.sh (scripts/smoke-mdm-macos.sh checks they match).
# shellcheck disable=SC2034
{
ARIZE_DIR="$SYSTEM_ROOT/opt/arize"
TOOL_DIR="$ARIZE_DIR/tools"
PYTHON_DIR="$ARIZE_DIR/python"
CACHE_DIR="$ARIZE_DIR/cache"
BIN_DIR="$SYSTEM_ROOT/usr/local/bin"
HARNESS_BIN="$BIN_DIR/arize-harness"
}

LAUNCH_AGENT_LABEL="com.arize.harness"
LAUNCH_AGENT="$SYSTEM_ROOT/Library/LaunchAgents/$LAUNCH_AGENT_LABEL.plist"
LAUNCHCTL="${ARIZE_MDM_LAUNCHCTL:-/bin/launchctl}"

# List only existing GUI domains. No account home or employee mapping is needed.
gui_sessions() {
    local accounts name uid
    accounts="$(dscl . -list /Users UniqueID)" || return 1
    while read -r name uid; do
        case "$name" in _* | "") continue ;; esac
        case "$uid" in *[!0-9]* | "") continue ;; esac
        [ "$uid" -ge 501 ] || continue
        "$LAUNCHCTL" print "gui/$uid" >/dev/null 2>&1 && printf '%s\n' "$uid"
    done <<EOF_ACCOUNTS
$accounts
EOF_ACCOUNTS
    return 0
}

stop_launch_agent() {
    local sessions uid
    rm -f "$LAUNCH_AGENT" || return 1
    sessions="$(gui_sessions)" || return 1
    while read -r uid; do
        [ -n "$uid" ] || continue
        if "$LAUNCHCTL" print "gui/$uid/$LAUNCH_AGENT_LABEL" >/dev/null 2>&1; then
            "$LAUNCHCTL" bootout "gui/$uid/$LAUNCH_AGENT_LABEL" || return 1
        fi
    done <<EOF_SESSIONS
$sessions
EOF_SESSIONS
}

log() { echo "arize-mdm: $*"; }
fail() { log "error: $2" >&2; exit "$1"; }

preflight() {
    [ "$(id -u)" = 0 ] || fail 2 "must run as root"
    [ "$(uname -s)" = Darwin ] || fail 2 "macOS only"
}

# Value of key $2 in record text $1; dscl puts values with spaces on the next line.
record_value() {
    printf '%s\n' "$1" | sed -n -e "/^$2:/{" -e "s/^$2: *//" -e '/./{' -e p -e q -e '}' -e n -e 's/^ //p' -e q -e '}'
}

# Prints "name<TAB>home" for each real account: UID >= 501, not _-prefixed, a login shell, an existing home.
# Returns 1 if dscl cannot list accounts or read an account's record.
list_users() {
    local accounts name uid home shell record
    accounts="$(dscl . -list /Users UniqueID)" || return 1
    printf '%s\n' "$accounts" | while read -r name uid; do
        case "$name" in _* | "") continue ;; esac
        case "$uid" in *[!0-9]* | "") continue ;; esac
        [ "$uid" -ge 501 ] || continue
        record="$(dscl . -read "/Users/$name")" || exit 1
        shell="$(record_value "$record" UserShell)"
        case "$shell" in "" | */false | */nologin) continue ;; esac
        home="$(record_value "$record" NFSHomeDirectory)"
        [ -n "$home" ] && [ -d "$home" ] || continue
        printf '%s\t%s\n' "$name" "$home"
    done
}

system_harness_installed() {
    [ -L "$HARNESS_BIN" ] || return 1
    case "$(readlink "$HARNESS_BIN")" in "$TOOL_DIR"/*) ;; *) return 1 ;; esac
    [ -x "$HARNESS_BIN" ]
}

# Removes each user's hooks, keeping their own config.json; sets FAILED=1 if any fails.
uninstall_users() {
    if ! system_harness_installed; then
        log "no system arize-harness at $HARNESS_BIN; skipping per-user uninstall"
        return 0
    fi
    local name home users
    users="$(list_users)" || fail 1 "cannot list user accounts; nothing removed"
    while IFS="$(printf '\t')" read -r name home; do
        [ -n "$name" ] || continue
        if (cd "$home" && sudo -n -u "$name" -H "$HARNESS_BIN" uninstall --all --scope system) </dev/null; then
            log "uninstalled for $name"
        else
            log "error: uninstall failed for $name" >&2
            FAILED=1
            FAILED_USERS="${FAILED_USERS:+$FAILED_USERS }$name"
        fi
    done <<EOF_USERS
$users
EOF_USERS
}

remove_system_config() {
    if system_harness_installed; then
        "$HARNESS_BIN" uninstall --scope system </dev/null || { log "error: cannot remove the system config" >&2; FAILED=1; }
        return 0
    fi
    [ -e "$SYSTEM_CONFIG" ] || [ -L "$SYSTEM_CONFIG" ] || return 0
    if rm -f "$SYSTEM_CONFIG"; then
        log "removed $SYSTEM_CONFIG"
        rmdir "$(dirname "$SYSTEM_CONFIG")" "$(dirname "$(dirname "$SYSTEM_CONFIG")")" 2>/dev/null
    else
        log "error: cannot remove $SYSTEM_CONFIG" >&2
        FAILED=1
    fi
    return 0
}

remove_system_install() {
    local link
    for link in "$BIN_DIR"/*; do
        [ -L "$link" ] || continue
        case "$(readlink "$link")" in "$TOOL_DIR"/*) rm -f "$link" && log "removed $link" ;; esac
    done
    if [ -e "$ARIZE_DIR" ]; then
        rm -rf "$ARIZE_DIR" || fail 1 "cannot remove $ARIZE_DIR"
        log "removed $ARIZE_DIR"
    fi
}

main() {
    preflight
    FAILED=0
    FAILED_USERS=""
    stop_launch_agent || fail 1 "cannot stop the LaunchAgent; kept shared configuration and runtime"
    uninstall_users
    # The system config lists the harnesses a re-run must retry, so it goes with the install.
    if [ -n "$FAILED_USERS" ] && [ "$FORCE" != 1 ]; then
        fail 1 "kept the system install and config so a re-run can retry $FAILED_USERS; set FORCE=1 (or ARIZE_MDM_FORCE=1) to remove them anyway"
    fi
    remove_system_config
    remove_system_install
    [ -z "$FAILED_USERS" ] || fail 1 "removed the system install; remove the hooks of $FAILED_USERS by hand"
    [ "$FAILED" = 0 ] || fail 1 "finished, but at least one step failed (see above)"
    log "done"
    exit 0
}

main "$@"
