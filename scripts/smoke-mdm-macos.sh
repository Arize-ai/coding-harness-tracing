#!/usr/bin/env bash
# MDM smoke test: runs scripts/mdm/macos/install.sh as real root on a fresh Mac,
# with a stand-in for the Arize MDM profile's plist. Checks the system install, the
# system config, GUI LaunchAgent and per-user synchronization. Runs uninstall.sh
# and checks nothing is left. CI's mdm-macos job runs this script.
#
#   scripts/smoke-mdm-macos.sh <wheel>
#
# install.sh installs coding-harness-tracing==<version> with uv. UV_FIND_LINKS
# points uv at folders holding <wheel> and deliberately broken builds of it, so
# the same command production runs resolves them locally.
#
#   SMOKE_MDM_FORCE=1   run outside CI
#
# Writes to /opt/arize, /usr/local/bin and /Library, creates user accounts and
# leaves them all in place, so it only runs in CI or with SMOKE_MDM_FORCE=1, on a
# throwaway machine.
set -euo pipefail

die() { echo "smoke-mdm: FAIL: $*" >&2; exit 1; }
step() { echo; echo "smoke-mdm: $*"; }

[[ $# == 1 ]] || { echo "usage: scripts/smoke-mdm-macos.sh <wheel>" >&2; exit 2; }
WHEEL="$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"
[[ -f "$WHEEL" && "$WHEEL" == *.whl ]] || { echo "smoke-mdm: not a wheel: $1" >&2; exit 2; }
[[ "$(uname -s)" == Darwin ]] || { echo "smoke-mdm: macOS only" >&2; exit 2; }
[[ -n "${CI:-}${SMOKE_MDM_FORCE:-}" ]] ||
    { echo "smoke-mdm: writes to /opt and /usr/local/bin; run in CI or set SMOKE_MDM_FORCE=1" >&2; exit 2; }
[[ "$(id -u)" != 0 ]] || { echo "smoke-mdm: run as a normal user with sudo, not as root" >&2; exit 2; }
sudo -n true 2>/dev/null || { echo "smoke-mdm: needs passwordless sudo" >&2; exit 2; }
runner_uid="$(id -u)"
launchctl print "gui/$runner_uid" >/dev/null 2>&1 ||
    { echo "smoke-mdm: needs an active GUI session to test the real LaunchAgent" >&2; exit 2; }

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SCRIPT="$ROOT/scripts/mdm/macos/install.sh"
UNINSTALL="$ROOT/scripts/mdm/macos/uninstall.sh"
# Every harness install.sh accepts, without the claude alias. copilot isn't one: its hooks are
# per repository, so a per-user MDM setup can't trace it.
HARNESSES="$(sed -n 's/^SUPPORTED_HARNESSES="\(.*\)"$/\1/p' "$SCRIPT" | tr ' ' '\n' | grep -vx claude | xargs)"
[[ -n "$HARNESSES" ]] || die "no SUPPORTED_HARNESSES in $SCRIPT"
BIN=/usr/local/bin/arize-harness
KEY="smoke-mdm-key-never-printed"
NEW_KEY="smoke-mdm-rotated-key-never-printed"
VERSION="$(basename "$WHEEL" | cut -d- -f2)"
BROKEN_VERSION="99.0.0"  # the version of the broken builds
CREDS="/Library/Application Support/Arize/harness"
SYSTEM_CONFIG="$CREDS/config.json"
AGENT=/Library/LaunchAgents/com.arize.harness.plist
USERS="smoke-alice smoke-bob"
ALICE=smoke-alice
BOB=smoke-bob
PY=/opt/arize/tools/coding-harness-tracing/bin/python
work="$(mktemp -d)"
# The checks run as each test user, so they need a copy of the checkout every user can read.
checks="$(mktemp -d /tmp/smoke-mdm-checks.XXXXXX)"
LOG="$work/mdm.log"
PROFILE="$work/profile.plist"  # absent until the "no email source" check has run
gui_path=""
gui_path_present=0
gui_path_changed=0
cleanup() {
    local rc=$?
    trap - EXIT
    if [[ "$gui_path_changed" == 1 ]]; then
        if [[ "$gui_path_present" == 1 ]]; then
            launchctl setenv PATH "$gui_path" || rc=1
        else
            launchctl unsetenv PATH || rc=1
        fi
    fi
    rm -rf "$work" "$checks" || rc=1
    exit "$rc"
}
trap cleanup EXIT
mkdir "$work/links"
cp "$WHEEL" "$work/links/"

installed() { [[ -e /opt/arize ]] || ls /usr/local/bin/arize-* >/dev/null 2>&1; }
installed && die "/opt/arize or /usr/local/bin/arize-* already exists; needs a fresh machine"

email() { echo "$1@example.com"; }

# profile_email [EMAIL]: the profile plist with Email set to EMAIL, or with no Email key.
profile_email() {
    rm -f "$PROFILE"
    plutil -create xml1 "$PROFILE"
    [[ $# == 0 ]] || plutil -insert Email -string "$1" "$PROFILE"
}

# add_user NAME UID: a standard account with a home folder.
add_user() {
    dscl . -read "/Users/$1" >/dev/null 2>&1 && die "user $1 already exists"
    dscl . -list /Users UniqueID | awk -v uid="$2" '$2 == uid { found = 1 } END { exit !found }' &&
        die "UID $2 is taken"
    sudo dscl . -create "/Users/$1"
    sudo dscl . -create "/Users/$1" UserShell /bin/zsh
    sudo dscl . -create "/Users/$1" UniqueID "$2"
    sudo dscl . -create "/Users/$1" PrimaryGroupID 20
    sudo dscl . -create "/Users/$1" NFSHomeDirectory "/Users/$1"
    sudo createhomedir -c -u "$1" >/dev/null
}

# as_user USER CMD...: runs CMD as USER from their home folder, with their HOME.
as_user() {
    local user="$1"
    shift
    sudo -H -u "$user" /usr/bin/env PATH="$checks/clients:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
        /bin/sh -c 'cd "$HOME" && exec "$@"' sh "$@"
}
check_as() { local user="$1"; shift; as_user "$user" "$PY" -I -B "$checks/scripts/smoke_wheel_check.py" "$@"; }
# system_value KEY: KEY (a plutil key path) in the system config.
system_value() { sudo plutil -extract "$1" raw -o - "$SYSTEM_CONFIG"; }

# mdm VERSION LINKS [VAR=value ...]: runs install.sh as root for VERSION, resolved from the
# wheels in LINKS, appending its output to $LOG.
mdm() {
    local version="$1" links="$2" rc=0
    shift 2
    local overrides="" kv
    for kv in "$@"; do overrides="$overrides ${kv%%=*}=..."; done  # values may be keys
    echo "--- install.sh PACKAGE_VERSION=$version UV_FIND_LINKS=$links$overrides" >>"$LOG"
    sudo env ARIZE_API_KEY="$KEY" ARIZE_SPACE_ID=smoke-space \
        ARIZE_MDM_HARNESSES="$HARNESSES" UV_FIND_LINKS="$links" \
        ARIZE_MDM_PROFILE_PLIST="$PROFILE" ARIZE_MDM_PACKAGE_VERSION="$version" "$@" /bin/bash "$SCRIPT" >>"$LOG" 2>&1 \
        || rc=$?
    return "$rc"
}

# expect_exit CODE VERSION LINKS [VAR=value ...]
expect_exit() {
    local want="$1" rc=0
    shift
    mdm "$@" || rc=$?
    [[ "$rc" == "$want" ]] || { tail -n 30 "$LOG" >&2; die "install.sh exited $rc, expected $want"; }
}

# expect_uninstall CODE: runs uninstall.sh as root, appending its output to $LOG.
expect_uninstall() {
    local rc=0
    echo "--- uninstall.sh" >>"$LOG"
    sudo /bin/bash "$UNINSTALL" >>"$LOG" 2>&1 || rc=$?
    [[ "$rc" == "$1" ]] || { tail -n 30 "$LOG" >&2; die "uninstall.sh exited $rc, expected $1"; }
}

# broken_links KIND [VERSION]: a folder holding a VERSION (default $BROKEN_VERSION) build of
# $WHEEL that fails to resolve (unresolvable), installs but fails to run (crashes), prints its
# version and then exits 3 (lies), or works (works), next to $WHEEL itself.
broken_links() {
    local kind="$1" version="${2:-$BROKEN_VERSION}" info
    local tmp="$work/rebuild-$kind-$version" out="$work/links-$kind-$version"
    mkdir -p "$tmp" "$out"
    (cd "$tmp" && unzip -q "$WHEEL")
    info="$(ls -d "$tmp"/*.dist-info)"
    mv "$info" "$tmp/coding_harness_tracing-$version.dist-info"
    info="$tmp/coding_harness_tracing-$version.dist-info"
    awk -v v="$version" -v kind="$kind" '
        /^Version: / { print "Version: " v; if (kind == "unresolvable") print "Requires-Dist: arize-mdm-no-such-package"; next }
        { print }' "$info/METADATA" >"$info/METADATA.new"
    mv "$info/METADATA.new" "$info/METADATA"
    case "$kind" in
        crashes) echo 'raise SystemExit(3)' >"$tmp/core/cli.py" ;;
        lies) printf 'import sys\nprint("arize-harness %s")\nsys.exit(3)\n' "$version" >"$tmp/core/cli.py" ;;
        works) printf 'version = __version__ = "%s"\n' "$version" >"$tmp/core/_version.py" ;;
    esac
    (cd "$tmp" && zip -qrX "$out/coding_harness_tracing-$version-py3-none-any.whl" .)
    cp "$WHEEL" "$out/"
    echo "$out"
}

reports() { [[ "$("$BIN" --version 2>/dev/null)" == "arize-harness $1" ]]; }

# new_log: the lines install.sh logged since the last mark_log.
mark_log() { log_mark="$(wc -l <"$LOG")"; }
new_log() { tail -n +"$((log_mark + 1))" "$LOG"; }

# hook_files: each file holding $ALICE's hook entries, one per line.
hook_files() { check_as "$ALICE" hook-files $HARNESSES; }

# Every file and link of the install and of $ALICE's setup, with owner, mode, size and mtime; logs left out.
snapshot() {
    local paths=(/opt/arize /usr/local/bin/arize-* "$CREDS") file
    sudo test -e "/Users/$ALICE/.arize" && paths+=("/Users/$ALICE/.arize")
    while IFS= read -r file; do paths+=("$file"); done < <(hook_files)
    sudo find "${paths[@]}" \
        -path '*/.arize/harness/logs' -prune -o \( -type f -o -type l \) -print0 |
        sudo xargs -0 stat -f '%N%t%Su %p %z %m' | sort
}


cp -R "$ROOT/core" "$ROOT/tracing" "$ROOT/scripts" "$checks/"
chmod -R a+rX "$checks"

# Setup probes Codex compatibility, but this test does not run model tasks.
# Share a version-only client with the GUI agent and future test accounts.
mkdir "$checks/clients" || die "could not create fake client directory"
printf '#!/bin/sh\n[ "$#" = 1 ] && [ "$1" = --version ] || exit 2\nprintf "codex-cli 0.179.0\\n"\n' \
    >"$checks/clients/codex" || die "could not write fake Codex client"
chmod a+rx "$checks/clients" "$checks/clients/codex" || die "could not make fake Codex executable"
export PATH="$checks/clients:$PATH"
# getenv succeeds even when a variable is absent. Check only the domain's own
# environment block, not environment entries inside individual services.
gui_path_present="$(launchctl print "gui/$runner_uid" | awk '
    /^\tenvironment = \{$/ { inside = 1; seen = 1; next }
    inside && /^\t}$/ { inside = 0 }
    inside && /^\t\tPATH =>/ { found = 1 }
    END { if (!seen) exit 1; print found ? 1 : 0 }
')" || die "could not read the GUI environment"
if [[ "$gui_path_present" == 1 ]]; then
    gui_path="$(launchctl getenv PATH)" || die "could not read the GUI search path"
fi
gui_path_changed=1
launchctl setenv PATH "$checks/clients:${gui_path:-/usr/bin:/bin:/usr/sbin:/sbin}" ||
    die "could not expose the fake Codex client to the GUI agent"

step "uninstall.sh uses install.sh's paths"
paths() { sed -n -E 's/ *#.*$//; /^(ARIZE_DIR|TOOL_DIR|PYTHON_DIR|CACHE_DIR|BIN_DIR|HARNESS_BIN)=/p' "$1" | sort; }
[[ "$(paths "$SCRIPT")" == "$(paths "$UNINSTALL")" ]] || die "uninstall.sh's paths differ from install.sh's"
[[ "$(paths "$UNINSTALL" | wc -l | tr -d ' ')" == 6 ]] || die "uninstall.sh is missing a path"

step "a missing input exits 2 and installs nothing"
expect_exit 2 "$VERSION" "$work/links" ARIZE_API_KEY=
installed && die "a missing input left files behind"
expect_exit 2 "$VERSION" "$work/links"
grep -q "no email source" "$LOG" || die "a missing profile wasn't reported"
installed && die "a missing profile left files behind"
profile_email "$(email "$ALICE")"
expect_exit 2 0.1.0-rc1 "$work/links"
grep -q 'PACKAGE_VERSION must be "latest" or a normalized version' "$LOG" || die "a non-normalized version wasn't rejected"
installed && die "a non-normalized version left files behind"

step "a uv that doesn't match the pinned checksum exits 1 and installs nothing"
case "$(uname -m)" in arm64) target=aarch64-apple-darwin ;; *) target=x86_64-apple-darwin ;; esac
curl -fsSL --retry 3 -o "$work/uv.tar.gz" "https://github.com/astral-sh/uv/releases/download/0.13.5/uv-$target.tar.gz"
printf x >>"$work/uv.tar.gz"
expect_exit 1 "$VERSION" "$work/links" ARIZE_MDM_UV_SOURCE="$work/uv.tar.gz"
grep -q "uv checksum mismatch" "$LOG" || die "no checksum mismatch reported"
installed && die "a bad uv left files behind"

