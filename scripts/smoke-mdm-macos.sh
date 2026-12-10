#!/usr/bin/env bash
# MDM smoke test: runs scripts/mdm/macos/install.sh as real root on a fresh Mac,
# with a stand-in for the Arize MDM profile's plist. Checks the system install, the
# system config and the setup of the account named in LocalUsername, while other
# accounts stay unchanged. Last, runs uninstall.sh and
# checks nothing is left. CI's mdm-macos job runs this script.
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
USERS="smoke-alice smoke-bob"
ALICE=smoke-alice
BOB=smoke-bob
PY=/opt/arize/tools/coding-harness-tracing/bin/python
work="$(mktemp -d)"
# The checks run as each test user, so they need a copy of the checkout every user can read.
checks="$(mktemp -d /tmp/smoke-mdm-checks.XXXXXX)"
LOG="$work/mdm.log"
PROFILE="$work/profile.plist"  # absent until the "no email source" check has run
trap 'rm -rf "$work" "$checks"' EXIT
mkdir "$work/links"
cp "$WHEEL" "$work/links/"

installed() { [[ -e /opt/arize ]] || ls /usr/local/bin/arize-* >/dev/null 2>&1; }
installed && die "/opt/arize or /usr/local/bin/arize-* already exists; needs a fresh machine"

email() { echo "$1@example.com"; }

# profile_email [EMAIL]: the profile plist with Email set to EMAIL, or with no Email key.
profile_email() {
    rm -f "$PROFILE"
    plutil -create xml1 "$PROFILE"
    plutil -insert LocalUsername -string "$ALICE" "$PROFILE"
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
    sudo -H -u "$user" /bin/sh -c 'cd "$HOME" && exec "$@"' sh "$@"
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

step "create the selected account and an unrelated account"
uid=5001
for user in $USERS; do
    add_user "$user" "$uid"
    uid=$((uid + 1))
done

step "an unfilled LocalUsername exits 2 and sets up nobody"
plutil -replace LocalUsername -string '$LOCAL_USERNAME' "$PROFILE"
mark_log
expect_exit 2 "$VERSION" "$work/links"
new_log | grep -q 'invalid LocalUsername' || die "the unfilled LocalUsername wasn't reported"
installed && die "an unfilled LocalUsername installed files"
sudo test -e "$SYSTEM_CONFIG" && die "the system config was written for an unfilled LocalUsername"

step "a profile Email Iru didn't fill in exits 1 and sets up nobody"
profile_email '$EMAIL'
mark_log
expect_exit 1 "$VERSION" "$work/links" ARIZE_MDM_HARNESSES=claude-code
new_log | grep -qF 'Email is $EMAIL, not an address' || die "the unfilled Email wasn't reported"
new_log | grep -q "error: no email" || die "the missing email wasn't reported as an error"
[[ "$(stat -f %Su /opt/arize/tools/coding-harness-tracing)" == root ]] || die "the install isn't owned by root"
reports "$VERSION" || die "$BIN --version, run as $(id -un), doesn't report exactly $VERSION"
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

step "install $VERSION only for LocalUsername, with several accounts present"
profile_email "$(email "$ALICE")"
expect_exit 0 "$VERSION" "$work/links"
sudo test -e "/Users/$ALICE/.arize/harness/config.json" && die "MDM setup wrote $ALICE's user config"
sudo test -e "/Users/$BOB/.arize" && die "MDM setup wrote $BOB's files"
[[ -e "$HOME/.arize" ]] && die "MDM setup wrote the runner's files"

step "system config: root:wheel 0400, readable by $ALICE only"
[[ "$(sudo stat -f '%Su:%Sg %Lp' "$SYSTEM_CONFIG")" == "root:wheel 400" ]] || die "$SYSTEM_CONFIG isn't root:wheel 0400"
[[ "$(ls -led "$SYSTEM_CONFIG" | sed -n 's/^ *[0-9][0-9]*: //p')" == "user:$ALICE allow read" ]] ||
    die "$SYSTEM_CONFIG's ACL isn't read for $ALICE only"
as_user "$ALICE" cat "$SYSTEM_CONFIG" >/dev/null || die "$ALICE can't read $SYSTEM_CONFIG"
as_user "$BOB" cat "$SYSTEM_CONFIG" >/dev/null 2>&1 && die "$BOB can read $SYSTEM_CONFIG"
cat "$SYSTEM_CONFIG" >/dev/null 2>&1 && die "the runner can read $SYSTEM_CONFIG"
[[ "$(system_value user_id)" == "$(email "$ALICE")" ]] || die "the system config's user ID isn't the profile email"
for h in $HARNESSES; do
    [[ "$(system_value "harnesses.$h.project_name")" == "$h/$(email "$ALICE")" ]] ||
        die "the $h project isn't $h/$(email "$ALICE")"
done

step "$ALICE: harness setup"
check_as "$ALICE" entries "$BIN" $HARNESSES || die "$ALICE's hooks don't all run $BIN"
check_as "$ALICE" claude-turn "$BIN" || die "$ALICE's Claude Code hooks logged no dry-run span"

step "a re-run changes nothing"
before="$(snapshot)"
expect_exit 0 "$VERSION" "$work/links"
grep -q "system install is current" "$LOG" || die "the re-run reinstalled"
[[ "$(snapshot)" == "$before" ]] || die "the re-run changed files"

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
check_as "$ALICE" entries "$BIN" $HARNESSES || die "the reinstall didn't restore $ALICE's hooks"

step "an unrelated account that can't be read does not block setup"
mkdir "$work/shim"
printf '#!/bin/bash\ncase "$*" in *"-read /Users/smoke-bob"*) exit 56 ;; esac\nexec /usr/bin/dscl "$@"\n' >"$work/shim/dscl"
chmod +x "$work/shim/dscl"
config_state() { sudo stat -f '%m' "$SYSTEM_CONFIG" && sudo shasum -a 256 "$SYSTEM_CONFIG"; }
before="$(config_state)"
expect_exit 0 "$POST_VERSION" "$work/links-works-$POST_VERSION" PATH="$work/shim:/usr/bin:/bin:/usr/sbin:/sbin"
[[ "$(config_state)" == "$before" ]] || die "an unrelated account changed the system config"

step "an unreadable selected account exits 1 and keeps the system config"
printf '#!/bin/bash\ncase "$*" in *"-read /Users/smoke-alice"*) exit 56 ;; esac\nexec /usr/bin/dscl "$@"\n' >"$work/shim/dscl"
mark_log
expect_exit 1 "$POST_VERSION" "$work/links-works-$POST_VERSION" PATH="$work/shim:/usr/bin:/bin:/usr/sbin:/sbin"
new_log | grep -q "cannot read local account $ALICE" || die "the unreadable selected account wasn't reported"
[[ "$(config_state)" == "$before" ]] || die "the failed lookup changed the system config"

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

step "a second uninstall exits 0"
expect_uninstall 0
grep -q "skipping per-user uninstall" "$LOG" || die "the second uninstall didn't skip the users"

step "the API key is never printed"
grep -qF -e "$KEY" -e "$NEW_KEY" "$LOG" && die "install.sh printed the API key"

step "all checks passed"
