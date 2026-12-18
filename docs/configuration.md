# Configuration

This page lists every setting the server reads. Most installs never touch the environment file: the setup wizard
and the admin panel set what is needed. Read this when you want to change something the panel does not offer, or to
see what a setting means before you change it in the panel.

## Where settings come from

Settings come from two places, and the **environment wins**.

1. **The environment.** Every name starts with `PYEXCHANGE_`.
   * Docker: the image sets the paths and ports it needs (for example `PYEXCHANGE_DEPLOYMENT=docker`,
     `PYEXCHANGE_DATABASE_URL`, `PYEXCHANGE_STATE_DIR`). Your own go in `pyexchange.env` next to `compose.yaml`
     (Compose reads it if it exists), or under `environment:` in `compose.yaml`
     ([install-docker.md](install-docker.md)).
   * systemd: `/etc/pyexchangeserver/pyexchange.env`, which the server unit loads as its `EnvironmentFile`
     ([install-systemd.md](install-systemd.md)). The installer writes it once and never overwrites it.
2. **The admin panel.** A setting changed in the panel's Settings page is stored in the database (the table
   `server_setting`). It is used only for a setting the environment does not set. A setting that the environment
   sets shows read-only in the panel, with the environment's value (a secret is shown as empty).

So a server whose environment file sets everything behaves exactly as the file says, whatever the panel stored.
To hand a setting over to the panel, remove its line from the environment file and restart.

## Listener defaults

Running `pyexchange` with no settings binds the development listeners to `127.0.0.1`. The Docker and
systemd installers enable the first-run wizard. Its HTTPS and ACME listeners use `0.0.0.0` unless
`PYEXCHANGE_HTTP_HOST` selects specific addresses. After setup, direct TLS also defaults to `0.0.0.0`.
Both direct TLS and trusted proxy installations accept SMTP on all IPv4 interfaces by default.

For a manual installation, set the bind addresses explicitly. Every non-loopback Exchange or web
listener requires sign-in rate limiting. Use a TLS certificate and key for a public listener. A proxy
backend can use plain HTTP on a private address with `PYEXCHANGE_TRUSTED_PROXIES` set to the proxy's
source address. Restrict access to that backend to the proxy. An older proxy configuration with no
bind address now uses loopback. For a proxy on a separate host set `PYEXCHANGE_HTTP_HOST` to the
server's private address.

Use 587 or 465 for authenticated SMTP submission. If an existing device requires submission on
port 25, set `PYEXCHANGE_SMTP_MX_AUTH=1` and configure TLS. The server offers AUTH on that port only
after STARTTLS. Receiving mail from other servers still works without authentication.

## When a change takes effect

The configuration is read once, when the server starts. A change to the environment file needs a restart:
`systemctl restart pyexchangeserver`, or `docker compose up -d` (Compose recreates the container when its
environment changed).

The panel's **Apply** does the restart for you and keeps the previous values: if the new ones keep the server from
starting, the previous ones are put back and the page says so (the helper does this under systemd, the server itself
in Docker; see [operations.md](operations.md)). The one exception is the admin allow-list
(`PYEXCHANGE_ADMIN_ALLOW_IPS`), which is read for every request and takes effect at once.

A value that cannot be read (a word where a number belongs) falls back to the default and is named in the log at
start. A few combinations make the server refuse to start, and the log names the setting: the web UI on without
`PYEXCHANGE_WEB_ORIGIN`, without `PYEXCHANGE_TRUSTED_PROXIES` (unless direct TLS is on), or with an origin that is
not `https://`. Under `Restart=always` that is a restart loop in which every protocol is down, so after editing the
web lines watch `journalctl -u pyexchangeserver -f` until the web UI line appears.

## The reference

The two tables below are generated from the code by `scripts/settings_reference.py` and checked by
`tests/repo/test_settings_reference.py`. Do not edit between the markers; run
`uv run python scripts/settings_reference.py --write` after a change in the code.

<!-- settings -->
### Environment settings

Every name starts with `PYEXCHANGE_`. A switch is on for `1`, `true`, `yes` or `on`
and off for `0`, `false`, `no` or `off`. The last column says whether the admin panel
can also set it.

