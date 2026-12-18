# macOS MDM deployment

Deploy `arize-harness.mobileconfig` as a system custom profile. Set `Email` to
the assigned employee's email. Iru can fill `$EMAIL` for an assigned device.
The profile writes `/Library/Managed Preferences/com.arize.harness.plist`.
No local username is required. Every eligible GUI account uses the same
employee identity.

The template also includes a macOS 13+ Service Management payload. It enables
and approves only the `com.arize.harness` background job by its exact label.
Deploy it through user-approved MDM before the install script. For older macOS
versions, omit that payload; this implementation's managed-background approval
is tested against the macOS 13+ schema.

Set the API key, space ID, package version, harness list, and optional logging
settings in `install.sh` or its documented environment variables. Deploy the
script as a root custom script on the same devices. Use a recurring schedule,
such as every 15 minutes, so changes to the profile or script inputs reach the
shared configuration.

## Iru setup

1. Upload `arize-harness.mobileconfig` as a Custom Profile and assign it to a
   Blueprint.
2. Add a **Custom Script** library item. Paste `install.sh` into **Audit
   Script** and fill in its settings block (see [Inputs](#inputs)).
3. Set **Execution Frequency** to **Run every 15 min** (or **Run daily**), and
   assign the item to the same Blueprint.

For removal, add a second Custom Script with `uninstall.sh` (see
[Removal and limits](#removal-and-limits)). Use **Run daily** or **Run
on-demand from Self Service**, so a retry or `FORCE=1` can run again.

Iru runs Custom Scripts as root. The scripts' own lines start with
`arize-mdm:`; uv and setup print their own lines too. The API key is never
printed.

## Inputs

Set these in the script's settings block. An empty setting falls back to the
environment variable named next to it.

| Setting | Environment fallback | Required | Default |
| --- | --- | --- | --- |
| `API_KEY` | `ARIZE_API_KEY` | yes | — |
| `SPACE_ID` | `ARIZE_SPACE_ID` | yes | — |
| `OTLP_ENDPOINT` | `ARIZE_OTLP_ENDPOINT` | no | `otlp.arize.com:443` |
| `PACKAGE_VERSION` | `ARIZE_MDM_PACKAGE_VERSION` | yes | — |
| `PACKAGE_INDEX` | `ARIZE_MDM_PACKAGE_INDEX` | no | PyPI |
| `UV_SOURCE` | `ARIZE_MDM_UV_SOURCE` | no | the uv 0.13.5 release from GitHub |
| `HARNESSES` | `ARIZE_MDM_HARNESSES` | yes | — |
| `PROFILE_PLIST` | `ARIZE_MDM_PROFILE_PLIST` | no | `/Library/Managed Preferences/com.arize.harness.plist` |
| `PYTHON_MIRROR` | `UV_PYTHON_INSTALL_MIRROR` | no | uv's default |
| `LOG_PROMPTS` | `ARIZE_LOG_PROMPTS` | no | off |
| `LOG_TOOL_DETAILS` | `ARIZE_LOG_TOOL_DETAILS` | no | off |
| `LOG_TOOL_CONTENT` | `ARIZE_LOG_TOOL_CONTENT` | no | off |

- `PACKAGE_VERSION`: `latest` for the newest stable release, or an exact
  version in its normalized PyPI spelling, such as `0.1.0` or `0.1.0rc1`.
- `PACKAGE_INDEX`: a package index URL for Macs that can't reach pypi.org. uv
  uses it for the package and its dependencies.
- `UV_SOURCE`: a local uv 0.13.5 tarball for the Mac's CPU:
  `uv-aarch64-apple-darwin.tar.gz` (Apple silicon) or
  `uv-x86_64-apple-darwin.tar.gz` (Intel). It must match the SHA-256 pinned in
  the script.
- `HARNESSES`: space- or comma-separated. Accepted: `claude-code` (or
  `claude`), `codex`, `cursor`, `gemini`, `antigravity`, `opencode`, `omp`,
  `kiro`, `devin`.
- `LOG_*`: `true` captures prompt text, tool commands, paths and URLs, or tool
  output.

Example settings block (placeholders):

```bash
API_KEY="<your-arize-api-key>"
SPACE_ID="<your-space-id>"
PACKAGE_VERSION="latest"
HARNESSES="claude-code cursor codex"
```

`uninstall.sh` has one setting: `FORCE` (`ARIZE_MDM_FORCE`). `1` removes the
shared config and runtime even if a user's cleanup failed.

## Device installation

The root script validates all inputs before installation. It installs the
shared runtime and writes the complete requested harness list to
`/Library/Application Support/Arize/harness/config.json`. Disabled harnesses
are removed from that list. It installs
`/Library/LaunchAgents/com.arize.harness.plist` and loads it into existing local
GUI sessions. Future GUI sessions load it at login.

The config and LaunchAgent are `root:wheel 0644`. Shared config directories are
`0755`. All local accounts can read the config, including its API key. Only root
can write it. Per-user ACLs and account membership updates are not required.
Use a credential with the access needed for trace ingestion.

| Condition | Result |
| --- | --- |
| Missing required installer input or profile | Exit 2 before installation. |
| Missing, empty, unfilled, or invalid email | Exit 1 before installation. |
| Package, config, or LaunchAgent deployment fails | Exit 1. MDM can retry. |
| Shared components installed; nobody logged in | Exit 0: device ready, user setup pending. |
| Shared components installed; GUI sessions exist | Exit 0 after job activation. User results are reported separately. |

## User setup

The LaunchAgent runs this command at load, at GUI login, and every 900 seconds:

```sh
/usr/local/bin/arize-harness setup --scope system --sync -y
```

The command runs as the session's user. It accepts regular accounts with UID
501 or higher and a login shell. It reads central policy, reuses existing
harness installers to register or repair hooks, and removes registrations for
previously managed harnesses that are now disabled. It writes only that user's
files. Copilot remains unsupported because its hooks are per repository.

Setup records each attempt before it changes hooks. A failure in one harness
does not prevent the others from being attempted. Failed and partial work
stays recorded for retry. A per-user lock serializes managed setup and removal.
The lock stays at `~/.arize/setup.lock` after uninstall so another process cannot
start a second operation while removal is in progress.

Per-user results are in `~/.arize/harness/state/mdm.json`. The report contains
harness names and outcomes, not credentials. Output is also saved to
`~/.arize/harness/logs/mdm.log`; the log rotates after 1 MB, keeping one prior
file. Both files are private to the user.

Run `arize-harness status --json` as the user to inspect `config_source`,
`config_in_use`, hook registration checks, and `managed_setup.status`:
`pending`, `ready`, or `failed`. A failed managed setup produces status exit 2.
Device installation success does not mean every user has completed setup.

## Reading status

Run `status` as the user, from their home. As root it reads root's own files.

```bash
cd /Users/<user> && sudo -u <user> -H /usr/local/bin/arize-harness status --json
```

| Exit | Meaning |
| --- | --- |
| 0 | Every configured harness is wired up. |
| 1 | Nothing configured. |
| 2 | Hooks missing for at least one harness, the config can't be read, or managed setup failed. Check `~/.arize/harness/logs/mdm.log`. |

## Dry-run check

Before assigning the Blueprint widely, test on one pilot Mac:

1. Check the install run exits 0 and prints `device ready`.
2. Log in as a user, wait for the first sync, and check [status](#reading-status)
   exits 0.
3. As that user, run a harness with spans built but not sent. For Claude Code:

   ```bash
   ARIZE_DRY_RUN=true ARIZE_VERBOSE=true claude
   ```

   Send one prompt, quit, then:

   ```bash
   grep '\[dry-run\] would send span' ~/.arize/harness/logs/claude-code.log
   ```

## Upgrade

With `PACKAGE_VERSION="latest"`, each scheduled run installs a newer stable
release when one exists. Pre-releases are skipped. If the newest release
resolves older than the installed version, or the index can't be reached, the
run warns, keeps the installed version, and continues.

With an exact version, change `PACKAGE_VERSION`; a lower version downgrades.
If the new version fails, the run exits 1 and logs one of these:

| Log line | Meaning |
| --- | --- |
| `kept the installed <version>` | The previous version is still installed: uv failed before replacing it. |
| `restored the previous <version>` | The previous version had been replaced, so it was reinstalled. |
| `could not restore the previous <version>` | The previous version couldn't be reinstalled. Fix the cause and re-run. |

A re-run with nothing to change logs `system install is current: <version>`.
Hooks run `/usr/local/bin/arize-harness`, so they don't change on upgrade.

## Key rotation and email changes

Edit `API_KEY` or `SPACE_ID` in the install item. The next run rewrites the
system config, and hooks read it on their next call. Hook entries don't change.

A new `Email` in the profile reaches the system config on the next run. Each
harness's project is regenerated from the new email by default, for example
`cursor/alice@example.com`.

## Network

| Host | Needed for |
| --- | --- |
| `github.com` and its release download hosts (`*.githubusercontent.com`) | uv 0.13.5, unless `UV_SOURCE` is set. |
| PyPI (`pypi.org`, `files.pythonhosted.org`), or `PACKAGE_INDEX` | The package and its dependencies, and the `latest` lookup on every run. |
| uv's managed-Python download host, or `PYTHON_MIRROR` | Python 3.12, the first time it's installed. |
| The OTLP endpoint (`otlp.arize.com:443` unless `OTLP_ENDPOINT` is set) | Sending traces from each user's session. |

## Configuration priority

Environment overrides keep their existing behavior. Of the config files, the
system file takes priority whenever it exists. The personal
`~/.arize/harness/config.json` is preserved and ignored while the system file
is present. Files are not merged. Per-harness values override global values
inside the selected file. Setup also uses system scope automatically when
managed configuration is present.

Removing system configuration makes personal configuration available again.
It does not restore hook commands removed by uninstall; users can run their
normal setup command again after the shared runtime is removed.

## Removal and limits

Remove the install item's assignment before deploying `uninstall.sh`, so the
recurring install does not recreate removed components. The uninstaller first
removes the LaunchAgent registration and unloads existing jobs. If it cannot
stop a job, it exits without user cleanup. It then removes user hooks, keeping
personal config and unrelated hook entries. If user cleanup fails, it keeps
the shared config and runtime for retry. A successful cleanup removes both.

| `uninstall.sh` exit | Meaning |
| --- | --- |
| 0 | Done, including when nothing was installed. |
| 1 | The LaunchAgent couldn't be stopped, user accounts couldn't be read, a user's cleanup failed, or a file couldn't be removed. |
| 2 | Not root, or not macOS. Nothing changed. |

### A failed uninstall

When a user's cleanup fails, the run exits 1 with:

```
arize-mdm: error: kept the system install and config so a re-run can retry <users>; set FORCE=1 (or ARIZE_MDM_FORCE=1) to remove them anyway
```

Then either:

- **Retry:** fix the cause and re-run `uninstall.sh`, or run that user's
  cleanup by hand:

  ```bash
  cd /Users/<user> && sudo -u <user> -H /usr/local/bin/arize-harness uninstall --all --scope system
  ```

- **Force:** set `FORCE="1"` in the uninstall item and re-run. The shared config
  and runtime are removed anyway, the run still exits 1, and it names the users
  left over: `remove the hooks of <users> by hand`.

To remove a user's hooks by hand after `FORCE=1`:

1. List the files in their home that still run the system `arize-harness`:

   ```bash
   sudo grep -rIl --exclude-dir=Library /usr/local/bin/arize-harness /Users/<user>
   ```

2. In each harness settings file listed, delete the hook entries whose command
   runs `/usr/local/bin/arize-harness`. Leave the user's other hooks. A listed
   OpenCode or OMP plugin file is ours as a whole: delete it. For OMP, also
   remove `~/.omp/extensions/arize-tracing.ts` from the `extensions` array in
   `~/.omp/agent/settings.json`.
3. Delete `/Users/<user>/.arize/harness`, keeping `config.json` if the user
   wants their personal config.

Or re-run `install.sh` to restore the shared runtime, then retry.

An unreadable or malformed hook file also causes removal to fail. Periodic
setup retains that harness in its state and retries removal after the file is
fixed. Personal Copilot records stop full managed removal because their hooks
need cleanup in each repository. Remove those hooks and their personal inventory
entry before retrying.

Initial support is GUI setup only. There is no guarantee that SSH-only use or
a harness started before the first sync has hook registrations. Native
system-wide harness configuration and changes to environment precedence are
separate work.
