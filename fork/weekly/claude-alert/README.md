# Hourly Claude sign-in reminders

These are templates for a Linux systemd user service. The Claude patch
series supplies the checker at `fork/claude-login-alert/check.py`. Install
that file unchanged from the approved patch commit. It uses the provider's
reported refresh deadline and warns when the deadline is in the future and
at most 72 hours away. It skips disabled, runtime-only and non-OAuth accounts,
accounts on hold, accounts already requiring sign-in and older listings with
unknown eligibility. Without a valid refresh deadline it stays silent. It
never estimates one from account age or access-token expiry. Routing checks
cannot establish that reminders work.

## Prepare a private installation

Use a dedicated account with a persistent user manager, Python 3.11 or newer
at `/usr/bin/python3`, time zone data and a trusted HTTPS certificate chain.
Keep the account's installation and state directories separate, mode `0700`,
on local storage under trusted parents without symlinks. Use a distinct state
directory per management origin. Never commit rendered files, helper output,
destinations, logs or state.

1. Verify the approved patch tip against `patches/claude-v8.1.23` as in the
   [runbook](../RUNBOOK.md#resolve-the-inputs-independently). Extract the
   checker and its tests by that full commit ID into an empty private folder.
   Run both offline suites. The checker's tests use synthetic listings and a
   fake sender. The template tests exercise preview, helper errors, file
   permissions and sender failures.

   ```sh
   git archive <approved-patch-commit> fork/claude-login-alert | tar -xf - -C <private-source-dir>
   python3 -I -B -m unittest discover -s <private-source-dir>/fork/claude-login-alert
   python3 -I -B fork/weekly/claude-alert/test_templates.py
   install -m 600 <private-source-dir>/fork/claude-login-alert/check.py <install-dir>/check.py
   git show <approved-patch-commit>:fork/claude-login-alert/check.py | sha256sum
   sha256sum <install-dir>/check.py
   ```

   Require identical digests. Repeat this check when the approved patch changes.
2. Copy `run` and `send` beside `check.py`. Provide a private executable named
   `read-key` there. It takes no arguments, reads the key from the account's
   protected secret store and prints exactly one `MANAGEMENT_KEY=` assignment
   ending in a newline. Return nonzero on failure. Never embed the value in
   scripts, arguments or units. The wrapper allows 30 seconds for the helper
   and gives it only `HOME`, `PATH`, `LANG` and `TZ`. The checker receives the
   key through its environment and removes it from the sender's environment.
   Trust the sender and delivery client as fully as the checker. They run as
   the same user and can access that user's files and delivery history.
3. Make all three executables mode `0700`. Copy the service and timer into a
   private staging directory. Replace every placeholder in the private copies
   only. Use absolute paths without spaces or shell metacharacters. Keep the
   quoted values free of quotes, backslashes and newlines.

| File | Placeholder | Private setting |
| --- | --- | --- |
| `run` | `@ORIGIN@` | HTTPS management origin, with optional port and no path or credentials |
| `run` | `@DISPLAY_ZONE@` | `UTC` or an installed IANA zone for the recipient, including daylight saving changes |
| `run` | `@STATE_DIR@` | Private directory for delivery history |
| `send` | `@DELIVERY_CLI@` | Absolute executable path in both places. The client must support `send --to … --file - --quiet`. |
| `send` | `@DESTINATION@` | Delivery route accepted by the client. It must contain no secret and must not start with a dash. |
| Service | `@INSTALL_DIR@` | Directory containing `run`, `send`, `read-key` and `check.py` |

The client must read one UTF-8 line on standard input and exit zero only
after confirmed delivery. It supplies its own private authorization. A failed
send or a 60-second timeout leaves the warning eligible for retry. A lost
confirmation can cause a duplicate.

## Size the service timeout

The checker sends one warning at a time. Budget 30 seconds for the helper,
allow for the HTTPS request and local work, then add 60 seconds per warning
that might be due together. The 10-minute limit allows eight full sender
timeouts with a 30-second request and a minute of margin. If the run times
out, later accounts can go unchecked. Size for peak demand and measured
request times.

On failure systemd waits one minute before restarting. The 30-minute start
limit allows two starts, including manual starts. Even two 10-minute runs,
two 15-second stops and both retry delays fit within 22 minutes 30 seconds,
so systemd blocks a third start until the window expires. The next hourly
tick can try again. If increasing the timeout, keep the start limit interval
longer than twice the sum of `TimeoutStartSec`, `TimeoutStopSec` and
`RestartSec`, and shorter than an hour. Otherwise slow failures can restart
indefinitely or block the next tick.

## Verify without live delivery

First use a separate test installation with a synthetic HTTPS management
listing, a test key helper and a fresh state directory. Point both client
placeholders at a private fake executable that consumes stdin, records only
the number of deliveries and can return a chosen exit status. Use an eligible
Claude test account with a deadline in the next 72 hours.

```sh
<test-install-dir>/run --preview
<test-install-dir>/run
```

Preview should print the warning in the selected zone without sending or
creating state. Make the fake client fail on the second command. Require a
nonzero exit. Switch the fake to success and run the second command twice
more. Expect one retry and no further delivery for the same deadline.
Keep the test state separate from live state.

Before enabling delivery, run `<install-dir>/run --preview` privately against
the approved origin. It makes the authenticated read and prints all eligible
warnings, including ones already delivered. An empty preview can mean no
eligible deadlines. Verify that the server reports refresh deadlines before
relying on the reminder.

## Enable scheduled delivery

After approval, install the rendered service and timer under their original
names in the job account's `~/.config/systemd/user/` with mode `0600`.
As that account, verify the units and enable the timer. The persistent timer
can immediately catch up a missed tick and deliver live warnings. Check for
that run before considering a manual start.

```sh
systemd-analyze --user verify ~/.config/systemd/user/cliproxyapi-claude-alert.service ~/.config/systemd/user/cliproxyapi-claude-alert.timer
systemctl --user daemon-reload
systemctl --user enable --now cliproxyapi-claude-alert.timer
systemctl --user is-enabled cliproxyapi-claude-alert.timer
systemctl --user list-timers --all cliproxyapi-claude-alert.timer
systemctl --user list-jobs cliproxyapi-claude-alert.service
systemctl --user show cliproxyapi-claude-alert.service \
  -p ActiveState -p SubState -p ExecMainStartTimestamp -p Result -p ExecMainStatus
journalctl --user -u cliproxyapi-claude-alert.service --since '30 minutes ago' --no-pager
```

Compare the timer's `LAST` and `NEXT` times with the service start time and
journal. **Skip the manual start** if the timer fired when enabled, even if
the run already finished. Also skip it if a job is queued, the service is starting
or running, or a retry is pending (`SubState=auto-restart`). A second start
can consume the [only retry in the 30-minute window](#size-the-service-timeout).
If unsure, wait for the next tick.

If you need an immediate live check, first confirm that nothing is pending
and no run started in the last 30 minutes. If the next tick is within
30 minutes, wait for it to preserve both starts. Otherwise, start the service
once.

```sh
systemctl --user start cliproxyapi-claude-alert.service
systemctl --user show cliproxyapi-claude-alert.service -p Result -p ExecMainStatus
```

Expect an enabled timer and a successful service exit (`Result=success`,
`ExecMainStatus=0`). Check again after the next scheduled run. The timer
ticks at minute 17 of each UTC hour regardless of the display zone. Success
is silent. Inspect failures privately with `journalctl --user -u
cliproxyapi-claude-alert.service`. The journal identifies the failing stage
only. Sender output and account details are unavailable there.

To pause checks, disable the timer and stop the service to cancel any active
run or pending restart. Keep the delivery history across restarts and upgrades.

```sh
systemctl --user disable --now cliproxyapi-claude-alert.timer
systemctl --user stop cliproxyapi-claude-alert.service
```
