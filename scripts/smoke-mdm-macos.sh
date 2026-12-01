#!/usr/bin/env bash
# MDM install smoke test: runs scripts/mdm/macos/install.sh as real root on a
# fresh Mac, then checks the system install from a normal user. CI's mdm-macos
# job runs this script.
#
#   scripts/smoke-mdm-macos.sh <wheel>
#
# install.sh installs coding-harness-tracing==<version> with uv. UV_FIND_LINKS
# points uv at folders holding <wheel> and deliberately broken builds of it, so
# the same command production runs resolves them locally.
#
#   SMOKE_MDM_FORCE=1   run outside CI
#
# Writes to /opt/arize and /usr/local/bin and leaves the install in place, so it
# only runs in CI or with SMOKE_MDM_FORCE=1, on a throwaway machine.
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
# Every harness install.sh accepts, without the claude alias. copilot isn't one: its hooks are
# per repository, so a per-user MDM setup can't trace it.
HARNESSES="$(sed -n 's/^SUPPORTED_HARNESSES="\(.*\)"$/\1/p' "$SCRIPT" | tr ' ' '\n' | grep -vx claude | xargs)"
[[ -n "$HARNESSES" ]] || die "no SUPPORTED_HARNESSES in $SCRIPT"
BIN=/usr/local/bin/arize-harness
KEY="smoke-mdm-key-never-printed"
VERSION="$(basename "$WHEEL" | cut -d- -f2)"
BROKEN_VERSION="99.0.0"  # the version of the broken builds
work="$(mktemp -d)"
LOG="$work/mdm.log"
trap 'rm -rf "$work"' EXIT
mkdir "$work/links"
cp "$WHEEL" "$work/links/"

installed() { [[ -e /opt/arize ]] || ls /usr/local/bin/arize-* >/dev/null 2>&1; }
installed && die "/opt/arize or /usr/local/bin/arize-* already exists; needs a fresh machine"

# mdm VERSION LINKS [VAR=value ...]: runs install.sh as root for VERSION, resolved from the
# wheels in LINKS, appending its output to $LOG.
mdm() {
    local version="$1" links="$2" rc=0
    shift 2
    echo "--- install.sh PACKAGE_VERSION=$version UV_FIND_LINKS=$links $*" >>"$LOG"
    sudo env ARIZE_API_KEY="$KEY" ARIZE_SPACE_ID=smoke-space \
        ARIZE_MDM_HARNESSES="$HARNESSES" UV_FIND_LINKS="$links" \
        ARIZE_MDM_PACKAGE_VERSION="$version" "$@" /bin/bash "$SCRIPT" >>"$LOG" 2>&1 || rc=$?
    return "$rc"
}

# expect_exit CODE VERSION LINKS [VAR=value ...]
expect_exit() {
    local want="$1" rc=0
    shift
    mdm "$@" || rc=$?
    [[ "$rc" == "$want" ]] || { tail -n 30 "$LOG" >&2; die "install.sh exited $rc, expected $want"; }
}

# broken_links KIND: a folder holding a $BROKEN_VERSION build of $WHEEL that fails to resolve
# (unresolvable), installs but fails to run (crashes), or prints its version and then exits 3
# (lies), next to $WHEEL itself.
broken_links() {
    local kind="$1" tmp="$work/rebuild-$1" out="$work/links-$1" info
    mkdir -p "$tmp" "$out"
    (cd "$tmp" && unzip -q "$WHEEL")
    info="$(ls -d "$tmp"/*.dist-info)"
    mv "$info" "$tmp/coding_harness_tracing-$BROKEN_VERSION.dist-info"
    info="$tmp/coding_harness_tracing-$BROKEN_VERSION.dist-info"
    awk -v v="$BROKEN_VERSION" -v kind="$kind" '
        /^Version: / { print "Version: " v; if (kind == "unresolvable") print "Requires-Dist: arize-mdm-no-such-package"; next }
        { print }' "$info/METADATA" >"$info/METADATA.new"
    mv "$info/METADATA.new" "$info/METADATA"
    case "$kind" in
        crashes) echo 'raise SystemExit(3)' >"$tmp/core/cli.py" ;;
        lies) printf 'import sys\nprint("arize-harness %s")\nsys.exit(3)\n' "$BROKEN_VERSION" >"$tmp/core/cli.py" ;;
    esac
    (cd "$tmp" && zip -qrX "$out/coding_harness_tracing-$BROKEN_VERSION-py3-none-any.whl" .)
    cp "$WHEEL" "$out/"
    echo "$out"
}

reports() { [[ "$("$BIN" --version 2>/dev/null)" == "arize-harness $1" ]]; }

snapshot() {
    {
        find /opt/arize -print0 | xargs -0 stat -f '%N %Su %p %z %m'
        stat -f '%N %Su %p %z %m' /usr/local/bin/arize-*
    } | sort
}

step "a missing input exits 2 and installs nothing"
expect_exit 2 "$VERSION" "$work/links" ARIZE_API_KEY=
installed && die "a missing input left files behind"
expect_exit 2 0.1.0-rc1 "$work/links"
grep -q "PACKAGE_VERSION must be a normalized version" "$LOG" || die "a non-normalized version wasn't rejected"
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

step "install $VERSION"
expect_exit 0 "$VERSION" "$work/links"
[[ "$(stat -f %Su /opt/arize/tools/coding-harness-tracing)" == root ]] || die "the install isn't owned by root"
reports "$VERSION" || die "$BIN --version, run as $(id -un), doesn't report exactly $VERSION"

step "a re-run changes nothing"
before="$(snapshot)"
expect_exit 0 "$VERSION" "$work/links"
grep -q "system install is current" "$LOG" || die "the re-run reinstalled"
[[ "$(snapshot)" == "$before" ]] || die "the re-run changed files"

step "an upgrade that installs but doesn't run exits 1 and restores $VERSION"
expect_exit 1 "$BROKEN_VERSION" "$(broken_links crashes)"
grep -q "restored the previous $VERSION" "$LOG" || die "the previous version wasn't restored"
reports "$VERSION" || die "after the failed upgrade, $BIN doesn't report $VERSION"

step "an upgrade whose --version prints the version but exits non-zero exits 1 and restores $VERSION"
before_log="$(wc -l <"$LOG")"
expect_exit 1 "$BROKEN_VERSION" "$(broken_links lies)"
tail -n +"$((before_log + 1))" "$LOG" | grep -q "restored the previous $VERSION" || die "the previous version wasn't restored"
reports "$VERSION" || die "after the failed upgrade, $BIN doesn't report $VERSION"

step "the API key is never printed"
grep -qF "$KEY" "$LOG" && die "install.sh printed the API key"

step "all checks passed"