step "a failed first install exits 1 and leaves nothing"
expect_exit 1 "$BROKEN_VERSION" "$(broken_links unresolvable)"
installed && die "a failed first install left files behind"

step "a profile Email Iru didn't fill in exits 1 and sets up nobody"
profile_email '$EMAIL'
mark_log
expect_exit 1 "$VERSION" "$work/links" ARIZE_MDM_HARNESSES=claude-code
new_log | grep -qF 'Email is $EMAIL, not an address' || die "the unfilled Email wasn't reported"
new_log | grep -q "error: no email" || die "the missing email wasn't reported as an error"
installed && die "invalid email installed shared components"
sudo test -e "$SYSTEM_CONFIG" && die "the system config was written for an unfilled Email"

step "a profile with no Email exits 1 and sets up nobody"
profile_email
mark_log
expect_exit 1 "$VERSION" "$work/links" ARIZE_MDM_HARNESSES=claude-code
new_log | grep -q "no Email in $PROFILE" || die "the missing Email wasn't reported"
sudo test -e "$SYSTEM_CONFIG" && die "the system config was written with no Email"

step "an unusable profile Email exits 1 and sets up nobody"
profile_email "it's@example.com"
mark_log
expect_exit 1 "$VERSION" "$work/links" ARIZE_MDM_HARNESSES=claude-code
new_log | grep -q "not a usable email" || die "the unusable Email wasn't reported"
sudo test -e "$SYSTEM_CONFIG" && die "the system config was written for an unusable Email"

