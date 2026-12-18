# Operations

How to run a server day to day, once it is installed: the admin panel, backups and restores, upgrades, monitoring,
the web UI behind a proxy or on its own, front-door limits, and what to do when something breaks.

Everything the server owns is **one SQLite database** (mail, calendar, contacts, tasks, notes, device state) plus a few
files outside it (DKIM keys, certificates, secrets). This page covers both installs:

* **Docker** ([install-docker.md](install-docker.md)): the recommended one. Commands start with `docker compose`.
* **systemd** ([install-systemd.md](install-systemd.md)): the server as a service under the `pyexchange` account, with
  the ops tooling (deploy, rollback, monitor, Litestream) and the root helper. Commands start with `systemctl`,
  `journalctl`, `pyx-deploy`.

Where a section applies to one only, it says so. For DNS see [dns-and-deliverability.md](dns-and-deliverability.md),
for every setting [configuration.md](configuration.md).

This is a young project with one maintainer. The ops tooling is tested on Debian and Ubuntu.

## 1. Running `pyexchange-admin`

`pyexchange-admin` is the command-line tool for what the panel does and some things it does not (section 10 lists the
commands).

```
# Docker
docker compose exec pyexchange pyexchange-admin <command>

# systemd (as root; the server's account and environment)
runuser -u pyexchange -- bash -c 'set -a; . /etc/pyexchangeserver/pyexchange.env; set +a; exec /opt/pyexchangeserver/.venv/bin/pyexchange-admin <command>'
```

It is safe to run against a database the live server has open: it uses the same WAL mode and short write transactions.
A command that deletes or rewrites data does nothing unless you add `--apply` (or says so in its help).

## 2. The admin panel

The panel is a set of pages under `/admin` on the webmail address, `https://webmail.example.org/admin`. It does almost
everything `pyexchange-admin` does: accounts, aliases, domains and DNS, DKIM, the mail queue, spam filtering, health,
backups, logs, settings, and who is an admin. It never shows a message body or a subject, and there is no way to read
or act as another person's mailbox from it.

### Who is an admin

Admin is a role on an ordinary mailbox account (`user.is_admin`); there is no separate admin identity.

* The first account made with a password (in the wizard, or `add-user` on an empty database) becomes admin. A
  `--no-login` or Room mailbox never does.
* From the web, an admin is picked from the real accounts that are active, of type User and have two-step sign-in on,
  so the new admin can really sign in. Several accounts can be admin. **Transfer** (Admins page) grants the other
  account and revokes you in one step.
* The last active admin cannot be revoked, disabled or deleted, from the web or the command line.
* `grant-admin <address>` works for any account and is the way back if no admin can sign in. `revoke-admin`,
  `list-admins` and `set-password` are there too. These changes are audited with the actor `cli`.

### Reaching it

1. Sign in to webmail as the admin. The account menu shows an **Admin** entry for admins only.
2. `/admin` asks for the password and a fresh two-step code (elevation). A webmail session alone gives no admin access.
3. Anyone who is not an admin, and anyone outside the IP allow-list, gets the plain 404 of an unknown page.

| Window | Length | Opened by |
|---|---|---|
| Elevation, idle | 30 minutes, renewed while you use the pages | password and code at `/admin/elevate` |
| Elevation, absolute | 8 hours | the same |
| Step-up | 5 minutes | elevation, or repeating password and code at `/admin/confirm` |

Sensitive actions need the step-up: a password reset, creating an account, adding or removing an alias, granting or
revoking admin, disabling or deleting a user, emptying a mailbox, DKIM changes, adding or removing a domain, changing
settings or the allow-list, anything that changes state through the helper, and the outbound test mail. Without it the
action sends you to `/admin/confirm`; repeat it afterwards. A delete also needs the address typed exactly.

Elevation moves the session to a new cookie, so a second tab needs a reload. Signing out of webmail, changing the
password or losing the admin role ends the elevation at once.

An admin whose account has no two-step can set it up only with a one-time **enrolment code**
(`pyexchange-admin admin-enrol-code <address>`, valid for one hour, usable once). `grant-admin` and the first
`add-user` print one when needed. This is so that a stolen mailbox password cannot be turned into an admin by choosing the
second factor.

### The pages

| Page | What it does |
|---|---|
| Dashboard | Health summary, the launch checklist (publish MX last, inbound and outbound mail tests), the last audit rows. |
| Users | List and search; create (User, Room, or no-login); reset a password; disable, enable, delete (disable first, address typed); per user: aliases, devices, reset sync, sign out of the web, reset two-step, empty the mailbox. |
| Domains | Add a domain (makes the row and a DKIM key); remove one (refused while an address uses it, and for the primary domain); the live DNS check against public resolvers and the zone's own servers, with a plain diagnosis per record; zone export; staged DKIM key change. |
| Mail queue | Filter by state; retry or remove a deferred message. Envelope addresses, state, attempts and the last error only. |
| Forwarding | Every enabled inbox rule that forwards, redirects or auto-replies (user, kind, destinations, since when; never a message), and per domain the switch "allow forwarding to outside addresses" (on by default). Off: a rule of that domain's mailboxes that names an address outside the hosted domains is refused when written (webmail and Outlook alike) and skipped when mail is delivered. Rules that send are also limited to 5 addresses each, 20 per mailbox and 100 sends an hour per mailbox, never send Junk or spam, and every change that adds or enables one is told to the account in its own Inbox. See [rules-editor.md](rules-editor.md). |
| Anti-spam | rspamd on and off (through the helper under systemd), status and statistics, greylisting and HELO settings. |
| Health | In-process checks (queue, database, disk, certificate, rspamd), the monitor's last results, integrity checks run as jobs. |
| Backups | S3 settings, the encryption key (shown once), last backup and drill, alert setup and a test push. |
| Logs | The last lines of one fixed unit, by level, from the helper's journal call. |
| Settings | The allow-listed settings with pending state and safe apply; the IP allow-list. A setting also set in the environment shows read-only. |
| Admins | List, grant, revoke, transfer. |
| Audit log | Filter, verify the chain and the anchors, CSV export. |

Under Docker the pages that need the host (rspamd on and off, monitor and backup switches, the journal) say so and show the
`docker compose` command to run by hand. Under systemd the same pages ask the helper (section 3), and say so and show
the command when the helper is not running.

### Settings: safe apply

A change is checked by building a real configuration from it, then kept as *pending*. **Apply** restarts the server.
The values in force are kept first. If the server does not answer within 60 seconds, they are put back
(`pyexchange-admin settings-revert` does the same by hand) and the page shows what happened. Under systemd the helper does
the restart and the revert; under Docker the server exits cleanly and the container's restart policy brings it back
(this needs `restart: unless-stopped` or `always`, as `compose.yaml` has; under systemd without a helper, set
`PYEXCHANGE_SELF_RESTART=1` and `Restart=always`). If even the reverted start fails the page says `failed` and changes
nothing more: read the log. Domains, DKIM keys and the allow-list change at once, without a restart. The environment
always wins over a stored value ([configuration.md](configuration.md)).

### The IP allow-list

`PYEXCHANGE_ADMIN_ALLOW_IPS` (Settings page; addresses or CIDR ranges; empty means everyone). A list that leaves out the
address you are using is refused. If you lock yourself out anyway: `pyexchange-admin admin-allow-clear`.

### The audit log

Every state change writes a row (time, who, address, action, target, detail) in the same transaction; sign-ins to the
panel and refused elevations are rows too. No password, code or key is ever written. Each row covers the hash of the
one before, which catches accidents. Against tampering the server also sends each row's id and hash, after it commits,
to the helper, which keeps them in a file the server cannot write (section 3). **Verify** compares the database with
that file and reports an anchored row that is gone or changed. Without the helper (Docker) only the chain is checked, and
the page says so. Each row is also a log line (logger `pyexchangeserver.admin.audit`) at a level `LOG_LEVEL` cannot
silence.

### Notices

Every admin gets a message in their Inbox (and a push notification if alerts are set up) when an admin elevates from an
address not seen for that account in 30 days, an admin is granted or revoked, an account is made, an alias moves, DKIM is
rotated, or a domain is added or removed. A password reset tells the person whose password it was, naming the admin.

### Recovery

* Lost two-step, ordinary user: an admin resets it on the user's page, or `pyexchange-admin web-totp-reset <address>`;
  the next sign-in sets it up again.
* Lost two-step, admin: `pyexchange-admin admin-enrol-code <address>`.
* Locked out by the allow-list: `pyexchange-admin admin-allow-clear`.
* A settings change broke the server: `pyexchange-admin settings-revert`, then restart.
* The setup token is lost or an hour old: `pyexchange-admin setup-url` (it says "no setup is waiting" once an account
  exists).
