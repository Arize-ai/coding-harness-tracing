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

## Configuration priority

Environment overrides keep their existing behavior. Of the config files, the
system file takes priority whenever it exists. The personal
`~/.arize/harness/config.json` is preserved and ignored while the system file
is present. Files are not merged. Per-harness values override global values
inside the selected file. Setup also uses system scope automatically when
managed configuration is present.

User setup converts legacy personal `config.yaml` to `config.json` once, using
the normal migration. It preserves the settings and keeps the original as
`config.yaml.bak`. Existing personal JSON is never overwritten. System policy
still takes priority, and later setup runs leave personal settings unchanged.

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

Full removal includes personal harness registrations, even when those harnesses
are outside the managed set. It migrates legacy personal YAML first, including
when removal runs before the first user setup. It reads personal JSON, managed
state, and the asset manifest before cleanup. An unreadable or invalid inventory stops removal
and keeps the runtime. Migration failures also stop removal. Fix the file and
retry. A migration failure does not block managed setup. Successful managed
removal keeps personal JSON and the YAML backup.

An unreadable or malformed hook file also causes removal to fail. Periodic
setup retains that harness in its state and retries removal after the file is
fixed. Personal Copilot records stop full managed removal because their hooks
need cleanup in each repository. Remove those hooks and their personal inventory
entry before retrying.

Initial support is GUI setup only. There is no guarantee that SSH-only use or
a harness started before the first sync has hook registrations. Native
system-wide harness configuration and changes to environment precedence are
separate work.