step "install $VERSION before the employee accounts exist"
profile_email "$(email "$ALICE")"
expect_exit 0 "$VERSION" "$work/links"
[[ "$(stat -f %Su /opt/arize/tools/coding-harness-tracing)" == root ]] || die "the install is not owned by root"
reports "$VERSION" || die "the shared command does not report $VERSION"
sudo test -f "$AGENT" || die "the global LaunchAgent is missing"
[[ "$(sudo stat -f '%Su:%Sg %Lp' "$AGENT")" == "root:wheel 644" ]] || die "the LaunchAgent ownership or mode is wrong"
[[ "$(plutil -extract LimitLoadToSessionType raw -o - "$AGENT")" == Aqua ]] || die "the LaunchAgent is not GUI-only"
[[ "$(plutil -extract StartInterval raw -o - "$AGENT")" == 900 ]] || die "the LaunchAgent interval is wrong"
sudo test -e "/Users/$ALICE/.arize" && die "installation created an employee home"

step "the real LaunchAgent completes setup in the runner GUI session"
sudo launchctl print "gui/$runner_uid/com.arize.harness" >/dev/null || die "the runner's agent is not loaded"
ready=0
for attempt in {1..60}; do
    if "$PY" -I -c '
import json, pathlib, sys
state = json.loads(pathlib.Path.home().joinpath(".arize/harness/state/mdm.json").read_text())
policy = json.loads(pathlib.Path("/Library/Application Support/Arize/harness/config.json").read_text())
current = pathlib.Path("/Library/Application Support/Arize/harness/config.json").stat().st_mtime_ns
sys.exit(0 if state["revision"] == current and set(state["harnesses"]) == set(policy["harnesses"]) and all(v == "ready" for v in state["harnesses"].values()) else 1)
' >/dev/null 2>&1; then ready=1; break; fi
    sleep 1