* No admin can sign in at all: `list-admins`, then `set-password <address>` and `grant-admin <address>`.

What stays command-line only, by design: deploy and rollback (they replace the code the panel runs from), restore
(replaces the database), the blob-store maintenance commands (destructive, run with the service stopped or on purpose),
capture mode (writes raw client traffic) and the development switch `PYEXCHANGE_WEB_DEV`. The panel has no raw
environment editor and no free path or URL field.

## 3. The root helper (systemd only)

The server runs as an unprivileged account with a read-only file system, so it cannot restart itself, start rspamd or
read the journal. `pyx-admin-helper` does those, as root, on the socket `/run/pyx-admin-helper.sock` (mode 0660, group
the server's account). It starts when the server connects and leaves after two idle minutes, so "inactive" between
calls is normal.

* **What it may do** is a fixed table of verbs: `status`; `restart-server` (restart, wait for an answer, revert settings
  if there is none); `rspamd-enable` and `rspamd-disable`; `monitor-enable` and `monitor-disable`; `alerts-configure`,
  `alerts-test` and `alerts-send`; `backup-configure`, `backup-enable` and `backup-disable`; `journal` (at most 500
  lines of one of a fixed list of units); `audit-anchor` and `audit-anchors`. Every argument is checked against a strict
  pattern. It never takes a path, a command or a shell string, and it runs only absolute system binaries from a PATH of
  system directories, never anything from a tree the server can write.
* **Who may call:** it checks the caller's user id against `PYX_HELPER_ALLOWED_UIDS` (root and the server's account).
* **It logs** one line per call (verb, caller, outcome), never a value.
* **See it:** `systemctl status pyx-admin-helper.socket`; `journalctl -u pyx-admin-helper --since -1h --no-pager`;
  `ls -l /run/pyx-admin-helper.sock`. Start it with `systemctl enable --now pyx-admin-helper.socket`.
* **Installed** by `deployment/ops/install.sh` (to `/usr/local/lib/pyx-ops/`, with its socket and service units and the
  state directory `/var/lib/pyx-admin-helper`); that script starts nothing. A change to the helper or to the rspamd
  script under `deployment/rspamd/` reaches the box only when `install.sh` is run again.
* **Without it** the server runs normally. The panels that need the machine say so and give the command to run by hand.
* **A restart it made** leaves its outcome (`ok`, `reverted` or `failed`) in `/var/lib/pyx-admin-helper/restart.json`, which
  the Settings page reads after the server is back.
* `alerts-configure` writes `/etc/pyexchangeserver/backup/ntfy.env`, the file the monitor reads. It refuses a loopback,
  private or link-local host.

### The audit anchor

After every committed audit row the server sends its id and hash to the helper, which appends `<id> <hash> <time>` to
`/var/lib/pyx-admin-helper/audit-anchors.log` (mode 0600, append only, at most 4 MiB; an id must rise, and by no more than
100 000 at a time). It does not cover rows written while the helper was down.

After a database restore (section 5) the restored log is shorter than the anchors, so Verify reports the rows after the
restore point as missing. That is correct. The helper then refuses new anchors until the row ids pass the last anchor's,
so rows written meanwhile are not anchored. To start afresh on purpose, move the file aside:
`mv /var/lib/pyx-admin-helper/audit-anchors.log{,.<date>}`. The file is not in the config bundle; copy it with the
pre-deploy backups if you want it off the box.

## 4. Backups

### What is backed up

| What | How | Frequency and retention |
|---|---|---|
| The database | Litestream replicates the live SQLite file continuously to an S3-compatible bucket. | Every second; point-in-time restore for the last 31 days; a full snapshot every 24 hours. |
| Configuration and secrets | `pyx-config-backup.timer` makes a bundle: `pyx-ops`'s `pyxops.config_backup`. | Nightly at 03:15; 30 daily bundles and the first of each of the last 12 months. |
| Restore drill | `pyx-restore-drill.timer` restores the latest backup to a scratch file and checks it. | Sundays at 04:30. Nothing is stored. |

On Docker the database is the `pyx-data` volume and the backup is the Litestream profile or the copy lines in
[install-docker.md](install-docker.md), section 7. The bundle below is a systemd-install tool and does not exist under
Docker (the state is the one volume). The drill, the monitor and the DMARC digest run under Docker too, in the `monitor`
compose profile (install-docker.md, section 10).

The **config bundle** (`/etc/pyexchangeserver/` except the key `ssec.key`; the systemd units of the server and the ops
tooling; the rspamd Redis dump, best effort; any file listed in `PYX_BUNDLE_EXTRA_FILES` in `ops.env`, separated by
colons) is a `.tar.gz` with a `MANIFEST.json` of the size and SHA-256 of every file. **Not backed up:** the certificates
and ACME account under the state directory (they are ordered again), rspamd's generated configuration
(`deployment/rspamd/run_rspamd_docker.sh` makes it), the pre-deploy database copies (a convenience, not a backup), and
the git checkout itself.

### The backup key: the one thing never to lose

Every object in the bucket is encrypted with a 32-byte key (S3 server-side encryption with a customer-provided key,
"SSE-C"). The bucket holds only ciphertext. **Without the key the backups cannot be read, by anyone.** The server keeps
a copy in `/etc/pyexchangeserver/backup/ssec.key`; keep a second copy somewhere else (a password manager). The key is
deliberately **not** in the nightly bundle and not in git. If the machine and your copy are both lost, the backups are
gone. Check now that your copy opens: it is one line of base64 text, 44 characters ending in `=`.

SSE-C means the storage provider sees the key on each request. It protects against a leaked bucket credential, a
misconfigured bucket or someone reading disks, not against a malicious provider. A leaked write credential could still
delete backups: keep the S3 keys out of chat, and consider the provider's bucket versioning or a second credential.

### Setting it up

The admin panel's Backups page (or the wizard's optional step) takes the S3 settings and makes the key if there is none,
showing it once behind a "saved it" box. By hand, put the files in `/etc/pyexchangeserver/backup/` (mode 0600):

* `s3.env`: `LITESTREAM_ACCESS_KEY_ID=`, `LITESTREAM_SECRET_ACCESS_KEY=`, `PYX_BACKUP_BUCKET=`,
  `PYX_BACKUP_ENDPOINT=https://...`;
* `ssec.key`: the key, for example `head -c 32 /dev/urandom | base64 > ssec.key`;
* `ntfy.env` for alerts (section 7).

Litestream's binary is not in the repository. Download a 0.5.x release, check its checksum, and install it with
`deployment/ops/install.sh --litestream-bin FILE` (it refuses a binary whose version is not 0.5.x). Check `region:` in
`/etc/pyexchangeserver/litestream.yml` against your provider. Then:

```
systemctl start litestream.service
sleep 20; pyx-litestream list                  # "replicating", last_sync_at within seconds
journalctl -u litestream -n 20 --no-pager      # no level=ERROR lines
systemctl start pyx-config-backup.service      # one bundle now
systemctl start pyx-restore-drill.service      # one drill now
(cd /usr/local/lib/pyx-ops && venv/bin/python -m pyxops.monitor --dry-run)   # what the monitor would say; sends nothing
systemctl enable --now litestream.service pyx-config-backup.timer pyx-restore-drill.timer pyx-monitor.timer
```

`pyx-litestream <args>` is the Litestream binary with the box's configuration and credentials loaded. Use it instead of a
bare `litestream`, which fails with "bucket required". `install.sh` keeps an edited `litestream.yml` and writes the
shipped one beside it as `litestream.yml.new`.

### Why 31 days, and what it costs

Litestream stores the database as small files of changed pages, compacted at 30 seconds, 5 minutes and 1 hour, plus a
full snapshot every `snapshot.interval` (24 h). Snapshots older than `snapshot.retention` (768 h, 32 days) are deleted
with every file older than the oldest kept snapshot. A restore to time *T* needs a snapshot before *T*, so the window is
768 h minus 24 h, 31 days. The bucket holds a snapshot per day plus a month of change files. The count of files grows with
activity, which only makes a `--timestamp` restore spend a minute listing them. To widen the window, raise
`snapshot.retention` in `/etc/pyexchangeserver/litestream.yml` and restart `litestream`.

### Litestream next to the running server

Litestream keeps one long read transaction and does its own passive checkpoints (never blocking readers or writers).
The server's settings (WAL, `synchronous=NORMAL`, `busy_timeout=5000`) need no change. Know these:

* Litestream adds two small tables, `_litestream_seq` and `_litestream_lock`. The server ignores them; an Alembic
  autogenerate would want to drop them, so ignore that part.
