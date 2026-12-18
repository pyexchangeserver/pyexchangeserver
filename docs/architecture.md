# Architecture

This page describes how the server is built, for someone who wants to run it, review it or change it. It
describes the code as it is. The protocol lists are in [protocol-coverage.md](protocol-coverage.md); how the
tests are arranged is in [testing.md](testing.md).

## One process

pyexchangeserver is a single Python process (`pyexchange`, `src/pyexchangeserver/__main__.py`) built on
asyncio. It holds:

* the HTTP front: Exchange ActiveSync (EAS) at `/Microsoft-Server-ActiveSync`, Exchange Web Services (EWS) at
  `/EWS/Exchange.asmx`, Autodiscover at `/autodiscover/autodiscover.xml` (and a JSON form), and, when
  `PYEXCHANGE_WEB_PORT` is set or direct mode is on, the web UI (webmail, calendar, contacts, reminders, notes,
  settings) and the admin panel;
* an inbound SMTP listener (aiosmtpd) for mail from other servers, and two authenticated submission listeners
  for mail clients: STARTTLS on the submission port and implicit TLS on the SMTPS port;
* the outbound relay: a periodic worker that drains the send queue and delivers each message;
* small periodic tasks: pruning idle EWS notification subscriptions, reloading a renewed TLS certificate,
  renewing the certificate in direct mode, and reclaiming blobs that nothing refers to any more.

Everything shares one SQLite database. There is no separate mail store, queue or cache service. The one
optional outside helper is rspamd, which scores inbound mail when `PYEXCHANGE_RSPAMD_URL` is set.

```
                     Apple clients                       other mail servers
         iPhone/iPad (EAS 16.1)   Mac (EWS)  browser        |            ^
                    |                |          |           v 25         | outbound
                    v                v          v      +---------+   +-------------+
              +-----------------------------------+    | inbound |   |    relay    |
              |  HTTP front (aiohttp)             |    |  SMTP   |   | smarthost   |
              |  EAS | EWS | Autodiscover | web   |    +----+----+   | or direct MX|
              +----------------+------------------+         |        +------^------+
   587 / 465 submission ------+ |                            |               |
   (authenticated SMTP)       | |                            v               |
                              v v                +--------------------+     |
                        +---------------+        |  delivery, rules,  |     |
                        |  submission   |------->|  meetings, OOF     |     |
                        |  (one gate)   |        +---------+----------+     |
                        +-------+-------+                  |                |
                                |                          v                |
                                |             +---------------------------+ |
                                +------------>|  store (SQLite, SQLAlchemy)|-+
                                  send queue  |  items, blobs, sync state  |
                                              +---------------------------+
```

### Ports and TLS modes

The ports are settings (`src/pyexchangeserver/config.py`). The defaults are chosen for a process that does not
run as root: HTTPS on 8443, inbound SMTP on 8025, submission on 1587, SMTPS on 1465. The Docker image
(`Dockerfile`, `compose.yaml`) listens on 8443, 8080, 2525, 2587, 2465 and 8445 inside the container and the
compose file publishes them as 443, 80, 25, 587, 465 and 8445. Port 8445 serves the first-run wizard.

There are two ways to face the internet:

* **Direct mode** (`PYEXCHANGE_DIRECT_TLS`, set by the setup wizard). The server terminates TLS itself. One
  TLS listener serves two applications chosen by the `Host` header: the web host goes to the web UI and the
  admin panel, any other host goes to the protocol app (`src/pyexchangeserver/direct.py`). A plain listener on
  the HTTP port answers ACME HTTP-01 challenges and redirects everything else to HTTPS. The server orders its
  Let's Encrypt certificate through the wizard and renews it daily (`certrenewal.py`), and picks up a renewed
  certificate without a restart (`tlsreload.py`). The client address is the socket's peer.
* **Behind a reverse proxy.** The proxy terminates TLS and forwards to the HTTP listener (and to the web
  listener on `PYEXCHANGE_WEB_PORT`). `PYEXCHANGE_TRUSTED_PROXIES` names the proxies whose `X-Real-IP` and
  `X-Forwarded-For` headers are believed; without it the per-IP login limiter for EAS and EWS is off, because
  every request would appear to come from the proxy (`httpguard.py`). Setting `PYEXCHANGE_WEB_PORT` also
  requires `PYEXCHANGE_WEB_ORIGIN` and `PYEXCHANGE_TRUSTED_PROXIES`; the server refuses to start without them
  (`Config.web_startup_errors`). SMTP is never behind the HTTP proxy: ports 25, 587 and 465 are bound by the
  server (or published by Docker).

