# How the server works

You flag a message on your iPhone. A moment later it appears flagged in Mail on your Mac. The phone uses
Exchange ActiveSync (EAS), the Mac uses Exchange Web Services (EWS), and both read the same row in SQLite.
Webmail reads it too. To understand a discrepancy, follow one change through the system.

| What you want to trace | Start here |
|---|---|
| A change that reached one device but missed another | [How a change reaches a device](#how-a-change-reaches-a-device) |
| An incoming message, rule or automatic reply | [Receiving mail](#receiving-mail) |
| A draft, a delayed send or a bounce | [Sending mail](#sending-mail) |
| An invitation or a recurring event | [Meetings and time zones](#meetings-and-time-zones) |
| Connection failures at setup or after an upgrade | [Startup and ports](#startup-and-ports) and [sign-in](#sign-in-and-access) |
| A browser feature or a maintenance job | [Web apps and administration](#web-apps-and-administration) |
| The module or test to change | [Source map](#source-map) and [testing guide](testing.md) |

## One process

The `pyexchange` command starts an asyncio process. It runs the HTTP and SMTP listeners, the outbound queue,
and background work such as certificate renewal, EWS subscription expiry and blob cleanup. A basic install
needs only the process and its database. You can add rspamd for filtering, Litestream for backups and a monitor
for operational checks. [Entry point](../src/pyexchangeserver/__main__.py)

```mermaid
flowchart TD
    phone[iPhone or iPad] -->|EAS| http[HTTP and Autodiscover]
    mac[Mac] -->|EWS| http
    browser[Browser] --> web[Web apps]
    smtp[Mail client] -->|587 or 465| submit[Submission]
    http --> submit
    web --> submit
    mx[Other mail servers] -->|25| inbound[SMTP checks]
    inbound --> delivery[Local delivery and rules]
    submit -->|Local recipients| delivery
    submit -->|Remote recipients| queue[Outbound queue in SQLite]
    delivery --> store[(Mailbox data in SQLite)]
    http <--> store
    web <--> store
    queue --> relay[Relay]
    relay -->|Direct MX or smarthost| mx
```

## How a change reaches a device

1. **Read the request.** The phone sends a `Sync` command to `/Microsoft-Server-ActiveSync`. The server
   decodes WBXML, checks the account and opens the target mailbox. On a Mac, SOAP operations arrive at
   `/EWS/Exchange.asmx`. Each protocol translates between its wire format and the shared mailbox model.
2. **Write once.** `store/service.py` assigns a change number and updates the item. A deletion leaves a
   tombstone so a device that was offline can remove its copy. SQLite allows one writer at a time. The
   server uses SQLAlchemy 2, write-ahead logging (WAL), foreign keys, a busy timeout and separate read
   sessions. Long polls spend most of their time asleep.
3. **Wake listeners after commit.** `store/changes.py` publishes a notification on the in-process bus in
   `eas/notify.py`. This wakes pending EAS `Ping` requests and EWS streaming subscriptions.
4. **Read the changes.** The Mac calls `SyncFolderItems` with the last sync state it received.
   `store/sync.py` returns changes after the last acknowledged position, called the watermark. The same
   engine feeds EAS `Sync` and the folder hierarchy operations `FolderSync` and `SyncFolderHierarchy`.
   The protocol layers also track device state, filters and page boundaries.

**After restoring a database**, run `pyexchange-admin reset-sync --all`. A backup can roll the change counter
back while a phone still has a newer token. Resetting each mailbox's random sync epoch invalidates old tokens
and makes devices resynchronise. The server needs the operator to signal a restore. [Recovery procedures](operations.md)

### What an item contains

A mailbox contains folders, and each folder contains items. A message, appointment, contact, task or note has
an `item` row for common values such as subject, class, flags and dates. Additional properties live in
`item_property`. Recipients and attachments have their own tables. Shared modules such as `contactfields.py`,
`taskstate.py` and `appointments.py` keep names, dates and other behaviour consistent across clients.

The original MIME bytes are authoritative for mail. The store identifies content by SHA-256 and counts its
references in `blob`. A write-once `blob_data` row holds the bytes. Incremental I/O keeps large attachments
from occupying several buffers at once. After the last reference disappears, the server reclaims the data
in batches after commit. Startup and the relay loop also collect leftovers after a crash.
[Models](../src/pyexchangeserver/store/models.py) · [Blob store](../src/pyexchangeserver/store/blobstore.py) · [I/O](../src/pyexchangeserver/store/blobio.py) · [Cleanup](../src/pyexchangeserver/store/garbage.py)

## Receiving mail

Other servers deliver to port 25. For an unauthenticated sender, the inbound listener accepts local
recipients only. The path through `smtp/inbound.py` explains where to look when mail is delayed or goes to Junk.

| Step | What happens | Code |
|---|---|---|
| Connection and envelope | Cap connections, messages, recipients and refusals. Check whether the client claims the server's own name. | `smtp/limits.py`, `smtp/helo.py` |
| Message data | Read SMTP DATA into one buffer. Check SPF, DKIM and ARC, streaming the body through signature verification. Evaluate DMARC using the Public Suffix List. | `smtp/datastage.py`, `smtp/instream.py` |
| Filtering | If enabled, ask rspamd for a score and action. Greylisting asks a suspicious first-time sender to retry (rspamd's greylist verdict). Junk and Not Junk actions train the filter. | `rspamd.py`, `smtp/greylist.py` |
| Delivery | Add `Authentication-Results`, parse MIME once and file each recipient's copy. | `delivery.py` |
| Inbox rules | Apply moves, copies, read flags, deletion, categories, forwards, redirects and replies. | `rules/engine.py` |

A rule can generate a new message. Delivery records that work during the transaction and `pendingsend.py`
composes it after commit. Sender Rewriting Scheme (SRS) rewrites the envelope sender for forwarding and
redirection. Redirects can carry an ARC seal. `oof.py` handles Out of Office settings for both protocols.
An external automatic reply requires a local SPF or DKIM pass aligned with the From domain. A message can
reach the Inbox and still fail this test. [Mail decisions](decisions.md) · [Rules editor](rules-editor.md)

For a delivery check, an administrator can open a temporary probe address. `adminops/probes.py` reports
arrival and the authentication results, then discards the message.

## Sending mail

Start with `smtp/submission.py` and its `submit` function. It serves EAS `SendMail`, `SmartReply` and
`SmartForward`, EWS `CreateItem` and `SendItem` through `outgoing.py`, authenticated SMTP through
`smtp/msa.py`, and webmail.

1. `enforce_send_identity` checks that the sender may use the From address. `sendidentity.py` handles the
   account and its aliases.
2. `compose.py` builds the message from a stored draft where appropriate. Submission normalises Date and
   Message-ID and applies header limits. A stored draft gets the time it is sent as its Date; a finished
   message keeps the one it came with.
3. Local recipients go through delivery. Remote recipients enter the durable `outbound_message` queue.
   The server files a Sent Items copy when requested. A scheduled message waits in the Outbox until its
   send time. [Scheduling rules](send-later.md)
4. `smtp/outbound.py` signs outgoing mail with the sender domain's DKIM key when configured, then sends
   through `PYEXCHANGE_SMARTHOST` or directly to each destination's MX. `adminops/dkim.py` can reload
   per-domain keys while the server runs.

**When some recipients get mail and others do not**, check the per-recipient queue state. Temporary failures
retry only the pending recipients. Permanent failures produce a delivery report in the sender's Inbox
(`smtp/dsn.py`). For `452 4.5.3 Too many recipients` or a bare `452`, the relay can retry the remaining
recipients in new transactions on the same connection. It stops after 500 extra rounds, ten minutes, a
failure, a closed connection or a round without progress. The remaining recipients follow normal backoff.
[SMTP retry rationale](decisions.md#pd-9-retry-recipient-limits-on-the-same-connection)

**When attachments put pressure on memory**, check the two large-send slots in `smtp/submission.py`.
A message of at least 1 MiB takes a slot before preparation. After the last large send finishes, `memtrim.py`
asks the allocator to release memory. [Measure a send](../scripts/send1_measure/README.md)

## Meetings and time zones

An invitation arrives as mail and updates a stored appointment. `content/imip.py` reads and writes the
iCalendar mail format (iMIP). `meetings.py` handles invitations, updates, cancellations and attendee status.
`meetinganswers.py` handles Accept, Maybe and Decline for a series or a single occurrence. Rooms can
automatically respond to invitations from within the organisation.

A guest invited to one day of someone else's series has a calendar item for that day alone. Items for several
such days share the series' UID, so a message about one of them is matched by its UID and its day
(`meeting_by_uid` in `delivery.py`). If the invitation to the whole series arrives later, the days become
exceptions of it.

For a date that appears wrong on one device, check how `content/recurrence.py` and `occurrences.py` expand
the series and exceptions. `content/calzone.py`, `content/wintz.py`, `content/tzblob.py` and
`content/windows_zones.py` handle the time zone, Windows identifiers and binary data clients exchange.
`freebusy.py` answers EWS `GetUserAvailability` and EAS `ResolveRecipients` from stored calendars.

## Startup and ports

The environment supplies the database URL. At startup the server reads settings stored in the database,
checks the web configuration and prepares the schema. A new database gets the current schema. Existing
installations use Alembic migrations under `migrations/versions/`. The systemd deployment tools run
`alembic upgrade head` before restart. The Docker image carries the migrations and `alembic.ini`.
[Configuration](configuration.md) · [Docker](install-docker.md) · [systemd](install-systemd.md)

With `PYEXCHANGE_SETUP_PORT` set, a fresh install enters the setup wizard. It can also resume an interrupted
setup. The wizard serves HTTPS and ACME challenges, checks DNS and ports, obtains a certificate and creates
the first administrator. Normal mail and sync services start after the wizard finishes and the supervisor
restarts the process. [Wizard state](../src/pyexchangeserver/setup/state.py)

| Service | Public port | Docker container | Manual development default |
|---|---:|---:|---|
| Exchange and web over direct TLS | 443 | 8443 | Exchange on 8443, web off |
| ACME and HTTP redirect | 80 | 8080 | Off |
| Inbound SMTP | 25 | 2525 | 8025 |
| Submission with STARTTLS | 587 | 2587 | 1587 with a certificate |
| Submission with implicit TLS | 465 | 2465 | 1465 with a certificate |
| Setup wizard | 8445 | 8445 | Off |

A bare `pyexchange` starts on loopback. Its Exchange listener speaks plain HTTP until you provide a TLS
certificate and key. A public installation typically uses one of two arrangements.

* **Direct TLS.** The wizard enables `PYEXCHANGE_DIRECT_TLS`. `direct.py` routes the web host to webmail and
  admin, and other hosts to the protocol application. Port 80 answers HTTP-01 challenges and redirects
  other requests to HTTPS. `certrenewal.py` checks for renewal daily. `tlsreload.py` loads renewed
  certificates without a restart.
* **Reverse proxy.** The proxy terminates TLS and forwards to the protocol listener and the separate
  `PYEXCHANGE_WEB_PORT`. Configure `PYEXCHANGE_WEB_ORIGIN` and trust only the proxy addresses in
  `PYEXCHANGE_TRUSTED_PROXIES`. Restrict access to the backend. SMTP connects directly to the server.

Devices find the Exchange endpoints through `/autodiscover/autodiscover.xml` or the JSON endpoint.
[Supported protocols and URLs](protocol-coverage.md#autodiscover)

## Sign-in and access

* Exchange uses HTTP Basic over TLS. SMTP submission uses SMTP AUTH over TLS. Older devices can submit on
  port 25 after STARTTLS if the operator explicitly enables `PYEXCHANGE_SMTP_MX_AUTH`.
* The server hashes account passwords with Argon2id. With two-step sign-in enabled, each device needs an
  app password. The server checks enrolment before consulting its password cache and checks the device
  credential on every request. An open SMTP connection rechecks its credential ID on each submission.
  [App passwords](operations.md#app-passwords)
* `authlimit.py` counts distinct failed credentials per source address and increases the block duration
  on repeat failures. Direct TLS and standalone network listeners use the socket peer. Behind a trusted
  proxy, `httpguard.py` reads forwarded addresses. Non-loopback HTTP listeners require sign-in limits.
* The browser uses sessions, origin checks and optional time-based one-time codes. `PYEXCHANGE_ADMIN_ALLOW_IPS`
  can further restrict access to the admin panel.

## Web apps and administration

The browser uses the same mailbox operations as Exchange. Python views render HTML with htpy. htmx requests
replace parts of a page, and live panes refresh after changes. Shared navigation leads to account settings
and each app's preferences. [Web app development guide](../src/pyexchangeserver/web/apps/README.md)

`pyexchange-admin` and the browser admin panel use `adminops/` for accounts, aliases, domains, DKIM, repair
and integrity checks. `adminops/jobs.py` runs long operations one at a time. Changes go into an audit table.
Where available, the systemd helper also receives the audit row IDs and hashes outside the database.

The systemd helper (`deployment/ops/pyx_admin_helper.py`) runs as root on a socket activated by systemd.
It checks the caller's user ID and accepts one JSON request per connection. Requests must match a fixed
set of operations and schemas. The server-side client is `adminops/helperclient.py`. This lets an unprivileged
server restart, control rspamd, manage backup settings and read the journal. Docker installations use
Compose commands and the container's restart policy. `adminops/selfrestart.py` handles settings changes.

A new account, a password reset by an admin and a change to an admin role, an alias, a domain or a rule
that sends mail put a notice in the Inbox of those concerned (`adminops/notices.py`). Once it's committed,
`adminops/pushhook.py` sends the phone a fixed sentence about it, through the helper on systemd and by
itself in a container.

### Operations tooling

On systemd hosts the installer copies the tools to `/usr/local/lib/pyx-ops` so they survive a rollback of
the application checkout. `deploy.sh` and `rollback.sh` run as `pyx-deploy` and `pyx-rollback`. A deployment
checks the database copy, updates the code and dependencies, migrates, restarts and smoke-tests the server.
A failed smoke test triggers a rollback.

`deployment/ops/pyxops/` uses the standard library and boto3 for database copies, migration planning,
deployment records, smoke tests and recovery. Systemd timers run a five-minute monitor with deduplicated
alerts, a nightly encrypted configuration backup with retention, a weekly restore drill and a weekly
DMARC digest. Litestream replicates the database to object storage. Docker's optional profiles provide
monitoring and replication. [Runbooks](operations.md)

## Source map

All package paths below start at [src/pyexchangeserver](../src/pyexchangeserver/).

| Work on | Open |
|---|---|
| Mailbox data, permissions, search and synchronisation | `store/`, `itemactions.py`, `folderactions.py` |
| ActiveSync transport, WBXML, commands, data classes and Ping | `eas/`, `eas/commands/`, `eas/dataclasses/` |
| SOAP, operations, serializers, IDs, query strings and notifications | `ews/`, `ews/operations/` |
| Account discovery | `autodiscover/` |
| Mail transport, delivery, replies and filtering | `smtp/`, `delivery.py`, `outgoing.py`, `rules/`, `oof.py`, `rspamd.py` |
| MIME, TNEF, HTML and text conversion, threading, meetings and time zones | `content/`, `compose.py`, `meetings.py`, `freebusy.py` |
| Web pages, sessions, shared components and assets | `web/apps/`, `web/core/`, `web/static/` |
| Administration and first-run setup | `admin/cli.py`, `adminops/`, `setup/` |
| Protocol logs and test recordings | `accesslog.py`, `trafficcapture.py`, `capture.py` (the `pyexchange-capture` logging stub) |

The store stays independent of the protocol packages. The administration logic stays independent of its
front ends. Only web code imports the web package. [Import checks](../tests/web/test_import_rules.py)

Outside the package, database upgrades live in `migrations/`, deployment files in `deployment/`, tests in
`tests/` and tools in `scripts/`. Microsoft's protocol suites use `interop/` and the workflows under
`.github/workflows/`.
