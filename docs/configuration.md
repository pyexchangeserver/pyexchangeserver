# Changing server settings

Start in the **admin panel → Settings** for changes that affect everyone, such as how much
mail an account can send. For your own signature, calendar preferences or app passwords,
open **Settings** in webmail. You can usually leave the server's environment file alone
after setup.

| What you want to do | Look here |
|---|---|
| Find a setting by its name on screen | [Admin panel labels](#settings-the-admin-panel-can-edit) |
| Change a value that's read-only in the panel | [Where settings come from](#where-settings-come-from) |
| Put the server behind a proxy | [Listener defaults](#listener-defaults) and [Exchange and TLS](#exchange-and-tls) |
| Use another server to send mail | [Sending and DKIM](#sending-and-dkim) |
| Check sign-in limits or restrict admin access | [Sign-in and logging](#sign-in-and-logging) |
| Find a variable or its default | [Environment settings](#environment-settings) |

## Where settings come from

**The environment takes priority.** At startup the server looks for a value in the environment,
then in the `server_setting` database table saved by the admin panel, then uses the built-in
default. The panel shows environment values as read-only and hides secrets. To make a setting
editable again, remove it from the environment and restart. Check for a saved value in the panel
afterwards.

| Installation | Where to edit | Apply from a terminal | Check startup |
|---|---|---|---|
| [Docker](install-docker.md) | `pyexchange.env` next to `compose.yaml`. Also check the service's `environment` section. | `docker compose up -d` | `docker compose logs --tail 50 pyexchange` |
| [systemd](install-systemd.md) | `/etc/pyexchangeserver/pyexchange.env` | `sudo systemctl restart pyexchangeserver` | `sudo journalctl -u pyexchangeserver -f` |

The Docker image supplies paths and ports. Compose reads `pyexchange.env` if present. The
address of your [phone alerts](#alerts) is the one setting with a file of its own there,
`secrets/monitor.env`, because the monitor needs it too. The systemd installer writes
`pyexchange.env` once and leaves your edits in place. Keep these files private.
Review logs before sharing them, especially during setup.

## When a change takes effect

- **From the admin panel**, choose **Apply**. The service restarts and checks that it can start
  with the new values. If startup fails, the helper on systemd or the server in Docker restores
  the previous settings. The admin IP allowlist is read on each request and changes immediately.
- **From an environment file**, use the command above. Keep the previous values handy. If the
  service fails to start, inspect the log, undo the edit and apply again. A service configured
  to restart automatically can keep retrying while both mail and sync are unavailable.

Many invalid values produce a startup warning and fall back to a default. A bad port or a missing
security setting can prevent startup altogether. If webmail won't start, check its public HTTPS
origin, the TLS mode and the trusted proxies first. [Operations and recovery](operations.md)

## Listener defaults

A bare `pyexchange` command binds to `127.0.0.1` for development. The installers enable the
setup wizard, which listens on `0.0.0.0` unless you set `PYEXCHANGE_HTTP_HOST`. After setup,
the defaults depend on who handles HTTPS.

| Installation | Exchange and webmail | SMTP |
|---|---|---|
| Direct TLS | The server listens on all IPv4 interfaces by default. Provide the certificate, key, `PYEXCHANGE_DIRECT_WEB_HOST` and `PYEXCHANGE_WEB_ORIGIN`. | All IPv4 interfaces |
| Reverse proxy | Exchange and the separate webmail listener default to loopback. Set `PYEXCHANGE_WEB_PORT`, `PYEXCHANGE_WEB_ORIGIN` and `PYEXCHANGE_TRUSTED_PROXIES`. | All IPv4 interfaces |
| Local development | Exchange uses port 8443, with plain HTTP until configured for TLS. Webmail is off by default. | Loopback, with inbound mail on 8025 and authenticated submission on 1587 and 1465 once TLS is configured |

Keep sign-in limits enabled for every non-loopback HTTP listener. Use TLS for any public listener.
For a proxy on another host, set `PYEXCHANGE_HTTP_HOST` to the server's private address and
restrict backend access to the proxy. Trust only the IPs that actually connect from the proxy.
Plain HTTP is suitable only on a protected connection to that backend.

Use 587 or 465 for authenticated submission. Port 25 accepts mail from other servers. If an
older device has to submit there too, set `PYEXCHANGE_SMTP_MX_AUTH=1` and supply a certificate
and key. The server offers AUTH on port 25 only after STARTTLS.

## Reference

<!-- settings -->
### Environment settings

- [Storage](#storage)
- [Exchange and TLS](#exchange-and-tls)
- [Message structure](#message-structure)
- [SMTP listeners](#smtp-listeners)
- [Sending and DKIM](#sending-and-dkim)
- [Sender checks and forwarding](#sender-checks-and-forwarding)
- [Spam and greylisting](#spam-and-greylisting)
- [SMTP limits](#smtp-limits)
- [Sign-in and logging](#sign-in-and-logging)
- [Alerts](#alerts)
- [Webmail](#webmail)
- [Direct TLS and setup](#direct-tls-and-setup)
- [Test recordings](#test-recordings)

Enable with `1`, `true`, `yes` or `on`. Disable with `0`, `false`, `no` or `off`.
Defaults apply to a bare server. The installers and setup wizard add their own values.

The **Admin panel** column shows how you can change each setting when the environment
leaves it unset. **Apply** restarts the service. **Live** takes effect immediately.
**Anti-spam** follows the Rspamd controls. A dash means you need the environment file.

#### Storage

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_DATABASE_URL` | sqlite+pysqlite:///pyexchange.db | SQLAlchemy connection URL for the SQLite database. | — |
| `PYEXCHANGE_STATE_DIR` | empty | Directory for the setup certificate, ACME account, issued certificates and restart marker. Keep it private and persistent. | — |
| `PYEXCHANGE_MIGRATIONS_DIR` | empty | Directory of Alembic migrations applied at startup. Defaults to the `migrations` directory beside the code. | — |

#### Exchange and TLS

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_HTTP_HOST` | 127.0.0.1 | Bind addresses for ActiveSync, EWS and Autodiscover. Separate addresses with commas. Use `0.0.0.0,::` for both IP families. A bare `::` only covers IPv6. Setup and direct TLS default to `0.0.0.0`. | — |
| `PYEXCHANGE_HTTP_PORT` | 8443 | Exchange port outside direct TLS mode. Serves HTTPS with a certificate and key, otherwise plain HTTP. | — |
| `PYEXCHANGE_HTTP_MAX_BODY_BYTES` | 67108864 | Maximum request size in bytes. The default leaves room for a 32 MiB message encoded as base64 in EWS. | — |
| `PYEXCHANGE_HTTP_MAX_CONNECTIONS` | 512 | Maximum open connections across the direct HTTP and HTTPS listeners. Excess connections close immediately. | — |
| `PYEXCHANGE_HTTP_MAX_CONNECTIONS_PER_ADDRESS` | 64 | Simultaneous connections per client on those listeners. IPv6 clients share a limit per /64. | — |
| `PYEXCHANGE_TLS_CERT` | empty | Path to the PEM certificate chain for HTTPS, SMTP STARTTLS and submission. Both submission listeners need a certificate and key. | — |
| `PYEXCHANGE_TLS_KEY` | empty | Path to the matching private key in PEM format. | — |
| `PYEXCHANGE_TLS_RELOAD_INTERVAL` | 3600.0 | Seconds between checks for a renewed certificate and key. The server loads the new pair without restarting. Use `0` to disable checks. | — |
| `PYEXCHANGE_TRUSTED_PROXIES` | empty | Comma-separated proxy IPs or CIDR ranges allowed to supply `X-Real-IP` and `X-Forwarded-For`. Leave empty to ignore forwarded headers. Required for webmail behind a proxy. | — |

#### Message structure

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_MAX_HEADER_BYTES` | 262144 | Maximum combined header size in bytes for messages from SMTP, EWS and ActiveSync. | — |
| `PYEXCHANGE_MAX_HEADER_FIELD_BYTES` | 32768 | Maximum bytes in a single header field. | — |
| `PYEXCHANGE_MAX_HEADER_FIELDS` | 1024 | Maximum header fields in one block. | — |
| `PYEXCHANGE_MAX_MIME_PARTS` | 500 | Maximum MIME parts per message. | — |

#### SMTP listeners

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_SMTP_HOST` | 127.0.0.1 | Comma-separated addresses for incoming mail. Defaults to `0.0.0.0` with direct TLS or trusted proxies. | — |
| `PYEXCHANGE_SMTP_PORT` | 8025 | Port for mail from other servers. Use 25 in production. | — |
| `PYEXCHANGE_SMTP_MX_AUTH` | off | Allow authenticated submission on the incoming mail port after STARTTLS. Only needed for older devices. Requires a TLS certificate and key. | — |
| `PYEXCHANGE_MSA_HOST` | 127.0.0.1 | Comma-separated addresses for authenticated submission. Defaults to `0.0.0.0` with direct TLS or trusted proxies. | — |
| `PYEXCHANGE_MSA_SUBMISSION_PORT` | 1587 | Submission port with STARTTLS. Use 587 in production. | — |
| `PYEXCHANGE_MSA_SMTPS_PORT` | 1465 | Submission port with implicit TLS. Use 465 in production. | — |

#### Sending and DKIM

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_SMARTHOST` | empty | Send outgoing mail through a relay at `host:port`. Leave empty to deliver directly to each recipient's mail exchanger. | Apply |
| `PYEXCHANGE_SMARTHOST_USER` | empty | SMTP username for the relay. Leave empty for unauthenticated delivery. | Apply |
| `PYEXCHANGE_SMARTHOST_PASSWORD` | empty | Private SMTP password for the relay. | Apply |
| `PYEXCHANGE_HELO_NAME` | empty | Name in SMTP greetings and outgoing EHLO. Match the sending IP's reverse DNS, for example `mail.example.org`. | — |
| `PYEXCHANGE_OUTBOUND_SOURCE_IP` | empty | Local IP to use for outbound delivery. This fixes the address and IP family for SPF and reverse DNS. Otherwise the operating system chooses. | — |
| `PYEXCHANGE_DKIM_DOMAIN` | empty | Primary signing domain. Set this, the selector and the key path together to enable DKIM signing. | — |
| `PYEXCHANGE_DKIM_SELECTOR` | empty | Selector for the primary DKIM key. | — |
| `PYEXCHANGE_DKIM_KEY_PATH` | empty | Path to the primary DKIM private key in PEM format. | — |
| `PYEXCHANGE_DKIM_KEYS` | empty | Additional keys as comma-separated `domain:selector:key-path` entries. The server signs with the From domain's key when available, otherwise the primary key. | — |
| `PYEXCHANGE_DKIM_DIR` | /etc/pyexchangeserver/dkim | Directory where setup and the admin panel save DKIM keys. | — |

#### Sender checks and forwarding

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_INBOUND_AUTH` | on | Check SPF, DKIM, DMARC and ARC, add `Authentication-Results` and move mail that fails the sender's DMARC policy to Junk. Disable only if an upstream filter already checks mail. | Apply |
| `PYEXCHANGE_INBOUND_AUTHSERV_ID` | empty | Identifier for the service that adds the header. Defaults to `PYEXCHANGE_HELO_NAME` or the machine's host name. | — |
| `PYEXCHANGE_ARC_TRUSTED_SEALERS` | empty | Comma-separated domains whose valid ARC chains can restore Inbox delivery after a DMARC failure if they saw a pass. Without this list, the server checks and records ARC only. | — |
| `PYEXCHANGE_FORWARDER_PROVIDERS` | empty | Add comma-separated `domain=authserv-id` pairs to the Outlook.com and Gmail providers available in trusted forwarders. For Google Workspace, for example, use `example.com=mx.google.com`. | — |
| `PYEXCHANGE_SRS_SECRET` | empty | Private key for rewriting return addresses on mail forwarded by rules. Leave empty to disable Sender Rewriting Scheme (SRS). | — |
| `PYEXCHANGE_SRS_DOMAIN` | empty | Domain for rewritten return addresses. | — |
| `PYEXCHANGE_HELO_FORGERY_REJECT` | on | Reject unauthenticated clients claiming this server's name, address or mail domain in their greeting. The reply at MAIL FROM is `550 5.7.1`. | Apply |
| `PYEXCHANGE_HELO_OWN_NAMES` | empty | Extra host names, domains or addresses to protect from forged greetings, separated by commas. | — |
| `PYEXCHANGE_DMARC_REPORT_ADDRESS` | empty | Mailbox receiving aggregate DMARC reports (the `rua=` address). If empty, the server looks for a single local `dmarc-reports` user. | Apply |

#### Spam and greylisting

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_RSPAMD_URL` | empty | Base URL of the Rspamd scanner, for example `http://127.0.0.1:11333`. Leave empty to disable scanning. | Anti-spam |
| `PYEXCHANGE_RSPAMD_TIMEOUT` | 5.0 | Seconds to wait for each Rspamd request. | — |
| `PYEXCHANGE_RSPAMD_PASSWORD` | empty | Private controller password for training Rspamd when someone moves mail into or out of Junk. | Anti-spam |
| `PYEXCHANGE_RSPAMD_CONTROLLER_URL` | empty | Base URL of the controller. Defaults to the scanner's host on port 11334. | — |
| `PYEXCHANGE_GREYLIST` | on | Ask the sender to retry with `451 4.7.1` after DATA when Rspamd requests a delay. Requires Rspamd. | Apply |
| `PYEXCHANGE_GREYLIST_MIN_WAIT` | 300.0 | Seconds after the first deferral before the same message can bypass further greylisting. | Apply |

#### SMTP limits

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_SMTP_LIMITS` | on | Enable per-client and account SMTP limits. | Apply |
| `PYEXCHANGE_SMTP_MAX_CONNECTIONS` | 10 | Maximum open connections per client IP. IPv6 clients share a limit per /64. | Apply |
| `PYEXCHANGE_SMTP_CONNECTIONS_PER_MINUTE` | 30 | New connections per client IP per minute. | Apply |
| `PYEXCHANGE_SMTP_MESSAGES_PER_CONNECTION` | 100 | Messages per SMTP session. | Apply |
| `PYEXCHANGE_SMTP_RECIPIENTS_PER_MESSAGE` | 100 | Recipients per message for an unauthenticated client. | Apply |
| `PYEXCHANGE_SMTP_MESSAGES_PER_HOUR` | 200 | Messages per hour from one unauthenticated client IP. | Apply |
| `PYEXCHANGE_SMTP_AUTH_MESSAGES_PER_HOUR` | 500 | Messages per hour for a signed-in account, across client addresses. | Apply |
| `PYEXCHANGE_SMTP_AUTH_RECIPIENTS_PER_MESSAGE` | 500 | Recipients per message for a signed-in account. | Apply |
| `PYEXCHANGE_SMTP_MAX_TOTAL_CONNECTIONS` | 200 | Maximum open SMTP connections across all clients. Additional connections receive `421 4.3.2`. | — |
| `PYEXCHANGE_SMTP_DATA_MEMORY_MIB` | 128 | Total MiB available to buffer incoming SMTP DATA. Leave room for the rest of the server. Messages over budget get `451 4.3.2`. | — |
| `PYEXCHANGE_SMTP_DATA_TIMEOUT` | 900.0 | Seconds allowed for a message to arrive after DATA before the connection closes. | — |
| `PYEXCHANGE_SMTP_INBOUND_AUTH_CONCURRENCY` | 3 | Concurrent SPF, DKIM and DMARC checks. Other messages wait, then get `451 4.3.2`. This leaves workers available for sign-in and sync during slow DNS lookups. | — |
| `PYEXCHANGE_SMTP_MIN_FREE_MIB` | 512 | Minimum free MiB on the database volume. Below this, MAIL FROM and the end of DATA get `452 4.3.1` for retry. Reserve room for several large messages. | — |
| `PYEXCHANGE_SMTP_LIMIT_EXEMPT` | empty | Comma-separated IPs and CIDR ranges exempt from per-client limits and HELO checks. Loopback and the server's own addresses are already exempt. | Apply |

#### Sign-in and logging

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_LOG_LEVEL` | INFO | Log detail. Choose DEBUG, INFO, WARNING, ERROR or CRITICAL. Invalid values fall back to INFO. | Apply |
| `PYEXCHANGE_AUTH_LIMIT` | on | Limit failed sign-ins across SMTP, ActiveSync, EWS, Autodiscover and webmail. Required for HTTP listeners beyond loopback. | Apply |
| `PYEXCHANGE_AUTH_LIMIT_THRESHOLD` | 5 | Distinct bad credentials from a single IP within the time window that trigger a block. | Apply |
| `PYEXCHANGE_AUTH_LIMIT_WINDOW` | 900 | Seconds over which failed sign-ins count. | Apply |
| `PYEXCHANGE_AUTH_LIMIT_BLOCKS` | 900, 3600, 21600, 86400 | Block durations in seconds, separated by commas. Repeat offences advance through the list up to the final duration. | Apply |
| `PYEXCHANGE_ADMIN_ALLOW_IPS` | empty | Comma-separated IPs or CIDR ranges that may reach `/admin`. Other addresses get HTTP 404. Empty allows any IP to reach the sign-in check. | Live |

#### Alerts

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYX_NTFY_URL` | empty | Address of the ntfy topic that alerts for your phone go to. On Docker, put it in `secrets/monitor.env`, where the monitor reads it too. On systemd the root helper has it in `/etc/pyexchangeserver/backup/ntfy.env`, and the server doesn't read it. Whoever knows it can read the alerts. | — |

#### Webmail

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_WEB_PORT` | empty | Separate webmail port. Leave empty to disable this listener. Direct TLS serves webmail on the shared HTTPS port. | — |
| `PYEXCHANGE_WEB_HOST` | Same as `PYEXCHANGE_HTTP_HOST` | Bind addresses for the separate webmail listener. | — |
| `PYEXCHANGE_WEB_ORIGIN` | empty | Required public origin for cookies and origin checks, for example `https://webmail.example.org`. The server never infers it from the Host header. | — |
| `PYEXCHANGE_WEB_MAX_BODY` | Same as `PYEXCHANGE_HTTP_MAX_BODY_BYTES` | Maximum web upload in bytes. Lowering it can further restrict the 35 MiB total attachment limit per message. | — |
| `PYEXCHANGE_WEB_REQUIRE_TOTP` | off | Require two-step sign-in before opening webmail. An unrecognised value turns this on. | — |
| `PYEXCHANGE_WEB_MAX_STREAMS` | 200 | Maximum simultaneous live update streams across all users. | — |
| `PYEXCHANGE_WEB_WARM_INTERVAL` | 60 | Seconds between read-only Inbox renders for a few active sessions. This can speed up the first visit after the server has been idle. Use `0` to disable. | — |
| `PYEXCHANGE_WEB_DEV` | off | Local development only. Allows an HTTP loopback origin and omits the Secure cookie flag. Requires a loopback web host. Leave off on a live server. | — |

#### Direct TLS and setup

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_DIRECT_TLS` | off | Serve HTTP and HTTPS directly. The setup wizard enables this mode for installations without a reverse proxy. | — |
| `PYEXCHANGE_DIRECT_WEB_HOST` | empty | Webmail host name in direct TLS mode, for example `webmail.example.org`. Required in this mode. | — |
| `PYEXCHANGE_DIRECT_HTTPS_PORT` | 443 | Shared HTTPS port for Exchange and webmail in direct mode. | — |
| `PYEXCHANGE_DIRECT_HTTP_PORT` | 80 | HTTP port for ACME challenges and redirects to HTTPS in direct mode. | — |
| `PYEXCHANGE_SETUP_PORT` | empty | First-run wizard port. The wizard starts only when this is set, setup is incomplete and the database has no user. | — |
| `PYEXCHANGE_DEPLOYMENT` | empty | The image sets `docker` to show Compose commands in the admin panel and let the server restart itself. Other values have no effect. | — |
| `PYEXCHANGE_SELF_RESTART` | off | Let the server restart itself to apply settings under systemd with `Restart=always` and no helper. | — |

#### Test recordings

| Setting | Default | What it controls | Admin panel |
|---|---|---|---|
| `PYEXCHANGE_CAPTURE_MAILBOXES` | empty | Record ActiveSync, EWS and Autodiscover requests and replies for these comma-separated test addresses. Leave empty on a live server. Recordings can contain private data. | — |
| `PYEXCHANGE_CAPTURE_DIR` | captures | Private directory for test recordings. Set a path outside the repository before enabling capture. | — |

### Settings the admin panel can edit

Look up the label you see on screen. The corresponding environment name is the key
with `PYEXCHANGE_` in front. You can replace saved secrets without seeing the old value.

| Key | Label | Help | Kind | Secret | Takes effect |
|---|---|---|---|---|---|
| `SMARTHOST` | Outbound smarthost | host or host:port that relays outbound mail | host_port | no | after a restart |
| `SMARTHOST_USER` | Smarthost user | the login for the smarthost | text | no | after a restart |
| `SMARTHOST_PASSWORD` | Smarthost password | write-only once saved | text | yes | after a restart |
| `SMTP_LIMITS` | SMTP rate limits | connection and message limits on the SMTP ports | bool | no | after a restart |
| `SMTP_MAX_CONNECTIONS` | Connections at once | per client address | int | no | after a restart |
| `SMTP_CONNECTIONS_PER_MINUTE` | New connections a minute | per client address | int | no | after a restart |
| `SMTP_MESSAGES_PER_CONNECTION` | Messages per connection | per session | int | no | after a restart |
| `SMTP_RECIPIENTS_PER_MESSAGE` | Recipients per message | unauthenticated | int | no | after a restart |
| `SMTP_MESSAGES_PER_HOUR` | Messages an hour | per client address | int | no | after a restart |
| `SMTP_AUTH_MESSAGES_PER_HOUR` | Messages an hour, signed in | per account | int | no | after a restart |
| `SMTP_AUTH_RECIPIENTS_PER_MESSAGE` | Recipients per message, signed in | per account | int | no | after a restart |
| `SMTP_LIMIT_EXEMPT` | Never limited | IP addresses or CIDRs, comma-separated | networks | no | after a restart |
| `AUTH_LIMIT` | Sign-in failure limit | block an address after repeated failures | bool | no | after a restart |
| `AUTH_LIMIT_THRESHOLD` | Failures before a block | number of failed sign-ins | int | no | after a restart |
| `AUTH_LIMIT_WINDOW` | Failure window | seconds in which failures count | int | no | after a restart |
| `AUTH_LIMIT_BLOCKS` | Block lengths | seconds, comma-separated, rising | ladder | no | after a restart |
| `GREYLIST` | Greylisting | defer first-time senders when rspamd asks | bool | no | after a restart |
| `GREYLIST_MIN_WAIT` | Greylist minimum wait | seconds | seconds | no | after a restart |
| `HELO_FORGERY_REJECT` | Refuse forged HELO | a client that claims to be this server | bool | no | after a restart |
| `INBOUND_AUTH` | Check inbound SPF, DKIM, DMARC | stamp Authentication-Results | bool | no | after a restart |
| `LOG_LEVEL` | Log level | DEBUG, INFO, WARNING, ERROR or CRITICAL | level | no | after a restart |
| `DMARC_REPORT_ADDRESS` | DMARC report mailbox | the rua= mailbox on this server | address | no | after a restart |
| `ADMIN_ALLOW_IPS` | Admin allow-list | IPs or CIDRs that may reach /admin; empty = all | networks | no | at once |

### Settings managed by Anti-spam

The Anti-spam page sets these values when you start or stop the bundled Rspamd service.

| Key | Label | Help | Secret |
|---|---|---|---|
| `RSPAMD_URL` | rspamd address | where rspamd listens | no |
| `RSPAMD_PASSWORD` | rspamd password | the controller password | yes |
<!-- /settings -->

## Fixed limits

Some limits live in the code. The server accepts messages up to 32 MiB on port 25 and 48 MiB
on the submission ports. A webmail message can have up to 35 MiB of attachments in total.
SMTP ends a session after 20 refused recipients. Port 465 allows 100 simultaneous TLS handshakes
and gives each one 10 seconds to finish.

## Updating this reference

The [generator](../scripts/settings_reference.py) reads the setting names and defaults from
the server and the labels from the admin panel. Edit the descriptions there, then regenerate
and check the tables.

```bash
uv run python scripts/settings_reference.py --write
uv run pytest tests/repo/test_settings_reference.py
```