If the HTTP listener has a certificate and key (`PYEXCHANGE_TLS_CERT`, `PYEXCHANGE_TLS_KEY`) it serves TLS
itself; otherwise it serves plain HTTP for a proxy.

### First-run setup mode

If `PYEXCHANGE_SETUP_PORT` is set, the database has no user and `setup_complete` is not recorded, the process
starts only the setup wizard (`src/pyexchangeserver/setup/`) on that port. In that mode there is no SMTP, EAS,
EWS or web UI. The wizard checks DNS and ports (`setup/preflight.py`), orders a certificate, creates the first
administrator and records the settings, and the process then restarts into normal operation. In Docker the
restart is the container's own restart policy.

## The store

`src/pyexchangeserver/store/` is the protocol-agnostic core. Nothing in it imports EAS, EWS, SMTP or the web
packages; those are projections over the model it defines.

* **Database.** SQLite through SQLAlchemy 2, in WAL mode with a busy timeout and enforced foreign keys
  (`store/database.py`). One writer at a time is the design: long-polling clients mean many idle connections
  and few writes. Reads use their own sessions.
* **Schema and migrations.** The models are in `store/models.py`. On start the server creates any missing
  tables (`init_schema`). Changes to existing tables are Alembic migrations in `migrations/versions/`; the
  systemd deploy tooling runs `alembic upgrade head` before it restarts the server. The Docker image carries
  `alembic.ini` and the migrations; the Docker install guide says how an upgrade applies them.
* **Item model.** A mailbox holds folders; a folder holds items. Every kind of item (mail, appointment,
  contact, task, note) is one `item` row with a small set of common columns (class, subject, dates, flags) plus
  a property bag: `item_property` rows of key and value. Protocol-specific fields live in the bag, so EAS, EWS
  and the web UI read and write the same stored item and differ only in how they translate it. Recipients and
  attachments have their own tables. Shared rules for what a contact or a task is called live in top-level
  modules (`contactfields.py`, `taskstate.py`, `appointments.py`) so the front ends do not carry copies.
* **Blob store.** Message bodies and attachment content are stored once by SHA-256 in `blob`, with the bytes in
  a write-once `blob_data` row and a reference count (`store/blobstore.py`). Bytes move through SQLite's
  incremental blob I/O so a large message is not copied several times in memory (`store/blobio.py`). A blob
  whose last reference goes is deleted after the commit, in batches (`store/garbage.py`); a startup pass and
  the relay loop reclaim what a crash left behind. The raw message bytes are kept authoritative.
* **Change tracking and sync.** Every mutation goes through `store/service.py`, which allocates a change number
  and stamps the rows; deletions leave tombstones. The sync engine (`store/sync.py`) answers "the ordered
  changes in this scope since this watermark" for both EAS Sync/FolderSync and EWS SyncFolderItems /
  SyncFolderHierarchy. Each mailbox has a random sync epoch, carried in every token, so after a database is
  restored from a backup (with the change counter rolled back) `pyexchange-admin reset-sync --all` rolls them and
  clients resynchronise instead of silently missing changes (`store/epoch.py`); the server does not detect a restore itself. Device records, held Ping requests and the per-client state are tables too.
* **Change notification.** After a commit, `store/changes.py` wakes the EAS Ping long-polls and the EWS
  streaming subscriptions through the in-process notification bus (`eas/notify.py`).

## Inbound mail

Port 25 is served by `smtp/inbound.py` (an aiosmtpd handler) with limits in `smtp/limits.py` (connections,
messages and recipients per client, refused recipients per session) and a replacement for aiosmtpd's DATA stage
that reads a message into one buffer (`smtp/datastage.py`). It accepts mail only for local recipients; it is
not a relay. For each message it:

1. checks the HELO name against a forgery of this server's own name (`smtp/helo.py`);
2. verifies SPF, DKIM and ARC and evaluates DMARC with the Public Suffix List, over the body in pieces
   (`smtp/instream.py`) so a large message is never copied whole;
3. asks rspamd for a score and an action when configured (`rspamd.py`), and honours its request to defer a
   suspicious first-time sender (greylisting, `smtp/greylist.py`); the user's Junk and Not-Junk moves teach
   rspamd;
4. adds an `Authentication-Results` header and files the message in each recipient's Inbox through
   `delivery.py`, which parses the MIME once and stores the item through the store's write path.