| Setting | Default | What it does | Panel |
|---|---|---|---|
| `PYEXCHANGE_ADMIN_ALLOW_IPS` | empty | Comma-separated addresses and CIDR ranges that may reach `/admin`; empty means everyone. Others get a plain 404. | hot |
| `PYEXCHANGE_ARC_TRUSTED_SEALERS` | empty | Comma-separated domains whose ARC seals are believed: a valid chain from one of them that saw a DMARC pass can override a DMARC failure back to the Inbox. Empty: ARC is verified and recorded but never overrides. | no |
| `PYEXCHANGE_AUTH_LIMIT` | on | Limit failed sign-ins to SMTP, ActiveSync, EWS, Autodiscover and webmail. Required for non-loopback HTTP listeners. A trusted proxy provides the client IP. Direct TLS and standalone network listeners use the socket peer. | yes |
| `PYEXCHANGE_AUTH_LIMIT_BLOCKS` | 900, 3600, 21600, 86400 | Block lengths in seconds, comma-separated: the first block uses the first, each further offence the next, the last is the cap. | yes |
| `PYEXCHANGE_AUTH_LIMIT_THRESHOLD` | 5 | Distinct wrong credentials from one address, within the window, that block the address. | yes |
| `PYEXCHANGE_AUTH_LIMIT_WINDOW` | 900 | The window, in seconds. | yes |
| `PYEXCHANGE_CAPTURE_DIR` | captures | Directory for that recording. | no |
| `PYEXCHANGE_CAPTURE_MAILBOXES` | empty | Comma-separated addresses whose ActiveSync, EWS and Autodiscover traffic is recorded (redacted) to the capture directory. Empty: capture is off. For test accounts only. | no |
| `PYEXCHANGE_DATABASE_URL` | sqlite+pysqlite:///pyexchange.db | SQLAlchemy URL of the one SQLite database. | no |
| `PYEXCHANGE_DEPLOYMENT` | empty | `docker` (set by the image): the admin panels name `docker compose` commands, and applying settings restarts the server by itself. Any other value is ignored. | no |
| `PYEXCHANGE_DIRECT_HTTPS_PORT` | 443 | In direct mode, the HTTPS port (443). | no |
| `PYEXCHANGE_DIRECT_HTTP_PORT` | 80 | In direct mode, the plain HTTP port: it answers the ACME challenge and redirects the rest to HTTPS (80). | no |
| `PYEXCHANGE_DIRECT_TLS` | off | Direct TLS mode (set by the setup wizard): this server owns the HTTPS port and the HTTP port, with no proxy in front. | no |
| `PYEXCHANGE_DIRECT_WEB_HOST` | empty | In direct mode, the Host name served as the web UI (`webmail.example.org`). Required with direct TLS. | no |
| `PYEXCHANGE_DKIM_DIR` | /etc/pyexchangeserver/dkim | Directory where the keys made by the admin panel and the setup wizard are kept. | no |
| `PYEXCHANGE_DKIM_DOMAIN` | empty | Primary DKIM signing domain. Signing is on only when this, the selector and the key path are all set. | no |
| `PYEXCHANGE_DKIM_KEYS` | empty | More DKIM keys, one per mail domain: comma-separated `domain:selector:key-path`. A message is signed with the key of its From domain, else with the primary key. | no |
| `PYEXCHANGE_DKIM_KEY_PATH` | empty | Path of the primary DKIM private key (PEM). | no |
| `PYEXCHANGE_DKIM_SELECTOR` | empty | Selector of the primary DKIM key. | no |
| `PYEXCHANGE_DMARC_REPORT_ADDRESS` | empty | Mailbox that receives the DMARC aggregate reports (the `rua=` address). Unset: the one local user named `dmarc-reports@...`. | yes |
| `PYEXCHANGE_FORWARDER_PROVIDERS` | empty | Comma-separated `domain=authserv-id` pairs added to the built-in providers (Outlook.com and Gmail) of the trusted-forwarders setting in webmail, for example a Google Workspace domain: `example.com=mx.google.com`. A user can list an address of these domains as an account they forward from. Empty: only the built-in providers. | no |
| `PYEXCHANGE_GREYLIST` | on | Answer `451 4.7.1` at the end of DATA when rspamd asks for a deferral. Does nothing without rspamd. | yes |
| `PYEXCHANGE_GREYLIST_MIN_WAIT` | 300.0 | Seconds after the first deferral from which the same message is accepted whatever rspamd says. | yes |
| `PYEXCHANGE_HELO_FORGERY_REJECT` | on | Refuse (`550 5.7.1`, at MAIL FROM) an unauthenticated client that greets with this server"s own name, one of its mail domains or its address. | yes |
| `PYEXCHANGE_HELO_NAME` | empty | Name the server gives in its SMTP greeting and in outbound EHLO. Set it to the mail host name (`mail.example.org`); the reverse DNS of the sending address should match it. | no |
| `PYEXCHANGE_HELO_OWN_NAMES` | empty | Comma-separated host names, domains or addresses to treat as this server"s own for that check, besides those derived from the other settings. | no |
| `PYEXCHANGE_HTTP_HOST` | 127.0.0.1 | Bind address of the listener for ActiveSync, EWS and Autodiscover. Comma-separated; list one IPv4 and one IPv6 address (`0.0.0.0,::`) for both families, because a bare `::` is IPv6 only. The first-run wizard and direct TLS default to `0.0.0.0`. | no |
| `PYEXCHANGE_HTTP_MAX_BODY_BYTES` | 67108864 | Largest request body of that listener, in bytes (64 MiB: room for a 32 MiB message in base64 inside an EWS request). | no |
| `PYEXCHANGE_HTTP_MAX_CONNECTIONS` | 512 | Most open connections in all on the direct-mode listeners (443 and 80). Connections past it are closed as they open. | no |
| `PYEXCHANGE_HTTP_MAX_CONNECTIONS_PER_ADDRESS` | 64 | Most open connections per client address (IPv6 per /64) on the direct-mode listeners. | no |
| `PYEXCHANGE_HTTP_PORT` | 8443 | Port of that listener. It serves TLS when `PYEXCHANGE_TLS_CERT` and `PYEXCHANGE_TLS_KEY` are set, plain HTTP otherwise. | no |
| `PYEXCHANGE_INBOUND_AUTH` | on | Check SPF, DKIM, DMARC and ARC on inbound mail and stamp an Authentication-Results header; a message that fails its sender domain's DMARC policy goes to Junk. Off: `0`, `false` or `no` (only behind another filter that already did these checks). | yes |
| `PYEXCHANGE_INBOUND_AUTHSERV_ID` | empty | The authserv-id in that header. Unset: `PYEXCHANGE_HELO_NAME`, else the host name of the machine. | no |
| `PYEXCHANGE_LOG_LEVEL` | INFO | Level of the server"s own log: DEBUG, INFO, WARNING, ERROR or CRITICAL. An invalid value falls back to INFO. | yes |
| `PYEXCHANGE_MAX_HEADER_BYTES` | 262144 | Largest header block of a message, in bytes, at every way in (SMTP, EWS, ActiveSync). | no |
| `PYEXCHANGE_MAX_HEADER_FIELDS` | 1024 | Most header fields in one header block. | no |
| `PYEXCHANGE_MAX_HEADER_FIELD_BYTES` | 32768 | Largest single header field, in bytes. | no |
| `PYEXCHANGE_MAX_MIME_PARTS` | 500 | Most MIME parts in one message. | no |
| `PYEXCHANGE_MIGRATIONS_DIR` | empty | Directory of the Alembic migrations the server applies when it starts. Unset: the `migrations` directory next to the code. | no |
| `PYEXCHANGE_MSA_HOST` | 127.0.0.1 | Bind addresses of the submission listeners, comma-separated. Defaults to `0.0.0.0` with direct TLS or trusted proxies. | no |
| `PYEXCHANGE_MSA_SMTPS_PORT` | 1465 | Port of authenticated submission with implicit TLS (465 in production). Needs a certificate. | no |
| `PYEXCHANGE_MSA_SUBMISSION_PORT` | 1587 | Port of authenticated submission with STARTTLS (587 in production). Needs a certificate. | no |
| `PYEXCHANGE_OUTBOUND_SOURCE_IP` | empty | Local address to bind for outbound delivery. Pins the sending address (for reverse DNS and SPF) and forces its family. Unset: the operating system chooses. | no |
| `PYEXCHANGE_RSPAMD_CONTROLLER_URL` | empty | Base URL of rspamd"s controller. Unset: the host of `PYEXCHANGE_RSPAMD_URL` on port 11334. | no |
| `PYEXCHANGE_RSPAMD_PASSWORD` | empty | rspamd controller password, used to teach rspamd from the user"s Junk moves. Secret. | managed |
| `PYEXCHANGE_RSPAMD_TIMEOUT` | 5.0 | Seconds to wait for rspamd on each request. | no |
| `PYEXCHANGE_RSPAMD_URL` | empty | Base URL of rspamd"s scanning worker (`http://127.0.0.1:11333`). Empty: no spam filtering, and no request is ever made. | managed |
| `PYEXCHANGE_SELF_RESTART` | off | Restart by itself to apply settings (as in Docker) under systemd with `Restart=always` and no helper. | no |
| `PYEXCHANGE_SETUP_PORT` | empty | Port of the first-run wizard. The wizard runs only while this is set, setup is not finished and the database has no user. | no |
| `PYEXCHANGE_SMARTHOST` | empty | `host:port` of a relay for outbound mail. Unset: the server delivers directly to each recipient"s mail exchanger. | yes |
| `PYEXCHANGE_SMARTHOST_PASSWORD` | empty | SMTP AUTH password for the smarthost. Secret. | yes |
| `PYEXCHANGE_SMARTHOST_USER` | empty | SMTP AUTH user for the smarthost. Unset: no authentication. | yes |
| `PYEXCHANGE_SMTP_AUTH_MESSAGES_PER_HOUR` | 500 | Most messages per signed-in account in an hour (an authenticated session is limited by account, not by address). | yes |
| `PYEXCHANGE_SMTP_AUTH_RECIPIENTS_PER_MESSAGE` | 500 | Most recipients in one message from a signed-in account. | yes |
| `PYEXCHANGE_SMTP_CONNECTIONS_PER_MINUTE` | 30 | Most new connections per client address in a minute. | yes |
| `PYEXCHANGE_SMTP_DATA_MEMORY_MIB` | 128 | MiB of message data that SMTP connections may hold in memory at once while a message is still arriving (`451 4.3.2` for the message that goes over). Keep it well below the server's memory. | no |
| `PYEXCHANGE_SMTP_DATA_TIMEOUT` | 900.0 | Seconds one message may take to arrive after DATA; the connection is dropped after it. | no |
| `PYEXCHANGE_SMTP_HOST` | 127.0.0.1 | Bind address(es) of the inbound SMTP listener (port 25 in production), comma- separated like `PYEXCHANGE_HTTP_HOST`. Defaults to `0.0.0.0` with direct TLS or trusted proxies. | no |
| `PYEXCHANGE_SMTP_INBOUND_AUTH_CONCURRENCY` | 3 | Most inbound messages at once in their SPF, DKIM and DMARC checks (whose DNS lookups can take seconds each); the others wait, then get `451 4.3.2`. Keeps a sender with dead name servers from using up the workers that sign-ins and syncs share. | no |
| `PYEXCHANGE_SMTP_LIMITS` | on | Turn the SMTP connection and message limits on or off. | yes |
| `PYEXCHANGE_SMTP_LIMIT_EXEMPT` | empty | Comma-separated addresses and CIDR ranges that no SMTP limit and no HELO check applies to. Loopback and the server"s own addresses are always exempt. | yes |
| `PYEXCHANGE_SMTP_MAX_CONNECTIONS` | 10 | Most open connections per client address (IPv6 per /64). | yes |
| `PYEXCHANGE_SMTP_MAX_TOTAL_CONNECTIONS` | 200 | Most open SMTP connections in all, whatever the client addresses (`421 4.3.2` above it). | no |
| `PYEXCHANGE_SMTP_MESSAGES_PER_CONNECTION` | 100 | Most messages in one SMTP session. | yes |
| `PYEXCHANGE_SMTP_MESSAGES_PER_HOUR` | 200 | Most messages per client address in an hour. | yes |
| `PYEXCHANGE_SMTP_MIN_FREE_MIB` | 512 | MiB that must stay free on the database's volume for mail to be accepted; below it `MAIL FROM` and the end of DATA are answered `452 4.3.1` and the sender retries. Keep it above a few of the largest messages. | no |
| `PYEXCHANGE_SMTP_MX_AUTH` | off | Offer SMTP AUTH after STARTTLS on the inbound listener for older devices that can only submit on port 25. Requires a TLS certificate and key. | no |
| `PYEXCHANGE_SMTP_PORT` | 8025 | Port of the inbound SMTP listener. The default is for development; production uses 25. | no |
| `PYEXCHANGE_SMTP_RECIPIENTS_PER_MESSAGE` | 100 | Most recipients in one message from an unauthenticated client. | yes |
| `PYEXCHANGE_SRS_DOMAIN` | empty | Domain under which rewritten return addresses are made. | no |
| `PYEXCHANGE_SRS_SECRET` | empty | Secret for Sender Rewriting, used when a rule forwards mail. Unset: SRS is off. Secret. | no |
| `PYEXCHANGE_STATE_DIR` | empty | Directory for what the server makes itself: the setup certificate, the ACME account and the certificates it orders. Also holds the restart marker used to apply settings. | no |
| `PYEXCHANGE_TLS_CERT` | empty | Certificate chain (PEM) for SMTP STARTTLS, submission and the HTTPS listeners. Submission on 587 and 465 starts only when a certificate is set. | no |
| `PYEXCHANGE_TLS_KEY` | empty | Private key (PEM) of that certificate. | no |
| `PYEXCHANGE_TLS_RELOAD_INTERVAL` | 3600.0 | Seconds between checks for a renewed certificate file; `0` turns the check off. A renewed pair is loaded without a restart. | no |
| `PYEXCHANGE_TRUSTED_PROXIES` | empty | Comma-separated addresses and CIDR ranges of reverse proxies whose `X-Real-IP` and `X-Forwarded-For` headers are believed. Empty: no header is believed. The web UI refuses to start with a port set and this empty, unless direct TLS is on (then the client address is the socket"s). | no |
| `PYEXCHANGE_WEB_DEV` | off | Development only: an `http://` loopback origin, no `Secure` cookie. Refused unless the web host is a loopback address. Never set it on a server. | no |
| `PYEXCHANGE_WEB_HOST` | the value of `PYEXCHANGE_HTTP_HOST` | Bind address(es) of the web UI listener. | no |
| `PYEXCHANGE_WEB_MAX_BODY` | the value of `PYEXCHANGE_HTTP_MAX_BODY_BYTES` | Largest upload to the web UI, in bytes. A message carries at most 35 MiB of attachments in all, so a value below that lowers the limit. | no |
| `PYEXCHANGE_WEB_MAX_STREAMS` | 200 | Most open live-update streams across all users. | no |
| `PYEXCHANGE_WEB_ORIGIN` | empty | The public origin of the web UI, `https://webmail.example.org`. Required when the web UI is on; used for origin checks and cookies, never taken from the Host header. | no |
| `PYEXCHANGE_WEB_PORT` | empty | Port of the web UI"s own listener. Empty: the web UI is off, unless direct TLS is on. | no |
| `PYEXCHANGE_WEB_REQUIRE_TOTP` | off | Send a user without two-step sign-in to set it up before anything else opens. An unreadable value counts as on. | no |
| `PYEXCHANGE_WEB_WARM_INTERVAL` | 60 | Seconds between the web UI's keep-warm reads: for each user with a live web session (a few at most per round) the server reads and renders the Inbox page as the page itself does and throws the result away, so that the first open after a quiet period does not wait for code and database pages to come back from swap. It writes nothing. `0` turns it off. | no |

### Settings the admin panel can edit

The key is the environment name without `PYEXCHANGE_`. A secret is write-only once saved.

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

These two are written by the Anti-spam panel when it starts or stops the bundled
rspamd, and cannot be typed in:

| Key | Label | Help | Secret |
|---|---|---|---|
| `RSPAMD_URL` | rspamd address | where rspamd listens | no |
| `RSPAMD_PASSWORD` | rspamd password | the controller password | yes |
<!-- /settings -->

## Things that are not settings

Some limits are constants in the code, not environment variables: a message of at most 32 MiB on port 25 and 48 MiB
on submission (587 and 465), 20 refused recipients before a session is cut, at most 100 TLS handshakes at once on
port 465 and 10 seconds to finish one, and 35 MiB of attachments in a message from the web UI. Change them by
changing the code.
