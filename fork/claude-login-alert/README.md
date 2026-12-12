# Advance warnings for Claude sign-in

Run `check.py` hourly on Linux with Python 3.11 or later. The offline suite and HTTPS simulation were tested with Python 3.14.4. Alert times default to UTC. Set `--time-zone` to an installed IANA time zone for local time with daylight-saving adjustments.

Each run makes one authenticated HTTPS GET to `/v8/management/credentials` on the configured origin. It verifies the server certificate and hostname and refuses redirects. Supply `--ca-file /path/to/ca.pem` for a private certificate authority. Otherwise it uses system trust. A job on another host needs a reachable private HTTPS management endpoint, a management key, and permission for remote management. CLIProxyAPI defaults `management.allow-remote` to false.

## Run

The protected caller supplies the management key in an environment variable. Pass the **name** of that variable to `--key-env`. Replace the example origin, variable name and paths below with deployment values.

```sh
python3 /opt/claude-login-alert/check.py \
  --origin https://proxy.example.invalid --key-env EXAMPLE_MANAGEMENT_KEY \
  --state-dir /var/lib/claude-login-alert --sender /opt/claude-login-alert/send
```

For a preview, replace both `--state-dir` and `--sender` and their values with `--preview`. It performs the same GET and prints all currently applicable alerts, including previously delivered ones. It uses memory only.

- Provision a mode `0700` state directory owned by the job user on a local filesystem, one directory per management origin. The checker locks it before fetching. Its mode `0600` SQLite database records the credential fingerprint and deadline for each successful delivery.
- Install the sender at an absolute path under trusted ancestors. The executable and its immediate parent must belong to root or the job user and allow writes only by their owner. Keep the state directory under trusted ancestors as well.
- The sender is trusted code. It runs with the job user's permissions and can access files and other state available to that user, including the warning database. The checker passes it a single UTF-8 plain-text line on stdin and no arguments. It inherits the caller's environment with the named management-key variable removed. The sender owns the destination and delivery credentials. It must exit zero only after the destination confirms delivery, including application-level success. Its output is discarded.
- The checker records each successful delivery immediately. A failure or a sender timeout (60 seconds) leaves that alert eligible for retry and allows delivery to other accounts. If the destination accepts a message but confirmation or the subsequent state write fails, the next run can repeat it.

## Alert rules

The checker reads the clock for each Claude sign-in warning immediately before sending. The provider-reported `refresh_token_expires_at` must be strictly in the future and at most 72 hours away. Exactly 72 hours qualifies. At or after the deadline the checker stays silent. It skips disabled, runtime-only and explicitly non-OAuth entries, accounts on hold, and credentials already marked `requires_sign_in`.

For the same credential, a reported deadline within 60 seconds of a deadline already sent counts as a repeat. This allowance covers rounding of relative lifetimes and variations in response latency. Only a successful delivery establishes a new comparison point. A deadline more than 60 seconds from every delivered deadline can produce a new warning if it falls in the exact 72-hour window.

Coverage depends on the management API reporting a valid refresh deadline. Older disk listings can omit both the deadline and eligibility flags. The checker skips those rows and continues with eligible accounts. It uses neither access-token expiry nor account age to estimate a deadline.

A fresh Claude OAuth login keeps operator settings and replaces the previous grant's setup-token flags and scopes. Setup tokens and API keys remain ineligible. If the proxy cannot create its signing key, it logs one warning per process and omits unverified deadlines. A successful login can still proceed.

Alerts link to `/management.html` at the configured origin. To identify the account, match the displayed 16-digit hexadecimal `auth_index` in the credential list. If the index is unavailable, the helper shows the first 12 hexadecimal digits of SHA-256 over the UTF-8 `id` (or `name` when the ID is empty). Labels, paths and other response fields stay out of messages.

A successful scheduled run is silent and exits zero. Errors exit nonzero and write one short diagnostic to stderr. The checker validates the full, unpaginated listing before sending. It rejects truncated responses and listings over 8 MiB.

Run the offline tests from this directory with `python3 -B -m unittest`.