done
[[ "$ready" == 1 ]] || die "the existing GUI agent did not finish setup"

step "shared config: root:wheel 0644, readable but not writable by local users"
[[ "$(sudo stat -f '%Su:%Sg %Lp' "$SYSTEM_CONFIG")" == "root:wheel 644" ]] || die "the shared config mode is wrong"
[[ -z "$(ls -led "$SYSTEM_CONFIG" | sed -n 's/^ *[0-9][0-9]*: //p')" ]] || die "the shared config has an ACL"
cat "$SYSTEM_CONFIG" >/dev/null || die "the runner cannot read the system config"
[[ "$(system_value user_id)" == "$(email "$ALICE")" ]] || die "the shared email is wrong"
for h in $HARNESSES; do
    [[ "$(system_value "harnesses.$h.project_name")" == "$h/$(email "$ALICE")" ]] || die "the $h project is wrong"
done

step "future accounts use the same setup command without a username in policy"
uid=5001
for user in $USERS; do
    add_user "$user" "$uid"
    uid=$((uid + 1))
    as_user "$user" cat "$SYSTEM_CONFIG" >/dev/null || die "$user cannot read shared config"
    as_user "$user" test -w "$SYSTEM_CONFIG" && die "$user can write shared config"
    # These test accounts have no WindowServer login. Execute the exact job command
    # as each real user; the launchctl unit tests cover future GUI-domain loading.
    as_user "$user" "$BIN" setup --scope system --sync -y >>"$LOG" 2>&1 || die "sync failed for $user"
    check_as "$user" entries "$BIN" $HARNESSES || die "$user has incomplete hooks"
    sudo test -e "/Users/$user/.arize/harness/config.json" && die "sync wrote a personal config"