* Never run `PRAGMA wal_checkpoint(TRUNCATE|RESTART)` or `VACUUM` on the live database, and never copy the file with `cp`
  while the server runs. For a copy use SQLite's backup API: `python -m pyxops.dbbackup`, which `pyx-deploy` uses.
* If the disk fills, Litestream pauses ("disk full while staging ltx file") and resumes when space returns. The monitor
  alerts on the disk and on replication lag.
* Its local bookkeeping is in `/var/lib/litestream/pyexchange`, outside the checkout on purpose.

### The blob store in a backup

Every message body and attachment is kept once, in two tables of the same database file (`blob`: hash, size, reference
count; `blob_data`: the bytes). It is not a second store: Litestream, the pre-deploy copy and every restore carry it, and
there is no extra directory or bucket prefix. The file does not shrink when mail is deleted (freed pages are reused),
and it is never vacuumed live; the only way to shrink it is an offline `VACUUM` with the service stopped.
`PRAGMA integrity_check` says the file is a sound database; `pyexchange-admin check-blobs --deep` says every blob's bytes
are the ones its hash is of and every count and length is right. The weekly drill runs both on the restored copy.

## 5. Restoring

Restoring never needs the live server stopped *unless you replace the live database* (5.3). 5.1 and 5.2 write only to
scratch files. Times are UTC.

### 5.1 Look at the past

```
pyx-litestream restore -timestamp 2026-01-15T09:30:00Z -o /var/tmp/restore-test.db /var/lib/pyexchange/pyexchange.db
#   no -timestamp = the very latest;  -txid 0000000000000010 = an exact transaction
PYEXCHANGE_DATABASE_URL=sqlite:////var/tmp/restore-test.db /opt/pyexchangeserver/.venv/bin/pyexchange-admin list-users
rm /var/tmp/restore-test.db        # it contains mail: delete it when done
```

The window is the last 31 days. The file is a normal database; open it with Python's `sqlite3`, or point
`pyexchange-admin` at it as above. To get one lost message back, read it out of the scratch file (the `item`,
`item_property` and `attachment` tables). Do not copy rows into the live database by hand.

### 5.2 Check that a restore works

`systemctl start pyx-restore-drill.service` restores the latest backup into a private temporary directory, runs
`PRAGMA integrity_check`, `pyexchange-admin check-folders` and `pyexchange-admin check-blobs --deep` on it, compares
per-mailbox item counts with the live database (a few items of drift are fine), verifies the newest config bundle, proves
both are unreadable without the key, and deletes the copies. The result is in the journal and in
`/var/lib/pyx-monitor/last_restore_drill.json`. A failed drill sends an alert naming the failing step.

### 5.3 Replace the live database

Only when the live data is damaged or you really want to go back; it loses everything after the restore point. Restore to
a scratch file first and check it (5.1), then:

```
cd /opt/pyexchangeserver
pyx-litestream restore [-timestamp 2026-01-15T09:30:00Z] -o /var/tmp/restored.db /var/lib/pyexchange/pyexchange.db
PYEXCHANGE_DATABASE_URL=sqlite:////var/tmp/restored.db .venv/bin/pyexchange-admin check-folders

# swap it in: the server first, so nothing writes; Litestream second, so it flushes
systemctl stop pyexchangeserver
systemctl stop litestream
cd /var/lib/pyexchange
mv pyexchange.db /var/tmp/pyexchange.db.replaced-$(date +%F-%H%M)     # keep the old file until you are sure
rm -f pyexchange.db-wal pyexchange.db-shm
mv /var/tmp/restored.db pyexchange.db && chown pyexchange:pyexchange pyexchange.db && chmod 600 pyexchange.db
pyx-litestream reset /var/lib/pyexchange/pyexchange.db           # forget local state; the next sync is a full snapshot
systemctl start litestream
sleep 15; pyx-litestream list                                    # replicating again
systemctl start pyexchangeserver

# a restore rolls the change counters back: make every client start over
runuser -u pyexchange -- bash -c 'set -a; . /etc/pyexchangeserver/pyexchange.env; set +a; /opt/pyexchangeserver/.venv/bin/pyexchange-admin reset-sync --all'
```

The last step matters. The server does not notice a restore: the backup carries each mailbox's old sync epoch. Clients hold sync tokens from after the restore point, and without a new sync epoch they would
silently miss changes. After `reset-sync` each device starts over (Apple's clients do it by themselves within minutes).
The replica afterwards holds both timelines; a later `-timestamp` restore to a time before the restore you just did
returns the old timeline, after it the new one.

A restore also brings back the account credentials from that date. Before reopening access, review
any two-step changes and device revocations since the backup. Reset affected account passwords to
revoke all their app passwords. `reset-sync` alone leaves credentials intact.

### 5.4 Disaster recovery: the machine is gone

You need the backup key, the S3 access key and secret (create a new pair at the provider if the old ones are lost), and a
new Debian or Ubuntu machine. Its public address will differ: update DNS as in
[dns-and-deliverability.md](dns-and-deliverability.md) (the A and AAAA records of `mail.`, reverse DNS at the provider).

```
# 1. install the code and tooling as in install-systemd.md, but stop before the wizard is used
git clone https://github.com/pyexchangeserver/pyexchangeserver.git && cd pyexchangeserver && git checkout v0.1.5
sudo deployment/install-server.sh --no-start

# 2. the two secrets you hold, so the bucket can be read
install -d -m 700 /etc/pyexchangeserver/backup
printf '%s\n' '<the 44-character base64 key>' > /etc/pyexchangeserver/backup/ssec.key
cat > /etc/pyexchangeserver/backup/s3.env <<'EOF'
LITESTREAM_ACCESS_KEY_ID=<access key>
LITESTREAM_SECRET_ACCESS_KEY=<secret>
PYX_BACKUP_BUCKET=<bucket>
PYX_BACKUP_ENDPOINT=https://s3.example.net
EOF
chmod 600 /etc/pyexchangeserver/backup/*
deployment/ops/install.sh --litestream-bin /path/to/litestream

# 3. the config bundle: list, download and verify, look, then extract
cd /usr/local/lib/pyx-ops
venv/bin/python -m pyxops.fetch list
venv/bin/python -m pyxops.fetch bundle --out /var/backups/pyexchangeserver/config-bundle.tar.gz      # newest; --date YYYY-MM-DD for another
tar -tzf /var/backups/pyexchangeserver/config-bundle.tar.gz | head -30
tar -xzf /var/backups/pyexchangeserver/config-bundle.tar.gz -C /          # /etc/pyexchangeserver/*, unit files; extra/ lands under /extra/
# (the bundle records each file's owner and mode, so the DKIM keys and pyexchange.env come back owned by the
# `pyexchange` account, which install-server.sh must have made first; an older bundle has everything as root:
# then run: chown -R pyexchange: /etc/pyexchangeserver/dkim; chown root:pyexchange /etc/pyexchangeserver/pyexchange.env;
# chmod 640 /etc/pyexchangeserver/pyexchange.env)
chmod 600 /etc/pyexchangeserver/backup/*

# 4. the database: the latest state (or add -timestamp ...)
pyx-litestream restore /var/lib/pyexchange/pyexchange.db
chown pyexchange:pyexchange /var/lib/pyexchange/pyexchange.db; chmod 600 /var/lib/pyexchange/pyexchange.db

# 5. optional: rspamd and the spam-filter learning
bash /opt/pyexchangeserver/deployment/rspamd/run_rspamd_docker.sh
docker cp /extra/rspamd-redis-dump.rdb rspamd-redis:/data/dump.rdb && docker restart rspamd-redis

# 6. services and schedules; then `reset-sync --all` as in 5.3
systemctl daemon-reload
systemctl enable --now pyx-admin-helper.socket litestream.service pyexchangeserver.service pyx-config-backup.timer pyx-restore-drill.timer pyx-monitor.timer
```

The bundle's `s3.env` and `ntfy.env` replace the ones you typed; `ssec.key` stays as you wrote it (it is never in a
bundle). The certificates are not in the bundle. With direct TLS, once DNS points at the new machine and before the
service starts, order one: `pyexchange-admin tls-order` (as the `pyexchange` account; it answers the challenge on port
80 itself and writes `<state dir>/tls/fullchain.pem` and `privkey.pem`, the paths `PYEXCHANGE_TLS_CERT` and
`PYEXCHANGE_TLS_KEY` should name; the daily renewal keeps it from then on). With a proxy, restore the proxy's. Afterwards run the smoke test
(`/usr/local/lib/pyx-ops/venv/bin/python -m pyxops.smoke`), send a test message in and out, check that devices reconnect
and that `pyx-litestream list` shows replicating. Litestream writes a new timeline on top of the old replica: keep the old
bucket contents until you are sure.

