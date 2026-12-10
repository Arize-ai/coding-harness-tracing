# macOS MDM deployment

Deploy `arize-harness.mobileconfig` as a system custom profile on the same devices
as `install.sh`. The profile writes settings to
`/Library/Managed Preferences/com.arize.harness.plist`.

Set these two profile fields:

| Field | Value |
| --- | --- |
| `Email` | The tracing identity. Iru fills `$EMAIL` with the assigned employee's email. |
| `LocalUsername` | The target Mac account's short name, such as `jsmith`. |

**Replace `$LOCAL_USERNAME` before deployment.** It is a template placeholder,
not a built-in Iru variable. Use the actual local short name, or a supported MDM
variable that matches your account-provisioning rule. For example, use
`$EMAIL_PREFIX` only if IT creates the target accounts from that value. The
employee's directory username can differ from their Mac account name.

Set the API key, space ID, package version, and harness list in `install.sh` or
its documented environment variables. Run the script as root through MDM.

The installer looks up only `LocalUsername` in the local directory. The account
must have UID 501 or higher, a login shell, and an existing absolute home
directory. Other local accounts do not affect selection. The installer gets the
home from the account record, writes the system config with read access for that
account, then registers hooks as that user. It does not create the account or
choose another account if the lookup fails.

| Condition | Result |
| --- | --- |
| Profile file missing | Exit 2 before installation. |
| `LocalUsername` missing, empty, unfilled, or invalid | Exit 2 in preflight, before installation. |
| Target account missing, unreadable, or ineligible | Exit 1; no system config or hooks are written. Retry after the account is ready. |
| `Email` missing, empty, or an unfilled `$…` variable | Exit 1; no system config or hooks are written. Assign the employee in MDM, then retry. |
| Valid fields and account | Set up only the named account. |

Exit 0 means the named account was set up for every listed harness. The shared
package can already be installed when user setup exits 1. A user's own
`~/.arize/harness/config.json` still takes precedence over the system config;
setup reports that condition.

`uninstall.sh` removes hook registrations for local users, then removes the
system config and shared install. It keeps user config files. If user cleanup
fails, it keeps the system config and shared install so MDM can retry.