done
check_as "$ALICE" claude-turn "$BIN" || die "Claude hooks logged no dry-run span"

step "personal configuration remains intact while managed configuration takes priority"
as_user "$BOB" /bin/sh -c 'echo "{\"user_id\":\"personal\"}" >.arize/harness/config.json'
as_user "$BOB" "$BIN" setup --scope system --sync -y >>"$LOG" 2>&1 || die "personal config blocked managed setup"
[[ "$(sudo plutil -extract user_id raw -o - "/Users/$BOB/.arize/harness/config.json")" == personal ]] || die "personal config changed"
as_user "$BOB" "$BIN" status --json >"$work/bob-status.json" || die "Bob status failed"
[[ "$(plutil -extract config_in_use raw -o - "$work/bob-status.json")" == "$SYSTEM_CONFIG" ]] || die "personal config hides system config"

step "a re-run changes nothing"
before="$(snapshot)"
expect_exit 0 "$VERSION" "$work/links"
grep -q "system install is current" "$LOG" || die "the re-run reinstalled"
after="$(snapshot)"
if [[ "$after" != "$before" ]]; then
    diff <(echo "$before") <(echo "$after") || true
    die "the re-run changed files"
fi

step "a new key changes only the system config"
before="$(snapshot)"
expect_exit 0 "$VERSION" "$work/links" ARIZE_API_KEY="$NEW_KEY"
after="$(snapshot)"
[[ "$(cut -f1 <<<"$before")" == "$(cut -f1 <<<"$after")" ]] || die "the new key added or removed files"
changed="$({ diff <(echo "$before") <(echo "$after") || [ $? -eq 1 ]; } | sed -n 's/^> //p' | cut -f1 | sort)"
[[ "$changed" == "$SYSTEM_CONFIG" ]] || die "the new key changed: $changed"
[[ "$(system_value api_key)" == "$NEW_KEY" ]] || die "the system config's key wasn't replaced"

step "an upgrade that installs but doesn't run exits 1 and restores $VERSION"
expect_exit 1 "$BROKEN_VERSION" "$(broken_links crashes)"
grep -q "restored the previous $VERSION" "$LOG" || die "the previous version wasn't restored"
reports "$VERSION" || die "after the failed upgrade, $BIN doesn't report $VERSION"