Delivery then runs the recipient's inbox rules (`rules/engine.py`: move, copy, mark read, delete, categorise,
and forward, redirect or reply). A forward or redirect rewrites the envelope sender with SRS so the forwarded
copy passes SPF at the next hop (`smtp/srs.py`), and a redirect is ARC-sealed (`smtp/arcseal.py`). Those
messages are recorded during the delivery and composed after it (`pendingsend.py`). Out-of-Office replies come
from `oof.py`, which both EWS and EAS write the settings for. A meeting invitation in the mail is recognised
and handled as described below.

Inbound probes (`adminops/probes.py`) are temporary addresses an administrator opens to see a
test mail arrive and what SPF, DKIM and DMARC said about it; the message itself is discarded.

## The send path

Every way of sending ends in the same function, `smtp/submission.py:submit`: EAS SendMail, SmartReply and
SmartForward, EWS CreateItem and SendItem (through `outgoing.py`), authenticated SMTP submission
(`smtp/msa.py`), and the web UI. The steps are:

1. **One identity gate.** `enforce_send_identity` decides which From a client may use: its own address or one
   of its aliases. No surface is believed, so an authenticated user cannot send as someone else
   (`sendidentity.py`).
2. The message is normalised (Date, Message-ID, header size limits) and composed from the stored draft when
   there is one (`compose.py`).
3. Recipients on this server are delivered to directly through the inbound path; the rest are written to the
   `outbound_message` table. A crash never loses accepted mail, because the queue is durable. A copy is saved
   to Sent Items when the client asks for it.
4. The relay worker (`smtp/outbound.py`) drains the queue. It signs with the DKIM key of the sender's domain
   (`adminops/dkim.py` keeps one key per domain and reloads without a restart) and delivers either through a
   smarthost (`PYEXCHANGE_SMARTHOST`) or straight to each recipient's MX. Status is kept per recipient: a
   transient failure retries only the recipients still pending, and a permanent failure produces a
   non-delivery report in the sender's Inbox (`smtp/dsn.py`).
   A receiving server may take only a few recipients in one transaction and answer `452 4.5.3 Too many
   recipients` to the rest (Microsoft 365 does, after the first). The relay then starts a new transaction on the
   same connection for the recipients that got that answer (RFC 5321 section 4.5.3.1.10), again and again while a
   round delivers to somebody, so one attempt reaches them all instead of one per retry. It stops when a round
   makes no progress, when the server closes the connection or fails a transaction, after 500 extra rounds or
   ten minutes; whoever is left is transient and goes by the normal backoff. Only a 452 with the enhanced code
   4.5.3 (or none) starts a round; every other answer is what it was.

Messages of one megabyte or more take one of two "large send" slots before they are prepared
(`smtp/submission.py`), and the process hands memory back to the system when no large send is left
(`memtrim.py`), so a few large attachments from a phone cannot exhaust a small host.

## Meetings and iMIP

Invitations are the same item on every surface. `meetings.py` holds the workflow over the stored appointment:
the organiser's invitations, updates and cancellations, attendee status tracking, and answering an invitation
(`meetinganswers.py`: Accept, Maybe, Decline, for the series or one occurrence). `content/imip.py` builds and
reads iCalendar messages (iMIP); `content/recurrence.py` and `occurrences.py` expand a recurring series into
occurrences and exceptions; `freebusy.py` answers "when is this person busy" for EWS GetUserAvailability and
EAS ResolveRecipients from the stored calendars. Time zones are handled in `content/wintz.py`, `tzblob.py` and
`windows_zones.py` (Windows zone ids and the binary zone blobs Apple clients send). Resource mailboxes (rooms)
can auto-answer invitations.

## Authentication and limits

The protocols use HTTP Basic or SMTP AUTH over TLS. Account passwords use Argon2id (`security.py`).
For accounts with two-step sign-in the protocols require a server-generated app password
(`store/app_passwords.py`). The server checks enrollment before the password cache and reads the
device credential on every request. An authenticated SMTP connection remembers its credential id
and rechecks it on each submission. One limiter (`authlimit.py`) counts distinct failed credentials
per source address and blocks the address with a growing delay. It covers SMTP and, with direct
TLS or a trusted proxy, EAS, EWS and Autodiscover.
The web UI has its own sessions, optional two-step sign-in (TOTP) and origin checks (`web/core/`). The admin
panel can be limited to a list of addresses (`PYEXCHANGE_ADMIN_ALLOW_IPS`).

## The admin panel, the CLI and the helper

* `pyexchange-admin` (`src/pyexchangeserver/admin/cli.py`) is the command line: accounts, aliases, mailboxes,
  DKIM keys, repair and integrity tools, blob-store checks.