## 6. Upgrading and rolling back

Back up first (section 4). Read the release notes in `CHANGELOG.md`.

### Docker

Section 8 of [install-docker.md](install-docker.md): set `PYX_IMAGE` to the new tag, `docker compose pull pyexchange`,
`docker compose up -d`. The server brings its own database schema up to date when it starts. To go back, set the previous
tag and `docker compose up -d`; if the newer version changed the schema in a way the older one cannot read, restore the
backup taken before the upgrade.

### systemd: `pyx-deploy` and `pyx-rollback`

```
git -C /opt/pyexchangeserver fetch --tags
sudo pyx-deploy --dry-run v0.1.5       # read-only checks; prints every step
sudo pyx-deploy v0.1.5
sudo pyx-rollback                      # if you need to go back
```

`pyx-deploy [--dry-run] [--merge | --checkout] [--no-db-backup] [--force] <ref>` takes a branch, tag or commit that exists
in the checkout's repository. The default is **fast-forward only** (a newer release tag is); `--merge` allows a merge
commit; `--checkout` does a detached checkout of any commit; the ref equal to HEAD is a plain redeploy. In order it:

1. refuses if the work tree has uncommitted changes, or the ref is unknown, or the ref's code cannot read rows the
   database holds in the blob store's form (below; `--force` goes on anyway);
2. takes a consistent copy of the database with SQLite's backup API to `/var/backups/pyexchangeserver/` (mode 0600,
   integrity-checked; a failed copy stops everything before anything changed);
3. records the previous commit in `/var/lib/pyx-deploy/last_deploy.json` and opens a 15-minute **maintenance window**, so
   the monitor does not alert about the planned restart;
4. moves the code and runs `uv sync --frozen`;
5. runs the **database migration** while the old code is still serving, if the database's revision differs from the new
   code's Alembic head (`python -m pyxops.migrate plan` decides; then `alembic upgrade head` with the server's
   environment);
6. restarts the service (waits up to 90 s for `active`) and smoke-tests it: the service is active, EWS answers 405 and
   ActiveSync OPTIONS 200 through the public name over IPv4 and IPv6, and `pyexchange-admin check-folders` is clean;
7. on success closes the window and sends a low-priority notification. **On failure at step 5 or 6 it puts the previous
   code back by itself**, restarts, smoke-tests again, sends an alert and prints the command that restores the database
   copy. **It never restores or downgrades the database by itself.**

`--dry-run` runs only the read-only checks, prints every step, and says `would: alembic upgrade <current> -> <head>`,
`no migration`, or a `WARNING` when the real deploy would be refused.

The tooling runs from `/usr/local/lib/pyx-ops`, not from the checkout it is moving, so a change under `deployment/ops/`
takes effect only after `deployment/ops/install.sh` is run again. Run it before a deploy whose scripts changed.

**Run a real deploy detached.** It takes minutes, and an SSH session that drops can end a foreground command. Start it as
its own transient unit and read the result afterwards:

```
sudo systemd-run --unit=pyx-deploy-$(date +%s) --collect --pipe --wait --setenv=HOME=/root \
    /usr/local/sbin/pyx-deploy v0.1.5
journalctl -u 'pyx-deploy-*' -n 60 --no-pager
cat /var/lib/pyx-deploy/last_deploy.json       # in-progress | ok | rolled-back | rollback-failed
tail -3 /var/lib/pyx-deploy/history.log
```

If the process is interrupted (SIGHUP, SIGINT or SIGTERM) after the record exists, it counts as a failure: the code is put
back, the record closes as `rolled-back` with a note naming the stage, and an urgent notification goes out. SIGKILL or a
power cut cannot be handled: if the record stays `in-progress` with no `pyx-deploy` running, compare
`git -C /opt/pyexchangeserver log -1` with the record's `previous_sha`, then run `pyx-rollback`.

**One at a time.** `pyx-deploy` and `pyx-rollback` share one lock, `flock -n /run/pyx-deploy.lock`. A second run is refused
at once (exit 1), naming the holder. Anything else that moves the checkout by hand takes the same lock:
`flock /run/pyx-deploy.lock git -C /opt/pyexchangeserver ...`.

| Exit | Meaning |
|---|---|
| 0 | deployed |
| 1 | refused or failed before anything changed (including another run holding the lock) |
| 2 | the deploy failed or was interrupted, was rolled back, and the service is healthy on the previous code |
| 3 | the deploy failed **and** the rollback failed: the server may be down; the output names the previous commit and the database copy |

`pyx-rollback [--dry-run] [--force] [<commit>]` puts the code back on the commit before the last deploy (or on
`<commit>`), then `uv sync --frozen`, restart, smoke test, notification. It never touches the database.

### Migrations: what a rollback can rely on

The migration runs while the **old** code still serves, and the old code is what keeps running if the deploy is rolled
back. So every migration must be **additive and backward compatible with the previous release**: add a nullable or
defaulted column, a table or an index; do not drop, rename or retype what the old code reads. Anything else is done in two
releases (one that works with both shapes, one that removes the old). "Compatible" covers the data as well as the schema:
when a release keeps some state in step with other state (a flag, a derived table, a counter) that the previous release
does not maintain, the new release must notice the gap itself on first use and repair it, with no operator step. If you
ever suspect a rolled-back-and-forward server is out of step with its clients, `pyexchange-admin reset-sync <address>`
(or `reset-sync --all`) makes a mailbox's clients start over; it is always safe.

Each SQLite migration runs in one real transaction together with its version stamp, so a failure or a kill leaves the
database at the last completed revision, never half of one. Beyond that:

* A failed migration stops before the restart: the code goes back, the old process is smoke-tested, an alert goes out, the
  database copy's restore command is printed, exit 2.
* A database with tables but no `alembic_version` row is refused; stamp it by hand (`alembic stamp <revision>`) only after
  comparing the schema.
* A database **newer** than the code (an older commit deployed with `--checkout`) is left alone and never downgraded.
  "Newer" is proven: the database's revision must be in the target's history.