step "an upgrade whose --version prints the version but exits non-zero exits 1 and restores $VERSION"
before_log="$(wc -l <"$LOG")"
expect_exit 1 "$BROKEN_VERSION" "$(broken_links lies)"
tail -n +"$((before_log + 1))" "$LOG" | grep -q "restored the previous $VERSION" || die "the previous version wasn't restored"
reports "$VERSION" || die "after the failed upgrade, $BIN doesn't report $VERSION"

# Stable versions above anything on PyPI, so "latest" resolves to these builds.
LATEST_VERSION="98.0.0"
latest="$work/links-latest"
mkdir -p "$latest"
cp "$(broken_links works "$LATEST_VERSION")"/*.whl "$(broken_links works 99.0.0rc1)"/*.whl "$latest/"
# Only a pre-release: $WHEEL itself is stable when CI builds a stable tag.
rc_only="$work/links-rc-only"
mkdir -p "$rc_only"
cp "$work/links-works-99.0.0rc1/coding_harness_tracing-99.0.0rc1-py3-none-any.whl" "$rc_only/"
# A local index serving only that pre-release: replaces PyPI, where UV_FIND_LINKS only adds to it.
mkdir -p "$rc_only/simple/coding-harness-tracing"
echo '<a href="../../coding_harness_tracing-99.0.0rc1-py3-none-any.whl">coding_harness_tracing-99.0.0rc1-py3-none-any.whl</a>' \
    >"$rc_only/simple/coding-harness-tracing/index.html"

step "latest installs the newest stable release, skipping pre-releases"
expect_exit 0 latest "$latest"
reports "$LATEST_VERSION" || die "latest didn't install $LATEST_VERSION"

step "a latest re-run changes nothing"
before="$(snapshot)"
mark_log
expect_exit 0 latest "$latest"
new_log | grep -q "system install is current: $LATEST_VERSION" || die "the latest re-run reinstalled"
[[ "$(snapshot)" == "$before" ]] || die "the latest re-run changed files"

step "latest with the index unreachable warns, exits 0 and keeps $LATEST_VERSION"
mark_log
expect_exit 0 latest "$latest" ARIZE_MDM_PACKAGE_INDEX=http://127.0.0.1:9/simple
new_log | grep -q "could not resolve the latest .*; kept $LATEST_VERSION" || die "offline latest didn't warn"
reports "$LATEST_VERSION" || die "offline latest changed the installed version"

step "latest that resolves older than the installed $LATEST_VERSION warns and keeps it"
mark_log
expect_exit 0 latest "$(broken_links works 97.0.0)"
new_log | grep -q "is older than the installed $LATEST_VERSION; kept $LATEST_VERSION" || die "latest didn't refuse the downgrade"
reports "$LATEST_VERSION" || die "latest downgraded $LATEST_VERSION"

# remove_tool: drops the system install's tool and links, keeping uv and its Python.
remove_tool() { sudo rm -rf /opt/arize/tools/coding-harness-tracing /usr/local/bin/arize-[a-z]*; }

step "latest repairs an install whose --version fails"
echo 'raise SystemExit(3)' | sudo tee "$(dirname "$PY")/../lib/python3.12/site-packages/core/cli.py" >/dev/null
reports "$LATEST_VERSION" && die "the broken install still reports a version"
mark_log
expect_exit 0 latest "$latest"
new_log | grep -q "system install ready: $LATEST_VERSION" || die "latest didn't reinstall the broken install"
reports "$LATEST_VERSION" || die "after the repair, $BIN doesn't report $LATEST_VERSION"

step "latest with no stable release exits 1 and installs nothing"
remove_tool
expect_exit 1 latest "$rc_only" ARIZE_MDM_PACKAGE_INDEX="file://$rc_only/simple"
[[ -e /opt/arize/tools/coding-harness-tracing || -e "$BIN" ]] && die "latest with only pre-releases installed something"

step "latest on a Mac with no install installs the newest stable release"
mark_log
expect_exit 0 latest "$latest"
new_log | grep -q "system install ready: $LATEST_VERSION" || die "the first latest install didn't report $LATEST_VERSION"
reports "$LATEST_VERSION" || die "the first latest install didn't install $LATEST_VERSION"

step "a latest that installs but doesn't run exits 1 and restores $LATEST_VERSION"
cp "$work/links-crashes-$BROKEN_VERSION/coding_harness_tracing-$BROKEN_VERSION-py3-none-any.whl" "$latest/"
mark_log
expect_exit 1 latest "$latest"
new_log | grep -q "restored the previous $LATEST_VERSION" || die "latest didn't restore $LATEST_VERSION"
reports "$LATEST_VERSION" || die "after the failed latest, $BIN doesn't report $LATEST_VERSION"

POST_VERSION="$LATEST_VERSION.post1"
step "latest upgrades $LATEST_VERSION to its post-release $POST_VERSION"
mark_log
expect_exit 0 latest "$(broken_links works "$POST_VERSION")"
new_log | grep -q "system install ready: $POST_VERSION" || die "latest didn't upgrade to $POST_VERSION"
reports "$POST_VERSION" || die "after the post-release upgrade, $BIN doesn't report $POST_VERSION"

step "a failed user uninstall keeps the system config and install, and a retry removes the hooks"
cursor_hooks="/Users/$ALICE/.cursor/hooks.json"
sudo test -f "$cursor_hooks" || die "$ALICE has no $cursor_hooks to make unwritable"
sudo chflags uchg "$cursor_hooks"
expect_uninstall 1
sudo chflags nouchg "$cursor_hooks"
sudo test -f "$SYSTEM_CONFIG" || die "a failed uninstall removed $SYSTEM_CONFIG"
installed || die "a failed uninstall removed the system install"
expect_uninstall 0
sudo grep -qF "$BIN" "$cursor_hooks" && die "the retry left $ALICE's Cursor hook"
expect_exit 0 "$POST_VERSION" "$work/links-works-$POST_VERSION"
as_user "$ALICE" "$BIN" setup --scope system --sync -y >>"$LOG" 2>&1 || die "sync after reinstall failed"
check_as "$ALICE" entries "$BIN" $HARNESSES || die "the reinstall didn't restore $ALICE's hooks"

step "policy removal cleans old registrations and can be reversed"
expect_exit 0 "$POST_VERSION" "$work/links-works-$POST_VERSION" ARIZE_MDM_HARNESSES=claude-code
[[ "$(sudo "$PY" -c 'import json; from pathlib import Path; print(len(json.loads(Path("/Library/Application Support/Arize/harness/config.json").read_text())["harnesses"]))')" == 1 ]] || die "obsolete policy entries remain"
for user in $USERS; do
    as_user "$user" "$BIN" setup --scope system --sync -y >>"$LOG" 2>&1 || die "policy cleanup failed"
    sudo grep -qF "$BIN" "/Users/$user/.cursor/hooks.json" && die "disabled Cursor hooks remain"
done
expect_exit 0 "$POST_VERSION" "$work/links-works-$POST_VERSION"
for user in $USERS; do
    as_user "$user" "$BIN" setup --scope system --sync -y >>"$LOG" 2>&1 || die "policy repair failed"
done

step "uninstall removes every user's setup, the system config and the system install, keeping a user's own config"
my_hooks="$(hook_files)"
[[ -n "$my_hooks" ]] || die "$ALICE has no hook files before uninstall"
as_user "$BOB" /bin/sh -c 'mkdir -p .arize/harness && echo "{}" >.arize/harness/config.json'
expect_uninstall 0
sudo test -f "/Users/$BOB/.arize/harness/config.json" || die "uninstall removed $BOB's own config.json"
sudo rm -rf "/Users/$BOB/.arize"
sudo test -e "/Users/$ALICE/.arize/harness" && die "$ALICE's ~/.arize/harness is left"
while IFS= read -r file; do
    sudo grep -qF "$BIN" "$file" 2>/dev/null && die "$file still has a hook that runs $BIN"
done <<<"$my_hooks"
sudo test -e "$CREDS" && die "$CREDS is left"
installed && die "the system install is left"
sudo test -e "$AGENT" && die "the LaunchAgent registration is left"
sudo launchctl print "gui/$runner_uid/com.arize.harness" >/dev/null 2>&1 && die "the GUI job is still loaded"

step "a second uninstall exits 0"
expect_uninstall 0
grep -q "skipping per-user uninstall" "$LOG" || die "the second uninstall didn't skip the users"

step "the API key is never printed"
grep -qF -e "$KEY" -e "$NEW_KEY" "$LOG" && die "install.sh printed the API key"

step "all checks passed"