* The admin panel (`web/apps/admin/`) is the same operations in the browser. Both use `adminops/`, which
  imports the store and the configuration and never the web or protocol packages, so the two surfaces cannot
  diverge. Long operations (emptying a mailbox, re-reading mail, integrity checks) run one at a time as
  background jobs (`adminops/jobs.py`). Every change an administrator makes is written to an audit table, and
  the audit row hashes are also sent to the helper, where the database cannot reach them.
* **The root helper** (systemd installs only). A server that runs unprivileged and sandboxed cannot restart
  itself, turn rspamd on, write backup settings or read the journal. `deployment/ops/pyx_admin_helper.py` is a
  small root service on a Unix socket, started by systemd socket activation. It uses only the standard library,
  accepts one JSON request per connection from a fixed table of verbs with strict schemas, checks the caller's
  user id, and never takes a path or a command as an argument. `adminops/helperclient.py` is the server's side.
  Without the helper the panels show the commands to run by hand. In Docker there is no helper: the process
  restarts itself and the container's restart policy brings it back (`adminops/selfrestart.py`,
  `PYEXCHANGE_DEPLOYMENT=docker`).

## Operations tooling

`deployment/ops/` holds the tooling for a systemd install; none of it is part of the running server.

* `deploy.sh` and `rollback.sh` (installed as `pyx-deploy` and `pyx-rollback`) move the checkout to a release
  or back: a verified database copy, `uv sync`, migration, restart, smoke test, and an automatic return to the
  previous code if the smoke test fails.
* `pyxops/` is the Python side, standard library only apart from `boto3`: the database copy, the migration
  plan, the deploy record, the smoke test, the five-minute monitor with de-duplicated alerts, the nightly
  config bundle (encrypted, with retention), the weekly restore drill, the weekly DMARC digest, and disaster
  recovery fetching.
* Litestream continuously replicates the database to object storage (`litestream.yml`, `pyx-litestream`).
* The systemd units and timers for all of the above, and `install.sh`, which installs them idempotently.

The ops tooling lives outside the application checkout on purpose (it is copied to `/usr/local/lib/pyx-ops`),
so rolling the checkout back can never remove the tool that rolls it back. See the operations guide for the
procedures.

## Package layout

Under `src/pyexchangeserver/`:

| Package | Role |
|---|---|
| `store/` | Models, change numbers, sync engine, blob store, special folders, permissions, search; no protocol code |
| `eas/` | ActiveSync: WBXML codec and code pages, transport and auth, `commands/` (one module per command), `dataclasses/` (mail, calendar, contacts, tasks, notes as EAS elements), Ping, sync keys |
| `ews/` | EWS: SOAP transport, `operations/` (one module per operation), item and folder serializers, item ids, sync state, AQS query strings, notifications |
| `autodiscover/` | POX Autodiscover for ActiveSync and Outlook-schema clients, and the JSON form |
| `smtp/` | Inbound handler, submission and MSA listeners, outbound relay, DSN, SRS, ARC sealing, greylisting, limits, streaming DKIM/ARC |
| `content/` | MIME, headers, TNEF, HTML and text conversion, iMIP, recurrence, time zones, conversation threading |
| `rules/` | Delivery-time inbox rule engine |
| `web/` | The web UI: `core/` (app, sessions, security, rendering), `apps/` (mail, calendar, contacts, reminders, notes, settings, admin), static files |
| `adminops/` | Logic shared by the CLI and the admin panel: accounts, domains, DKIM, DNS checks, certificates, queue, jobs, helper client, audit |
| `admin/` | The `pyexchange-admin` command line |
| `setup/` | The first-run wizard |

Top-level modules are the seams several packages share: `delivery.py` (filing a message), `outgoing.py`
(sending a stored draft), `meetings.py`, `meetinganswers.py`, `freebusy.py`, `oof.py`, `itemactions.py` and
`folderactions.py` (what a user does to messages and folders, once for EAS, EWS and the web), `compose.py`,
`rspamd.py`, `authlimit.py`, `httpguard.py`, `accesslog.py`, `direct.py`, `certrenewal.py`, `tlsreload.py`,
`trafficcapture.py` (records the traffic of designated test mailboxes) and `capture.py`
(`pyexchange-capture`, a logging stub that records what a client sends to the three Exchange URLs).
Outside the package: `migrations/` (Alembic), `deployment/` (Docker and systemd material), `interop/` and
`.github/workflows/` (Microsoft's protocol test suites), `tests/`, `scripts/`.

The import rules are enforced by tests: the store imports no protocol package, `adminops` imports no front end,
and nothing outside `web/` imports it (`tests/web/test_import_rules.py`).