* A database that has **diverged** (its revision is not in the new code's history, and the code has revisions it does not
  descend from; typically a feature branch's migration that was test-deployed and rolled back) is refused with exit 2 and
  nothing restarted. Find the revision in `last_deploy.json` and in `sqlite3 <db> 'select * from alembic_version'`, then
  deploy the code that owns it or undo it deliberately.
* `pyx-rollback` to a commit older than the database prints a warning with the exact commands for a downgrade (a scratch
  `git worktree` of the newer commit and `python -m pyxops.migrate downgrade ...`). Whether to downgrade is a human
  decision, because a downgrade can drop data. The alternative is restoring the pre-deploy copy, which also drops every
  write since.
* `pyx-rollback <commit>` refuses a commit the database has not caught up with (it would "roll forward without
  migrating"). That is a deploy: `pyx-deploy --checkout <commit>`.

### Rolling back across the blob store

Messages and attachments are stored as rows of the blob store (the "new form"). A release that wrote rows in that form
cannot be rolled back to one that predates it without converting them first, because the older code reads such a row as a
message with no content. A release 0.1.0 database is already in the new form, so this applies only to going back to code
older than that. `pyx-rollback` and `pyx-deploy` count these rows before they move the code (`python -m pyxops.newform
count`, read only). If there are any and the target cannot read them:

* `pyx-rollback` says how many and asks for `yes` on standard input before it changes anything (no answer, or no
  terminal, is a no: exit 1). `--force` goes on without asking; `--dry-run` prints the warning and asks nothing.
* `pyx-deploy` refuses with exit 1 before it changes anything (no copy, no record, no maintenance window). `--force`
  deploys anyway.
* The way across: stop the service, run `pyexchange-admin unshare-blobs --dry-run` and then `unshare-blobs` with the newer
  release still installed (it writes the old form back from the store, byte for byte, then deletes the blobs nothing refers
  to), then `pyx-rollback`. Or restore the pre-deploy database copy, which loses what arrived since.
* If the count cannot be made (the installed tooling is older than the checkout, or the database is unreadable), the tools
  say so with a `NOTE` and go on, because a rollback is the emergency exit. Run `deployment/ops/install.sh` and count by
  hand.

### Rehearsal on a restored copy

`python -m pyxops.rehearsal` (run from `deployment/ops/` in a checkout of the release to be deployed) restores the latest
backup, or copies a file you name with `--backup`, into a private scratch directory and runs the release's migrations and
the blob-store conversions on it, then checks that every message and file kept its bytes and that the copy passes
`integrity_check` and `check-folders` with the new code and with the previous one (`--previous-dir`). It never opens the
live database and removes its scratch directory when it ends. It was written to rehearse the release that introduced the
blob store; use it before a deploy whose migrations you do not trust. Run it as a detached unit like a deploy, under a
memory cap, and read `python3 -m pyxops.rehearsal --help` for the options.

## 7. Monitoring and alerts

`pyx-monitor.timer` runs `pyxops.monitor` three minutes after boot and every five minutes. Each run checks the list below,
sends **at most one notification** for whatever changed, and, only if everything is healthy, pings an outside dead-man
check. Try it without sending anything: `cd /usr/local/lib/pyx-ops && venv/bin/python -m pyxops.monitor --dry-run`.

**Under Docker** the same monitor, with the same checks, alerts and dead-man switch, runs in the `monitor` compose profile
(`docker compose --profile monitor up -d`; install-docker.md, section 10). A small scheduler in that container replaces the
timers, with the same times. It asks the server and rspamd over the compose network instead of asking systemd or Docker,
reads `secrets/monitor.env` for the ntfy and dead-man addresses, and has no config-bundle check. One pass by hand:
`docker compose run --rm monitor python -m pyxops.monitor --dry-run`.

* **Set-up.** The monitor needs the public mail host: `PYX_OPS_PUBLIC_HOST` in `/etc/pyexchangeserver/ops.env` (it falls
  back to `PYEXCHANGE_HELO_NAME` from the server's env file, then to the mail host the setup wizard stored in the
  database, so the deploy smoke test works on an install-server.sh box with no `ops.env`). The checks and the smoke test
  use the families in `PYX_OPS_IP_FAMILIES` (`v4 v6` by default; set `v4` on a host with no AAAA record). Set `PYX_OPS_WEBMAIL_HOST=webmail.example.org` there to check
  the web sign-in page too. The admin panel's monitor switch writes both to `/etc/pyexchangeserver/backup/monitor.env`, which the monitor's unit loads.
  Notifications go to an [ntfy](https://ntfy.sh)
  topic: `PYX_NTFY_URL` (including the topic) and `PYX_HEALTHCHECK_URL` in `/etc/pyexchangeserver/backup/ntfy.env`, read on
  every run. Pick a topic name that cannot be guessed; anyone who knows it can read your alerts. The panel's Backups page
  sets the file and sends a test push.
* **When it alerts.** A check must fail **two runs in a row** (5 to 10 minutes), except the certificate, disk, queue,
  blob-store garbage, snapshot and job-freshness checks, which alert at once. A check that keeps failing is repeated every
  6 hours. When it recovers you get one "OK". An unreachable phone is retried on the next run.
* **What a message holds:** a title and one short line, such as a check name and a number. Never mail content, addresses,
  passwords, keys or the topic.
* **Dead-man switch.** The monitor pings `PYX_HEALTHCHECK_URL` after every healthy run. Create a check at a
  [Healthchecks](https://healthchecks.io) service (or your own) with a period of 30 minutes and a grace of 1 hour, and
  connect its alerts to the same ntfy topic. If the machine, its network or the monitor dies, the pings stop and the outside
  service alerts after about 1.5 hours, which nothing on the machine can do. Pings are withheld while any check fails.
* **Maintenance.** `pyx-deploy` opens its own window. By hand:
  `cd /usr/local/lib/pyx-ops && venv/bin/python -m pyxops.maintenance on 30 "why"`, and `... off`. To silence everything:
  `systemctl stop pyx-monitor.timer`.
* Thresholds and schedules are in `deployment/ops/pyxops/checks.py` (`Thresholds`), `alerts.py` and the `*.timer` files.

| Alert | It means | What to do |
|---|---|---|
| pyexchangeserver service | `systemctl is-active` is not `active` | `journalctl -u pyexchangeserver -n 100 --no-pager`; `systemctl restart pyexchangeserver`; right after a deploy see section 6. |
| EWS / ActiveSync over IPv4 / IPv6 | The public name did not answer `GET /EWS/Exchange.asmx` with 405, or `OPTIONS /Microsoft-Server-ActiveSync` with 200 | The detail says what came back. 502 means the proxy is up and the server is not; refused or a timeout means the proxy or network is down; a certificate error means the certificate (below). |
| SMTP port 25 over IPv4 / IPv6 | No `220` banner on the public name | The server is down, or port 25 is blocked or misrouted. Inbound mail is being refused; senders retry for days, but act the same day. A `421 4.7.0` instead of the banner is the connection limiter (section 9). |
| TLS certificate on 443 / SMTP 25 / submission 587 | Fewer than 14 days left, or the certificate is rejected | Check renewal (section 8). |
| Outbound mail queue | A message not attempted for 10 minutes (the relay is stuck), queued for over 2 hours, or 5 or more sends failed in 24 hours | `journalctl -u pyexchangeserver --since -2h \| grep -i outbound`; the queue is also on the Mail queue page and in the `outbound_message` table (`state`, `attempts`, `last_error`). |
| Blob store garbage | Deleted mail has waited more than an hour for the server's reclaim (normally seconds), or a blob has no reference while a row refers to it | Section 11. |
| Disk space on / | 85% or more used | `df -h /`; `du -xh --max-depth=2 / \| sort -h \| tail -25`. Candidates: the journal (`journalctl --vacuum-size=500M`), Docker (`docker system df`), old pre-deploy copies in `/var/backups/pyexchangeserver`, the capture directory. |
| Litestream service | The `litestream` unit is not active | `systemctl status litestream`; `journalctl -u litestream -n 50`. Bad credentials, a changed key file, a full disk. Nothing is lost while it is down; it catches up from the WAL. |
| Litestream replication | The control socket does not answer, the status is not `replicating`, the last sync is over 3 minutes old, the replica is behind, or it cannot be listed | `pyx-litestream list`; `journalctl -u litestream -n 50`; the network, DNS and the bucket. |
| Litestream daily snapshot | No snapshot in the last 36 hours | `pyx-litestream ltx -level 9 /var/lib/pyexchange/pyexchange.db`; restart `litestream`; look for compaction errors in its journal. |
| Nightly config backup | No successful bundle in 36 hours (the job also alerts at once when it fails) | `journalctl -u pyx-config-backup -n 30`; `systemctl start pyx-config-backup.service`. Usual causes: bucket credentials, a missing DKIM directory, a file over 16 MiB. |
| Weekly restore drill | No successful drill in 9 days (a failing one also alerts with the failing step) | `journalctl -u pyx-restore-drill -n 30`. If the step is "restore latest", the backup cannot be restored: treat it as an emergency. |
| Container rspamd / rspamd-redis (and the front-door container, if `PYX_OPS_FRONT_DOOR_CONTAINER` names one) | The Docker container is not running or is unhealthy | `docker ps -a`; `docker logs <name> --tail 50`; for rspamd `bash deployment/rspamd/run_rspamd_docker.sh` (idempotent). Without rspamd, mail still arrives, unscored. |
| Webmail sign-in page over IPv4 / IPv6 | `GET https://webmail.example.org/signin` did not answer 200 (checked only when `PYX_OPS_WEBMAIL_HOST` is set) | The detail says what came back. 502 with EWS and ActiveSync fine means the web listener is down: look for the web lines in the server's log (section 8). |
| Webmail two-step lock | A user's two-step sign-in is locked (10 wrong codes after a correct password), or has a wrong code on record | The alert names the address and when the lock ends. Ask the user; to unlock at once, `pyexchange-admin web-totp-reset <address>`. |

**Weekly DMARC digest.** `pyx-dmarc-digest.timer` (Mondays at 08:00) summarises the aggregate DMARC reports in the report
mailbox into one notification (counts, source addresses and reporter names, never mail content). Enable it once the
report mailbox exists ([dns-and-deliverability.md](dns-and-deliverability.md)): `systemctl enable --now
pyx-dmarc-digest.timer`; try `python -m pyxops.dmarc_digest --dry-run`.

**The monitor's code does not travel with `pyx-deploy`.** It lives in `/usr/local/lib/pyx-ops`, a separate installed copy,
so new checks arrive only when `deployment/ops/install.sh` is run again (as root, from the updated checkout; it starts
nothing).

## 8. The web UI: behind a proxy, or on its own

Webmail, the admin panel, ActiveSync, EWS and Autodiscover are one process. The setup wizard asks how the web is reached;
the answer is `PYEXCHANGE_DIRECT_TLS` or `PYEXCHANGE_TRUSTED_PROXIES` in the settings.

| | Direct (Let's Encrypt) | Your own proxy |
|---|---|---|
| Who owns 443 | This server: one listener, and the host name chooses webmail or the protocols. | Your proxy. |
| Certificate | ACME HTTP-01 for the mail, webmail and autodiscover names, under the state directory (`tls/`). Port 80 answers the challenge and redirects. | Yours. The proxy's certificate does not reach port 25. |
| Renewal | The server's own daily task; see below. | Yours. |
| Client address | The socket's. No proxy header is read. | `X-Real-IP`, else the last `X-Forwarded-For` hop, believed only from `PYEXCHANGE_TRUSTED_PROXIES`. |
| Also needed | Port 80 reachable from the internet. | The proxy forwards to the server's listeners; `PYEXCHANGE_TLS_CERT` and `PYEXCHANGE_TLS_KEY` set, for STARTTLS on 25 and 587 and for 465. |

**Direct mode, renewal.** A daily task (first check five minutes after start) renews the certificate when 30 days are
left, using the same challenge answers as the port-80 listener; the new files are loaded at once, no restart. A failure is
an ERROR in the log (`journalctl -u pyexchangeserver | grep -i renew`), is retried after 6 hours (Let's Encrypt allows five
failed orders an hour per name), and is written to `<state dir>/tls/renewal.json`, which the monitor's certificate check
reads, so a renewal that keeps failing alerts while weeks of validity are left. To retry by hand, fix the cause (port 80
closed, the DNS record moved) and restart; it checks again within five minutes. Only a certificate the wizard made
(`fullchain.pem` and `privkey.pem` side by side) is renewed by the server. **Renewal has been tested against a fake ACME
server only, not a real certificate authority**; watch the log around the first real renewal, about 60 days after setup.

**Proxy mode.**

* **Upgrading a custom installation.** Without an explicit bind, a standalone server now listens on
  loopback. If the proxy runs on a different machine, set `PYEXCHANGE_HTTP_HOST` and `PYEXCHANGE_WEB_HOST`
  to the private backend address and restrict those ports to the proxy. Check `PYEXCHANGE_SMTP_HOST`
  and `PYEXCHANGE_MSA_HOST` on custom installations. Direct TLS and trusted proxy installations keep
  their public mail listeners.
* The server's protocol listener binds `PYEXCHANGE_HTTP_HOST` on `PYEXCHANGE_HTTP_PORT` (ActiveSync, EWS, Autodiscover) and
  the web UI binds `PYEXCHANGE_WEB_HOST` on `PYEXCHANGE_WEB_PORT`. The wizard sets the web port (default 8444) and one
  loopback or private bind address for both, and refuses `0.0.0.0` and public addresses. Never expose these ports to the
  internet. When `PYEXCHANGE_TLS_CERT` and `PYEXCHANGE_TLS_KEY` are set, both listeners serve that same certificate, so the
  proxy connects to them over HTTPS (it need not verify the certificate); without them they speak plain HTTP.
* Send `mail.`, `autodiscover.` and `webmail.` names to the right listener, keep the `Host` header, and set `X-Real-IP` to
  the client address and `X-Forwarded-For` to the incoming chain with that address appended last. Allow request bodies of
  at least 64 MiB for the protocol names.
* **The client-address rule.** The sign-in failure limiter and the web UI's limits key on the client address. Behind a
  proxy the server sees only the proxy's address, so `PYEXCHANGE_TRUSTED_PROXIES` must list the proxy's address or network
  (and only that): from any other peer the headers are attacker-controlled and ignored. A listener's own address is never
  believed as a proxy. Without a proxy list, a standalone network TLS listener limits Exchange sign-ins
  by the socket peer. Plain HTTP without trusted proxies is limited to loopback. The web UI in proxy mode
  requires the list. If
  your proxy runs in a container and its address is NATed away before it reaches the server, every client looks like the
  proxy; fix that first. Docker's port driver has the same problem in the other direction, see
  [install-docker.md](install-docker.md), section 3.
* **Certificate reload.** The server re-checks the two files named by `PYEXCHANGE_TLS_CERT` and `PYEXCHANGE_TLS_KEY` every
  `PYEXCHANGE_TLS_RELOAD_INTERVAL` seconds (default 3600; `0` turns it off). When the resolved path, modification time or
  size changed, it validates the new pair in a throwaway context and then loads it into the one context shared by SMTP and
  the HTTPS listeners: new connections get the new certificate, existing ones are untouched, and the log shows one INFO line
  (`TLS certificate reloaded: ...`). A mismatched or half-written pair keeps the old certificate, logs one warning per change,
  and is retried each interval. No restart is needed.

**A web-setting mistake can take every protocol down.** The web listener shares a process with EAS, EWS and SMTP. The
server refuses to start (exit status 2, "refusing to start" in the log, naming the setting) when the web port is set and
`PYEXCHANGE_WEB_ORIGIN` is missing or not `https://`, when `PYEXCHANGE_TRUSTED_PROXIES` is empty (except in direct mode),
or when `PYEXCHANGE_WEB_DEV` is on for a non-loopback host; a bind failure on the web port aborts startup the same way.
Under `Restart=always` that is a restart loop. After any edit of the `PYEXCHANGE_WEB_*` lines, restart and watch
`journalctl -u pyexchangeserver -f` until `web UI on:` appears and `systemctl is-active pyexchangeserver` stays `active`.
In a loop, `journalctl -u pyexchangeserver -n 50 --no-pager` names the setting and `ss -ltnp | grep <port>` shows who
holds a port. The quick relief is to comment out `PYEXCHANGE_WEB_PORT` and restart (the web UI is off unless it is set).

**To switch the web UI off** without a restart, remove its host from the proxy; with a restart, remove the web lines.

**Web sessions and two-step.** Sessions are server-side: 12 hours idle, 30 days with "Keep me signed in"; a changed
password ends them. Sign-in uses the primary address or an alias, the password, then a two-step code; the first sign-in
sets two-step up (a QR code, then ten recovery codes shown once). Two-step accounts use [app passwords](#app-passwords)
on devices. `pyexchange-admin web-sessions-revoke <address>|--all` signs people out of the web. `web-totp-reset <address>` is for a
lost phone. A script sets a password with `set-password <address> --password-stdin` (one line of standard input);
`--password VALUE` works but warns, because an argument is visible in the process list. Request logs are one line per
request (`proto=WEB`: method, route pattern, status, user, address, duration; never ids, queries, subjects, bodies or
addresses of mail).

**Forwarded mail.** Under Settings -> Forwarded mail a user lists the Outlook.com or Gmail accounts they forward their own mail from; mail from them that failed DMARC only through forwarding goes to the Inbox, not Junk (`PYEXCHANGE_FORWARDER_PROVIDERS` adds domains; the reasoning is PD-8 in `docs/decisions.md`). Each such copy logs `trusted forwarder:` at INFO with the mailbox id and the two domains.

### App passwords

**Upgrading from 0.1.4 or earlier.** Check that users with two-step sign-in can reach webmail and have
their authenticator or recovery codes before upgrading. The upgrade adds an empty `app_password` table.
As soon as the new server starts, those users need app passwords on their devices, including the
administrator created by the wizard. Accounts without two-step continue to use the mailbox password.

1. Sign in to webmail with the account password and a code. Open **Settings → App passwords**.
2. Name the device, enter the account password and a fresh code, and copy the password shown once.
3. On the iPhone or Mac, update the password on the existing Exchange account. Keep the address,
   server and calendars as they are. For a separate SMTP client, create another password and use
   port 587 with STARTTLS or 465 with TLS. Repeat for each device.

Each app password gives access to the same mailbox over ActiveSync, EWS, Autodiscover and SMTP.
It cannot sign in to webmail. Treat it like a password even after copying it into the device.
To retire a phone or replace a lost credential, revoke its entry on the same page. The next protocol
request or SMTP submission checks the change. Other app passwords keep working. Each account can
have up to 20.

Changing or resetting the account password revokes **all** app passwords. Removing or resetting
two-step also revokes them and allows the account password on devices until enrollment resumes.
If the account password may have leaked, change it before resetting two-step. A rollback to an
older server also restores the old sign-in behavior.

## 9. Mail front-door hardening

Port 25 receives mail from other servers. Use 587 with STARTTLS or 465 with TLS for submission.
If an older device can submit only on port 25, set `PYEXCHANGE_SMTP_MX_AUTH=1` with a TLS certificate
and key and restart. This makes AUTH available to all clients of the inbound listener after STARTTLS.

Layers in front of the mailboxes, on the inbound port 25 and, where it makes sense, the submission ports. None needs a
schema change; each has a switch in the settings ([configuration.md](configuration.md)) and takes effect after a restart.

| Layer | What it does | Reply | Switch |
|---|---|---|---|
| Greylisting | Honours rspamd's "defer" for unauthenticated internet mail | `451 4.7.1 Try again later` after DATA | `PYEXCHANGE_GREYLIST=0` |
| Rate limits | Per client address: connections, connection rate, messages, recipients | `421 4.7.0` instead of the greeting, `451 4.7.1`, `452 4.5.3` | `PYEXCHANGE_SMTP_LIMITS=0` |
| HELO forgery | A stranger that opens with **our** name | `550 5.7.1` at MAIL FROM | `PYEXCHANGE_HELO_FORGERY_REJECT=0` |
| Reverse DNS and HELO sanity | Scored by rspamd, never refused (RFC 5321 4.1.4) | none; it moves mail towards Junk | rspamd's settings |
| DMARC reports | Aggregate reports parsed into a weekly digest | none | `systemctl disable --now pyx-dmarc-digest.timer` |

**Greylisting.** rspamd's greylist module is adaptive: it looks at a message only after every other filter has scored it at
or above the `greylist` threshold (4; add-header is 6 and reject 15). For a sender it has not seen, it answers "soft reject"
until the record is 300 seconds old. The retry of the same message, from the same or another network, then passes. Mail
that scores below 4 (valid SPF and DKIM, a forward-confirmed reverse name, a proper HELO) is never delayed; what lands in
the band is mostly bots, cheap virtual servers and misconfigured senders. A real mail server keeps the message and retries;
a fire-and-forget bot does not. The server turns the request into `451 4.7.1` at the end of DATA, with nothing stored.
**Never deferred:** authenticated submission, a client that is not a global address, the null sender (bounces and
auto-replies about mail your users sent), and a message addressed to an SRS return address. `PYEXCHANGE_GREYLIST_MIN_WAIT`
(default 300 s) is how long after the first deferral the same message is accepted whatever rspamd says. Greylisting does
nothing without rspamd. The shipped rspamd configuration is in `deployment/rspamd/local.d/`.

**Limits.** Per client address (IPv6 by /64): at most 10 open connections and 30 new ones a minute (the 11th and 31st get
`421 4.7.0` instead of the greeting and are closed; a refused attempt counts toward the minute, so a client that hammers
stays out); 100 messages per connection; 100 recipients per message (`452 4.5.3`); 200 messages an hour. A session that
asks for 20 recipients that do not exist is cut (`421 4.7.0`). An *authenticated* session is limited by **account** for
the per-message numbers instead (500 recipients, 500 messages an hour), so a compromised mailbox is capped and a household
behind one address does not share a budget. Never limited: loopback; a client connecting to the server's own address from
that address (the monitor does); the addresses in `PYEXCHANGE_SMTP_LIMIT_EXEMPT`. The counters live in memory in one
process; a restart resets them. The startup log has one `SMTP rate limits on:` line, and each refusal kind is logged once a
minute per client (`journalctl -u pyexchangeserver | grep 'SMTP limit'`).

Three ceilings hold for the whole process, whatever the client addresses (a few hosts, or one routed IPv6 /48, get round
the per-address numbers): `PYEXCHANGE_SMTP_MAX_TOTAL_CONNECTIONS` (200; `421 4.3.2`), `PYEXCHANGE_SMTP_DATA_MEMORY_MIB` (128: the
message data DATA stages hold in memory at once; the message that goes over is read out and answered `451 4.3.2`, and the
sender retries) and `PYEXCHANGE_SMTP_DATA_TIMEOUT` (900 s for one message to arrive after DATA, then the connection is
dropped). Loopback and exempt clients are outside them. Size them to the host: the budget should stay well below its memory.

`PYEXCHANGE_SMTP_INBOUND_AUTH_CONCURRENCY` (3) is how many inbound messages may be in their SPF, DKIM and DMARC checks at
once. Their DNS lookups hold one of the few workers that EAS, EWS and sign-ins share, for as long as the sender's own
name servers take, so the others wait for a turn on the event loop and, after 30 seconds, are answered `451 4.3.2`.
`PYEXCHANGE_SMTP_MIN_FREE_MIB` (512) is the free space the database's volume must keep for mail to be accepted: below it
`MAIL FROM` and the end of DATA are answered `452 4.3.1` (the sender retries) and one line is logged, so a sender cannot
fill the disk that every other write needs.

Message size: 32 MiB on port 25, 48 MiB on 587 and 465 (a web send of the 35 MiB of attachments the web UI allows is a
47.9 MiB message). An oversized message is read to its end and refused `552`; a `MAIL FROM` that declares a larger `SIZE`
is refused at once. These are constants in `smtp/datastage.py`, not settings. ActiveSync and EWS take a request body of
`PYEXCHANGE_HTTP_MAX_BODY_BYTES` (64 MiB). The session timeout is 300 seconds between commands and re-arms as a message's
bytes arrive, so a phone on a slow uplink is not cut off mid-message.

**Port 465 (implicit TLS)** is limited on the raw connection before the handshake, because nothing can be said before TLS:
a connection over a limit is closed without a reply. Two fixed numbers bound the handshake itself: at most 100
connections in their handshake at once, whatever their address, and 10 seconds to finish it (`smtp/limits.py`). For a
stricter host-level cap, `deployment/firewall/pyx-smtps-connlimit.service` adds iptables rules refusing a 21st
simultaneous connection to port 465 from one address (IPv4) or /64 (IPv6) with a TCP reset. It needs `iptables` and
`ip6tables`; read the unit before installing it:

```
install -m 0644 deployment/firewall/pyx-smtps-connlimit.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now pyx-smtps-connlimit.service
```

Stopping the unit removes the rules; disabling it keeps them off after a reboot.

**HELO that claims to be this server.** A client that is not this server (a global address that is not the one it
connected to, not the outbound source, and whose forward-confirmed reverse name is not the name it claims) and that opens
with our host name, a mail domain a local user's address or alias uses, or our own address literal, is refused `550 5.7.1`
at MAIL FROM. Authenticated sessions are never judged by their EHLO, nor are the addresses in
`PYEXCHANGE_SMTP_LIMIT_EXEMPT`. The own names are derived from `PYEXCHANGE_HELO_NAME`, `PYEXCHANGE_INBOUND_AUTHSERV_ID`,
`PYEXCHANGE_SRS_DOMAIN`, `PYEXCHANGE_DKIM_DOMAIN`, the users' domains and `PYEXCHANGE_HELO_OWN_NAMES`. One INFO line per
refusal (`HELO forgery refused`); nothing the client typed is echoed.

**Reverse DNS and HELO: scored, never refused.** A server may check the HELO against the client's address but must not
refuse a message on that basis, and plenty of honest servers have no reverse name or a silly HELO. rspamd's `hfilter`
module scores them: a HELO with no dot, `localhost` or `*.local` scores 3.0; a bare IP literal 3.0 or 4.5; a name that
resolves elsewhere 1.0 or 0.3; a reverse name that looks dynamic (`dsl`, `pppoe`, `nat` ...) 0.5 to 3.0; no reverse name at
all 2.5 plus 2.0. A sender with no reverse name therefore scores 4.5 on that alone: into the greylist band and no further.
The server passes `Hostname` to rspamd only when the reverse name forward-confirms.

**DMARC aggregate reports.** The `_dmarc` record's `rua=` address asks the big receivers for a daily XML report of who sent
mail claiming to be your domain. Create the mailbox (`pyexchange-admin add-user dmarc-reports@example.org --no-login`; it
only receives), publish the record ([dns-and-deliverability.md](dns-and-deliverability.md)), and read the result with
`pyexchange-admin dmarc-report [--days 7] [--json] [--no-dns]`. Failing sources are hosts that sent mail claiming to be
the domain without passing SPF or DKIM alignment: a forgotten server, a forwarder, or a spoofer. Docker: run it with
`docker compose exec`.

## 10. The `pyexchange-admin` commands

`pyexchange-admin --help` lists them; `pyexchange-admin <command> --help` gives the options. Every address argument
accepts a primary address or an alias unless it says otherwise.

| Command | What it does |
|---|---|
| `init-db` | Create the database tables. |
| `add-user` | Create a user and mailbox (`--mailbox-type Room`, `--no-login`, `--password-stdin`). |
| `set-password` | Change a user's password (asked for twice, or `--password-stdin`). |
| `list-users` | List users. |
| `disable-user` / `enable-user` | Stop an account signing in (mail still arrives) / let it sign in again. |
| `delete-user` | Delete a **disabled** account and its mailbox, devices, rules and queue (`--confirm` with the address again). |
| `grant-admin` / `revoke-admin` | Give or take the web admin role (not from the last active admin). |
| `admin-enrol-code` | Print a one-time code for an admin without two-step to set it up (valid one hour). |
| `list-admins` | List the web admins. |
| `setup-url` | First run: a new one-hour token for the setup wizard. |
| `tls-order` | Direct TLS: order the certificate now, for a restore or a move (server stopped, DNS already here; `--mail-host`, `--webmail-host`, `--email`). |
| `settings-revert` | Restore the settings the panel kept before its last apply. |
| `admin-allow-clear` | Remove the admin panel's IP allow-list. |
| `add-alias` / `remove-alias` / `list-aliases` | Give a user another address (it may be in another mail domain; `--no-dns` skips the MX check), remove one, list them. |
| `dkim-keygen` | Make a DKIM key for a mail domain and print its DNS TXT record (`--selector`, `--dir`). |
| `dmarc-report` | Summarise the DMARC reports in the report mailbox (read only). |
| `remove-device` | Remove a user's device partnership(s) and their sync state (`--device-id` for one). |
| `reset-sync` | Make every client of one mailbox start over (rolls its sync epoch); `--all` does every mailbox, the step after a database restore. |
| `check-folders` | Report mailboxes whose default folders (Inbox, Calendar ...) are missing or moved. |
| `check-blobs` | Audit the blob store, read only; exits 1 on a violation (`--deep` hashes every blob again, `--compare-legacy` compares rows held in both forms). |
| `repair-blobs` | Recount the blob reference counts (a dry run unless `--apply`); deletes nothing. |
| `store-blobs` | Move messages and files still in the old columns into the blob store, online (`--dry-run`, `--verify`, `--release-legacy`). |
| `unshare-blobs` | The inverse, for a code rollback (section 6): write the old form back from the store. Service stopped. |
| `reparse-mail` | Re-read the stored MIME of mail delivered before a parser fix (dry run unless `--apply`; `--folder`, `--since`, `--before`, `--limit`). |
| `empty-mailbox` | Delete every item created before `--before` (section 12). |
| `repair-all-day` | Rewrite all-day events stored in the old shape as dates and a zone (dry run unless `--apply`). |
| `get-folder-permission` / `set-folder-permission` | Print or set a grantee's access-rights role on a mailbox folder. |
| `add-delegate` / `remove-delegate` / `list-delegates` | Grant, revoke and list delegates on a mailbox. |
| `web-sessions-revoke` | Sign one user (or `--all`) out of the web UI. |
| `web-totp-reset` | Turn two-step off, revoke app passwords and sign the user out. Devices can use the account password until re-enrollment. |

## 11. The blob store

Message bodies and attachment content are kept once each, by hash, in the `blob` and `blob_data` tables. The server
reclaims a blob when its last reference goes: normally within seconds of a deletion (and at the next start if it was
stopped). The reclaim runs in short transactions. Deleted bytes stay in the database file as free pages, and in the
replica and the backups for 31 days.

* `pyexchange-admin check-blobs [--deep]` is read only. It checks counts, references, sizes and lengths, and with `--deep`
  the SHA-256 of every blob. It prints counts and ids, never a byte of mail. The drill runs it weekly on a restored copy.
* `repair-blobs` recounts the reference counts from the rows that refer to them. A count too high leaks a blob; one too
  low is the dangerous direction, and the foreign keys still refuse a delete. It is a dry run unless `--apply`, exits 1
  while a recount is pending, and names what a recount does not mend (a blob without data, data without a blob, a wrong
  length). It deletes nothing and writes no message byte.
* `store-blobs` and `unshare-blobs` convert rows between the blob store's form and the older columns. A 0.1.0 database
  writes the blob form from the start, so you need them only for a database that came from an older build, or to go back
  (section 6). `store-blobs --release-legacy --i-have-a-fresh-backup FILE` is **destructive**: it empties the old columns of
  rows whose new form joins to exactly them, and refuses to start unless FILE is a backup that holds every byte it is about
  to destroy and is newer than the last conversion. Take the backup with SQLite's backup API (`python -m pyxops.dbbackup`),
  never `cp`. All of these work online, in slices of at most 8 MiB or 200 rows, and the options `--pause MS` and
  `--dry-run` slow or preview them.
* The monitor's "Blob store garbage" alert: look at `journalctl -u pyexchangeserver | grep reclaim`, run `check-blobs`, and
  if a count is wrong, `repair-blobs`.

## 12. Emptying a mailbox

`pyexchange-admin empty-mailbox <address> --before <instant>` deletes everything a mailbox holds that was **created on the
server before an instant**, for example a test mailbox that becomes a real one. Items created after the instant are never
touched.

```
pyexchange-admin empty-mailbox alex@example.org --before 2026-01-15T12:00:00Z            # dry run
pyexchange-admin empty-mailbox alex@example.org --before 2026-01-15T12:00:00Z --apply    # delete
pyexchange-admin check-folders                                                           # afterwards
```

Take a backup-API copy first. The dry run prints counts per folder and kind (mail, calendar, contacts, tasks, notes,
journal, other), the user folders it would remove, and the counts of what it never touches. It never prints subjects or
names.

* **Removes:** every item created before `--before` in every folder (Deleted Items, Sent, Drafts, Junk, hidden ones too)
  with its attachments, recipients and properties; the server records that name it; user folders created before the
  cut-off that end up empty; the mailbox's still-queued outbound messages created before the cut-off. The cut-off is the
  server's creation time of the item, not the date the sender claims.
* **Keeps:** the user, password, aliases, default and system folders, devices, delegates, folder permissions, out-of-office
  settings, inbox rules, and other mailboxes (a meeting shared with another local mailbox stays there).
* **Sends nothing:** no cancellations, bounces or read receipts.
* **Clients:** the last step rolls the sync epoch (as `reset-sync`), so every client starts over. It is safe with the
  server running (short transactions of `--batch-size` items) and idempotent.
* The bytes it deleted stay in the database file as free pages until the server's reclaim has run (within seconds while
  it runs, or at the next start), and in the backups for 31 days.

### 12.1 Scheduled messages (send later)

A message a user scheduled (web "Send later", or an EWS client's deferred-send time) is an `outbound_message` row
in the state `scheduled` (its time is `next_attempt_at`) plus the message itself as an item in the user's Outbox.
The admin panel's **Mail queue** shows these rows under *Scheduled*, with the sender and the time only (never the
message or its recipients), and cannot retry or remove them: **disable or delete the account** to stop them (a
disabled or deleted account's scheduled mail is never sent; the send is checked again when it is due). Each user
may hold 50 messages and 50 MiB of them at once. The relay releases due ones in its pass (every 15 seconds); a
message that the account's hourly send limit holds back is tried again every five minutes. A released row ends
`sent`; one refused at its time ends `failed` with the reason in *Last error*, and the message goes back to the
user's Drafts. Design and threat list: [send-later.md](send-later.md).

## 13. Troubleshooting

| Symptom | Look at |
|---|---|
| The server does not start | `systemctl status pyexchangeserver` and `journalctl -u pyexchangeserver -n 50` (Docker: `docker compose logs --tail 100 pyexchange`). A refusal names the setting. |
| It restarts in a loop after a settings change | `pyexchange-admin settings-revert`, restart; or comment out the line you added. Section 8. |
| Every client says the password is wrong | `pyexchange-admin list-users` (is the account `active`?), then `set-password`. Check the sign-in limiter: many wrong passwords from one address block it for 15 minutes first; the log has the line. Wait or restart the server. |
| Phones stop syncing after a restore or a rollback | `reset-sync` for each affected mailbox, or `reset-sync --all` (section 5.3). |
| A sudden 403 from a public client | A reverse proxy or blocklist in front of the server is refusing the address. Check the proxy's log. |
| Mail is not arriving | Port 25 reachable from outside? `ss -ltnp \| grep :25`; the host firewall and the provider's. Then the MX record and `journalctl -u pyexchangeserver --since -1h \| grep -i smtp`. |
| Mail is not leaving | The Mail queue page (state and last error); outbound port 25 blocked by the provider; the reverse DNS and SPF ([dns-and-deliverability.md](dns-and-deliverability.md)). |
| A deploy left `last_deploy.json` at `in-progress` | Section 6. |
| The web sign-in page answers 502 | The web listener is down while the protocols are up: the server log's web lines, the proxy's upstream address. |
| A monitor alert you do not understand | Run it once without sending: `pyxops.monitor --dry-run`. The table in section 7 names every check. |

For anything else, open an issue at <https://github.com/pyexchangeserver/pyexchangeserver/issues> with the relevant log
lines. Remove addresses and secrets first.
