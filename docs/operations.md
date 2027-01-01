# Operations

If you just finished setup, send a message to another mailbox and reply to it. Then
[connect your devices](getting-started.md#2-get-your-sign-in-details), make a [backup](#4-backups) and
[try a restore](#52-check-that-a-restore-works) while the mailbox is still small.

| I want to… | Start here |
|---|---|
| Add someone, an alias or a domain | [Admin pages](#the-pages) · [DNS and mail tests](dns-and-deliverability.md) |
| Sign in on a new phone or retire an old one | [App passwords](#app-passwords) · [Account recovery](#recovery) |
| Get mail moving again | [Troubleshooting](#13-troubleshooting) · [SMTP replies](#9-mail-front-door-hardening) |
| Protect my data or recover a mailbox | [Backups](#4-backups) · [Restoring](#5-restoring) · [Storage checks](#11-the-blob-store) |
| Maintain the server | [Upgrades](#6-upgrading-and-rolling-back) · [Alerts](#7-monitoring-and-alerts) · [TLS and proxies](#8-the-web-ui-behind-a-proxy-or-on-its-own) |
| Work from a terminal | [Run a command](#1-running-pyexchange-admin) · [Command list](#10-the-pyexchange-admin-commands) · [Settings](configuration.md) |

Most everyday tasks work the same on [Docker](install-docker.md) and
[systemd](install-systemd.md). Docker commands run beside `compose.yaml`. The systemd
examples assume a root shell on Debian or Ubuntu unless marked otherwise.

## 1. Running `pyexchange-admin`

Start with `list-users` to check that you're looking at the right server.

**Docker**

```bash
docker compose exec pyexchange pyexchange-admin list-users
```

**systemd**

```bash
runuser -u pyexchange -- bash -c '
  set -a
  . /etc/pyexchangeserver/pyexchange.env || exit 1
  set +a
  exec /opt/pyexchangeserver/.venv/bin/pyexchange-admin list-users'
```

Throughout this guide, `pyexchange-admin` stands for the invocation above. Replace
`list-users` with the command and arguments you need. For repeated work on systemd, use
[the shell function](install-systemd.md#8-running-pyexchange-admin).

Most commands work while the server runs. Check `pyexchange-admin <command> --help`
before making changes. Some maintenance commands preview changes until you add `--apply`.
Password resets and many other commands take effect immediately.

## 2. The admin panel

Sign in to webmail and choose **Admin** from the account menu, or open
`https://webmail.example.org/admin` with your webmail name. The panel manages the service
without opening another person's mailbox. It doesn't show message subjects or bodies.

### Who is an admin

Your first password-enabled user becomes an admin. Rooms and receive-only mailboxes don't
get that role automatically. On a small team, you can give a second person access or use
**Admins → Transfer** to hand over your role in one step.

The panel offers active User accounts with two-step sign-in already enabled. The final
active admin can't be removed, disabled or deleted. If everyone loses access, use
[recovery](#recovery). Command-line role changes appear in the audit log under `cli`.

### Reaching it

Enter your password and a fresh two-step code even if you're signed in to webmail.
The admin session uses a new cookie, so reload other tabs. A plain **404** can mean your
account lacks the role or your address is outside the [allow-list](#the-ip-allow-list).

| When | What to expect |
|---|---|
| After 30 minutes idle or 8 hours total | Enter your password and code again at `/admin/elevate`. |
| More than five minutes after confirming your identity | Sensitive actions send you to `/admin/confirm`. Confirm and repeat the action. |
| When you sign out, change your password or lose the role | Admin access ends immediately. |

Sensitive actions include changing accounts, aliases, roles, domains, DKIM, settings or
the allow-list, emptying mailboxes, making changes through the helper and sending test mail.
Deletion also requires typing the exact address.

An admin who hasn't set up two-step sign-in needs a one-time enrollment code. The first
`add-user` or `grant-admin` prints one when needed. For a replacement, use
`pyexchange-admin admin-enrol-code alex@example.org`. It lasts an hour.

### The pages

| Open | To do this |
|---|---|
| Dashboard | Follow the launch checklist, see health and recent admin activity. |
| Users | Create a User, Room or receive-only mailbox. Manage aliases, devices, sharing, passwords, sign-in, sync and [mailbox cleanup](#12-emptying-a-mailbox). Disable an account before deleting it. |
| Domains | Add a domain and signing key, check or export DNS, test delivery or rotate DKIM. Remove unused secondary domains after moving their addresses. |
| Mail queue | See delivery attempts, envelope addresses and errors. Retry or remove deferred mail. [Scheduled mail](#121-scheduled-messages-send-later) has separate controls. |
| Forwarding | Review forwarding, redirects and automatic replies by user and destination. Set each domain's policy on outside forwarding. |
| Anti-spam | Check rspamd, greylisting and HELO settings. |
| Health | Review the queue, disk, database, certificate, spam filter and monitor. Run integrity checks. |
| Backups | Review the most recent backup and drill. On systemd configure backups and send a test alert. |
| Logs | Read recent journal entries by service and level or find the Docker log command. |
| Settings | Review pending changes, apply them and restrict access by IP. |
| Admins | List, grant, revoke or transfer the admin role. |
| Audit log | Filter changes, verify records and export CSV. |

**For a shared domain**, decide whether people can forward mail outside your hosted
domains. This is on by default. Turning it off blocks new outside rules in webmail and
Outlook and skips existing ones during delivery. [Rules that send mail](rules-editor.md)
skip spam and Junk. Limits are five destinations per rule, 20 per mailbox and 100 sends
per mailbox per hour. When a sending rule is added or enabled, its owner and the admins
[get a notice](#notices).

Host actions use [the systemd helper](#3-the-root-helper-systemd-only). Under Docker or
when the helper is unavailable, the panel gives you a command to run on the host.

### Settings: safe apply

The panel validates each change and keeps it pending. **Apply** saves the working values
and restarts the service. If startup fails, recovery depends on how you installed it.

- **systemd** uses the helper to restart. It reverts the change after 60 seconds without an answer.
  Without the helper, self-restart needs `PYEXCHANGE_SELF_RESTART=1` and `Restart=always`.
- **Docker** exits cleanly. Keep `restart: unless-stopped` or `always`. If the new settings
  prevent the listeners from opening, the following start restores the old values.

If the reverted start fails, check the [logs](#13-troubleshooting). To revert manually,
run `pyexchange-admin settings-revert` and restart. Environment values override the panel
and appear read-only. Change them in [your environment file](configuration.md) and restart
or recreate the container. Domain, DKIM and admin allow-list changes take effect immediately.

### The IP allow-list

Under **Settings**, set `PYEXCHANGE_ADMIN_ALLOW_IPS` to addresses or CIDR ranges.
An empty list permits admin sign-in from any address. The panel refuses a list that
excludes your current address. To recover after an address change, run
`pyexchange-admin admin-allow-clear` and check for a matching environment override.

### The audit log

**Verify** checks a chain of hashes covering each row and its predecessor. Changes record
the time, actor, address, action, target and details in the same transaction. Admin sign-ins
and refused attempts are recorded too. Passwords, codes and keys stay out of the log.

The logger `pyexchangeserver.admin.audit` also records each row regardless of `LOG_LEVEL`.
On systemd, Verify checks [a separate record](#the-audit-anchor) held by the helper.
On Docker only the database chain is available.

### Notices

The server puts a notice in the Inbox of those concerned. If you've
[set up alerts](#get-notified-even-if-the-server-stops), your phone hears of the same event in
one fixed sentence, without a name or an address.

| What happened | Who gets the notice |
|---|---|
| An admin opened Admin from an address that's new for them in the past 30 days | Every admin |
| An admin role was given or taken away | Every admin and the account concerned |
| An admin set up two-step sign-in with a one-time code | Every admin |
| An account was created | Every admin |
| An alias was added or removed | Every admin and the account that holds it |
| A domain was added or removed, or its mail is signed with another DKIM key | Every admin |
| A [rule that sends mail](rules-editor.md) was added, changed or enabled, or waits for confirmation | The mailbox's owner and every admin |
| An admin reset a password | The user, with the admin's name |
| An admin added a delegate or changed a folder's permissions in the panel | The mailbox's owner |
| A mailbox's rules reached the hourly sending limit | The mailbox's owner |

Roles, accounts, aliases and passwords count whether you change them in the panel or with
`pyexchange-admin`, and the notice says which. There's one exception. While every admin still
has an unused [enrollment code](#reaching-it), nobody can open Admin and you're still setting
up the server. New accounts and alias changes from the command line aren't reported then.

On Docker the server sends the alert itself. On systemd [the root helper](#3-the-root-helper-systemd-only)
does. If an alert can't be sent, one warning says so and gives the reason, in
[the log](#13-troubleshooting) or below the command: `an alert was not sent to the phone`.
The change and the notice in the Inbox don't depend on it.

### Recovery

If you still have a recovery code, try it before resetting two-step sign-in. Verify the
account holder's identity before helping someone else recover access.

| Situation | What to do |
|---|---|
| Lost device | Revoke that [app password](#app-passwords) in webmail. Use `web-sessions-revoke <address>` if the device also had an open browser session. |
| Lost authenticator and recovery codes | Reset two-step on **Users** or run `web-totp-reset <address>`. For an admin, then run `admin-enrol-code <address>`. Enroll again promptly. |
| Nobody can open Admin | Run `list-admins` and `list-users`. Recover an active admin with `set-password <address>` if needed, or use `grant-admin <address>` for a trusted account. |
| A new IP address gives a 404 | [Clear the allow-list](#the-ip-allow-list) from the host. |
| The setup token expired | Run `setup-url`. It replaces the old token only while setup is pending. |

**Resetting two-step signs the user out and revokes all app passwords.** Devices can use
the regular password until enrollment resumes. Change a potentially exposed password
**before** resetting two-step. After enrollment, [replace the device passwords](#app-passwords).

Deploys, restores, storage conversions, raw traffic capture and `PYEXCHANGE_WEB_DEV` require
host access. Treat captures as private mail and credentials.

## 3. The root helper (systemd only)

The server runs with limited permissions. The helper handles specific host actions as
root on `/run/pyx-admin-helper.sock` (0660, service account group). It starts on demand
and exits after two idle minutes. Check the socket if the panel can't reach it.

```bash
systemctl status pyx-admin-helper.socket
journalctl -u pyx-admin-helper --since -1h --no-pager
ls -l /run/pyx-admin-helper.sock
```

Run `systemctl enable --now pyx-admin-helper.socket` to start the socket. To update the
helper or the installed rspamd scripts, rerun [the tools installer](install-systemd.md#6-the-ops-tooling).

| Allowed calls | Scope |
|---|---|
| `status`, `restart-server` | Check, restart and revert if necessary. The panel reads `ok`, `reverted` or `failed` from `/var/lib/pyx-admin-helper/restart.json`. |
| `rspamd-enable`, `rspamd-disable`, `monitor-enable`, `monitor-disable` | Manage the corresponding services. |
| `alerts-configure`, `alerts-test`, `alerts-send` | Store settings in `/etc/pyexchangeserver/backup/ntfy.env` and send alerts. Loopback, private and link-local destinations are refused. |
| `backup-configure`, `backup-enable`, `backup-disable` | Manage backup settings and units. |
| `journal` | Read up to 500 lines from an allowed unit. |
| `audit-anchor`, `audit-anchors` | Record and check audit hashes. |

The helper checks `PYX_HELPER_ALLOWED_UIDS` (root and the service account), validates
arguments and runs fixed system binaries. Callers can't pass commands or paths. Logs show
the action, caller and outcome without argument values.

### The audit anchor

After each commit, the helper can append `<id> <hash> <time>` to its private
`/var/lib/pyx-admin-helper/audit-anchors.log`. The file uses mode 0600 and a 4 MiB cap.
IDs must increase by at most 100,000. Rows committed during helper downtime lack anchors.

After a restore, Verify can report missing rows newer than the backup. Investigate first.
New anchors resume when row IDs exceed the last recorded ID. To start a new record
deliberately, preserve the original by moving it aside. Save it separately off-site if
needed. The configuration backup omits it.

```bash
mv /var/lib/pyx-admin-helper/audit-anchors.log{,.$(date +%F-%H%M%S)}
```

## 4. Backups

A working backup gives you **mailbox data, server configuration and the key to read them**.
Keep an independent copy of the key outside the server and practice a restore.

- **Docker** users should [back up the volume and keys](install-docker.md#7-backups-of-the-one-volume)
  and enable the [monitor profile](install-docker.md#10-optional-components) for drills.
  Docker has no nightly configuration archive.
- **systemd** users can [make a local copy now](#make-a-local-copy-on-systemd) and
  [set up encrypted off-site backups](#setting-it-up) in **Admin → Backups**.

### Make a local copy on systemd

Before changing mailbox data, run this in a root shell. It prints the path to a private,
integrity-checked copy. Check free space first. The copy contains the entire unencrypted
mail database. Protect it and keep a separate backup of keys and settings.

```bash
cd /usr/local/lib/pyx-ops
venv/bin/python -m pyxops.dbbackup --dest-dir /var/backups/pyexchangeserver
```

### What is backed up

| What | When | Retention |
|---|---|---|
| SQLite database including mail, calendars, contacts, tasks, notes and device state | Litestream sends changes to S3 every second and takes a daily snapshot. | 31 days of point-in-time recovery with the supplied settings. |
| systemd configuration and secrets | `pyx-config-backup.timer` at 03:15 nightly | 30 daily bundles and the first of each of the last 12 months. |
| Test restore | Sundays at 04:30 | Scratch files are removed after checks. |

The systemd bundle contains `/etc/pyexchangeserver/` except `ssec.key`, service units,
a best-effort rspamd Redis dump and extra files listed in `PYX_BUNDLE_EXTRA_FILES` in
`ops.env` (colon-separated). Its `MANIFEST.json` records sizes and SHA-256 hashes.

Plan separately for the encryption key, certificates and ACME account, generated rspamd
configuration, checkout and local pre-deploy copies. A new host can reissue certificates
and regenerate the spam filter configuration.

### The backup key: the one thing never to lose

S3 encrypts each object with a customer-provided 32-byte key (SSE-C). Save
`/etc/pyexchangeserver/backup/ssec.key` or Docker's `secrets/ssec.key` in a password manager.
Check that your saved copy is a single 44-character base64 line ending in `=`.
**Losing every copy makes recovery impossible.**

The storage provider sees the key on each request. A leaked bucket credential alone can't
decrypt the backups, but write access may allow deletion. Consider bucket versioning and
keep credentials out of Git, support issues and chat.

### Setting it up

On systemd, [install a verified Litestream 0.5.x binary](install-systemd.md#6-the-ops-tooling).
Enter the S3 settings in setup or **Admin → Backups**. Save the generated key when shown.
Check `region:` in `/etc/pyexchangeserver/litestream.yml` against your provider.

For manual setup, create these root-only files in `/etc/pyexchangeserver/backup/` with
mode 0600. Set `umask 077` before creating files.

| File | Contents |
|---|---|
| `s3.env` | One assignment per line for `LITESTREAM_ACCESS_KEY_ID`, `LITESTREAM_SECRET_ACCESS_KEY`, `PYX_BACKUP_BUCKET` and `PYX_BACKUP_ENDPOINT` (HTTPS). |
| `ssec.key` | For a new backup only, run `head -c 32 /dev/urandom \| base64 > ssec.key` in this directory. Never replace the key for an existing replica. |
| `ntfy.env` | [Notification settings](#7-monitoring-and-alerts). |

**Check the first snapshot.** Use `pyx-litestream` to load the host configuration and
credentials. A bare `litestream` can report "bucket required".

```bash
systemctl start litestream.service
sleep 20
pyx-litestream list
journalctl -u litestream -n 20 --no-pager
```

Wait for `replicating` and a recent `last_sync_at`. If you see `level=ERROR`, resolve it
before proceeding. Run each job once and check the results before enabling the schedule.

```bash
systemctl start pyx-config-backup.service
systemctl start pyx-restore-drill.service
(cd /usr/local/lib/pyx-ops && venv/bin/python -m pyxops.monitor --dry-run)
systemctl enable --now litestream.service pyx-config-backup.timer pyx-restore-drill.timer pyx-monitor.timer
```

### Why 31 days, and what it costs

A restore needs a snapshot taken before your chosen time and the changes since. Snapshots
are 24 hours apart and retained for 768 hours, leaving 31 days. Budget for daily snapshots
plus a month of changed pages. Litestream compacts changes at 30 seconds, five minutes
and one hour. Listing a busy replica during restore can take a minute. To keep more history,
raise `snapshot.retention` in `litestream.yml` and restart Litestream.

### Litestream next to the running server

Keep the server's SQLite settings: WAL mode, and `synchronous=FULL`, which puts every change
on the disk before a sender or a device hears that it's stored. Litestream keeps a
long read transaction and performs passive checkpoints. Leave its `_litestream_seq` and
`_litestream_lock` tables in place, including during Alembic autogeneration. Local metadata
on systemd lives in `/var/lib/litestream/pyexchange`.

- Never copy the live file with `cp`, truncate or restart the WAL manually, or run a live
  `VACUUM`. Use [SQLite's online backup API](#make-a-local-copy-on-systemd) for a live copy.
- If you see "disk full while staging ltx file", free space and confirm replication resumes.
  Check snapshot age and replication lag before relying on the replica again.

### The blob store in a backup

Message bodies and attachments live in the same database, in `blob` and `blob_data`.
Every database backup includes them. SQLite reuses free pages, so deleting messages doesn't
shrink the file. Shrinking it requires an offline `VACUUM` with the server stopped.
A [restore drill](#52-check-that-a-restore-works) checks both SQLite integrity and the
[stored content](#11-the-blob-store).

## 5. Restoring

**Start with a copy.** If someone deleted one message, you can inspect the backup without
interrupting anyone. Replacing the live database rolls back **every** mailbox, password
and device to the selected time.

For Docker, use [the volume restore](install-docker.md#restore-to-an-empty-volume).
The commands below assume **systemd**, the default paths and a root shell. Times are UTC.
Stop at any error.

### 5.1 Look at the past

Pick a time within the last 31 days. Omit `-timestamp` for the latest state, or replace
it with `-txid 0000000000000010` for a particular transaction.

```bash
umask 077
work=$(mktemp -d /var/tmp/pyx-restore-XXXXXXXX)
pyx-litestream restore -timestamp 2026-01-15T09:30:00Z \
  -o "$work/restored.db" /var/lib/pyexchange/pyexchange.db
PYEXCHANGE_DATABASE_URL="sqlite:///$work/restored.db" \
  /opt/pyexchangeserver/.venv/bin/pyexchange-admin list-users
```

Keep the same shell if you'll use this copy in [5.3](#53-replace-the-live-database).
For a single message, inspect the scratch database with Python's `sqlite3`. Its `item`,
`item_property`, `attachment` and blob tables hold the content. Avoid inserting rows by
hand into the live database. The private directory holds everyone's mail. Remove the
scratch files when you're done.

### 5.2 Check that a restore works

Both installations can test a Litestream replica while everyone keeps working. The drill
checks for free space of four times the database size plus 64 MiB.

**Docker** uses the [monitor profile](install-docker.md#10-optional-components). With
the backup files in place, run this beside `compose.yaml` and look for `restore drill ok`.

```bash
docker compose run --rm monitor python -m pyxops.drill
```

**systemd** uses the restore drill service.

```bash
systemctl start pyx-restore-drill.service
journalctl -u pyx-restore-drill -n 30 --no-pager
cat /var/lib/pyx-monitor/last_restore_drill.json
```

The drill restores the latest database privately, runs `PRAGMA integrity_check`,
`check-folders` and `check-blobs --deep`, and compares counts per mailbox with the live
server. A few items can change while it runs. The systemd drill also verifies the latest
configuration archive and checks both backups are unreadable without the key. Both drills
delete their copies and alert on a failed step. Investigate a failed restore immediately.

### 5.3 Replace the live database

**Every change since the restore point will be lost.** Tell everyone using the server,
allow space for the old and restored data, and restrict client access until you've
reviewed credentials. First [restore to a private directory](#51-look-at-the-past)
and check that you've chosen the right copy.

```bash
test -n "$work" && test -s "$work/restored.db" &&
  PYEXCHANGE_DATABASE_URL="sqlite:///$work/restored.db" \
  /opt/pyexchangeserver/.venv/bin/pyexchange-admin check-folders
```

If that succeeds, stop the server first to stop writes, then Litestream so it can flush.
Keep the old database and any SQLite side files together in a private directory. These
commands use the same `work` variable as the preview.

```bash
(
  set -e
  test -n "$work" && test -s "$work/restored.db" || exit 1
  systemctl stop pyexchangeserver
  systemctl stop litestream
  cd /var/lib/pyexchange
  previous=$(mktemp -d /var/tmp/pyx-replaced-XXXXXXXX)
  printf 'Keeping previous database in %s\n' "$previous"
  mv pyexchange.db "$previous/"
  for file in pyexchange.db-wal pyexchange.db-shm; do
    if test -e "$file"; then mv "$file" "$previous/"; fi
  done
  install -o pyexchange -g pyexchange -m 600 "$work/restored.db" pyexchange.db
  pyx-litestream reset /var/lib/pyexchange/pyexchange.db
)
```

Before starting the service, complete both checks below. They protect different parts of
the account.

1. **Review sign-ins.** A restore can bring back old passwords, two-step settings, web
   sessions and revoked app passwords. Review changes since the backup. Change affected
   passwords, revoke sessions and [recover two-step access](#recovery) as needed.
2. **Reset sync for every mailbox.** Clients hold tokens from after the restore point.
   Without this reset they may silently miss changes. It leaves credentials intact.

```bash
runuser -u pyexchange -- bash -c '
  set -a
  . /etc/pyexchangeserver/pyexchange.env || exit 1
  set +a
  exec /opt/pyexchangeserver/.venv/bin/pyexchange-admin reset-sync --all'
```

Start replication and wait for `replicating` before starting the server.

```bash
systemctl start litestream
sleep 15
pyx-litestream list
```

Run `systemctl start pyexchangeserver`. Test with one device, then reopen client access.
Apple clients should begin a fresh sync within minutes. Check [audit anchors](#the-audit-anchor).
The next replication writes a full snapshot. Timestamps before the replacement follow
the old history and later ones follow the new one. Keep the previous files until verified.

### 5.4 Disaster recovery: the machine is gone

You'll need your **saved encryption key**, the bucket and its credentials, and a new Debian
or Ubuntu host. You can replace lost bucket credentials at the provider. You can't regenerate
the encryption key. If the IP changed, [update DNS and PTR](dns-and-deliverability.md#2-the-records).
Keep client traffic off the new host while you recover.

**Install the matching release without starting it.** Use the version that wrote your
backup. Verify the Litestream 0.5.x binary before installing it.

```bash
git clone https://github.com/pyexchangeserver/pyexchangeserver.git
cd pyexchangeserver
git checkout v0.1.8
deployment/install-server.sh --no-start
deployment/ops/install.sh --no-credentials-yet --litestream-bin /path/to/litestream
umask 077
install -d -m 700 /etc/pyexchangeserver/backup
```

**Restore the saved key and bucket settings.** Use a private editor to write the original
44-character key to `/etc/pyexchangeserver/backup/ssec.key`. Create `s3.env` beside it
using [the same four settings](#setting-it-up). Keep secrets out of shell history.

```bash
chmod 600 /etc/pyexchangeserver/backup/*
cd /usr/local/lib/pyx-ops
venv/bin/python -m pyxops.fetch list
venv/bin/python -m pyxops.fetch bundle --out /var/backups/pyexchangeserver/config-bundle.tar.gz
tar -tzf /var/backups/pyexchangeserver/config-bundle.tar.gz
```

**Check for `verified` and inspect the paths** before extracting as root. Add
`--date YYYY-MM-DD` to `fetch bundle` for an earlier archive. Extraction replaces local
configuration, service units, `s3.env` and `ntfy.env`. It leaves `ssec.key` alone.
Extra files appear under `/extra/`. If you obtained fresh bucket credentials, put those
back into `s3.env` before restoring the database.

```bash
tar -xzf /var/backups/pyexchangeserver/config-bundle.tar.gz -C /
chmod 600 /etc/pyexchangeserver/backup/*
systemctl daemon-reload
```

The installer created the service account before extraction so file ownership can be
restored. For older archives with root-only ownership, run
`chown -R pyexchange: /etc/pyexchangeserver/dkim`,
`chown root:pyexchange /etc/pyexchangeserver/pyexchange.env` and
`chmod 640 /etc/pyexchangeserver/pyexchange.env`.

**Restore the database.** Add `-timestamp` to select a time if needed.

```bash
pyx-litestream restore /var/lib/pyexchange/pyexchange.db
chown pyexchange:pyexchange /var/lib/pyexchange/pyexchange.db
chmod 600 /var/lib/pyexchange/pyexchange.db
```

**Recover TLS before startup.** For a proxy, restore its certificate and the SMTP key
pair. For direct TLS, the archive omits certificates. Once DNS points here and port 80
is reachable and free, order a certificate. This temporary unit gives `tls-order` the
same low-port permission as the service.

```bash
systemd-run --wait --pipe --collect --uid=pyexchange --gid=pyexchange \
  -p AmbientCapabilities=CAP_NET_BIND_SERVICE \
  -p EnvironmentFile=/etc/pyexchangeserver/pyexchange.env \
  /opt/pyexchangeserver/.venv/bin/pyexchange-admin tls-order
```

Check `PYEXCHANGE_TLS_CERT` and `PYEXCHANGE_TLS_KEY` point to `fullchain.pem` and
`privkey.pem` under the state directory's `tls/`. If you used rspamd, recreate it and
restore the learning data when present.

```bash
bash /opt/pyexchangeserver/deployment/rspamd/run_rspamd_docker.sh
docker cp /extra/rspamd-redis-dump.rdb rspamd-redis:/data/dump.rdb && docker restart rspamd-redis
```

**Review credentials and run `reset-sync --all`** as in [5.3](#53-replace-the-live-database).
Then bring back the services and any timers you used.

```bash
systemctl enable --now pyx-admin-helper.socket litestream.service pyexchangeserver.service
systemctl enable --now pyx-config-backup.timer pyx-restore-drill.timer pyx-monitor.timer
cd /usr/local/lib/pyx-ops
venv/bin/python -m pyxops.smoke
pyx-litestream list
```

Verify replication, send and receive mail and check that devices reconnect. Keep the old
bucket contents until you're confident the new host and its backups work.

## 6. Upgrading and rolling back

Read the [release notes](../CHANGELOG.md), confirm people can sign in to webmail and
[make a fresh backup](#4-backups). Upgrading from 0.1.4 or earlier changes
[how devices sign in](#app-passwords).

### Docker

Follow the [image upgrade](install-docker.md#8-upgrade-by-image-tag-and-roll-back).
Keep the image and Compose file on the same release. Startup updates the schema. Before
going back, verify that the previous image can read the newer database.

### systemd: `pyx-deploy` and `pyx-rollback`

Fetch your target tag and preview the change. Substitute the release you're installing.

```bash
git -C /opt/pyexchangeserver fetch --tags
pyx-deploy --dry-run v0.1.8
```

Look for the planned Alembic upgrade, `no migration` or a warning. Resolve warnings first.
If the release changes `deployment/ops/`, [refresh the installed tools](install-systemd.md#6-the-ops-tooling)
from the new release before deploying. They live outside the checkout.

Run `pyx-deploy v0.1.8` locally or use a separate unit so a dropped SSH session can't
interrupt it. Inspect the journal and the deploy record afterwards.

```bash
systemd-run --unit=pyx-deploy-$(date +%s) --collect --setenv=HOME=/root \
    /usr/local/sbin/pyx-deploy v0.1.8
journalctl -u 'pyx-deploy-*' -n 60 --no-pager
cat /var/lib/pyx-deploy/last_deploy.json
tail -3 /var/lib/pyx-deploy/history.log
```

**What happens during a deploy**

1. The tool checks for a clean tree, a known branch, tag or commit, and compatible
   [blob storage](#rolling-back-across-the-blob-store). The default is fast-forward only.
   An equal ref redeploys. `--merge` allows a merge and `--checkout` detaches at a commit.
2. SQLite's backup API makes an integrity-checked copy under `/var/backups/pyexchangeserver/`
   (0600). A failure stops the deploy. Keep this protection enabled. `--no-db-backup`
   skips it.
3. The tool records the previous commit, opens a 15-minute maintenance window, changes
   code and runs `uv sync --frozen`.
4. `pyxops.migrate plan` checks the revision. If needed, `alembic upgrade head` runs with
   the service environment while the old process still serves.
5. After restart, the tool waits up to 90 seconds for `active`. It checks EWS (405),
   ActiveSync OPTIONS (200) over the configured IP families and `check-folders`.
6. Success closes the window and sends a notification. On migration or startup failure,
   the tool tries the previous code, reruns checks, alerts and prints recovery commands.

| Exit | What to do |
|---|---|
| 0 | Verify delivery and devices on the new release. |
| 1 | Resolve a refusal or early failure before retrying. |
| 2 | The deploy failed or was interrupted. The previous code passed its checks. Read the failure before trying again. |
| 3 | Rollback also failed. Check service status immediately. The output gives the previous commit and copy location. |

To return to the commit before the last deploy, preview `pyx-rollback --dry-run` then run
`pyx-rollback`. Supply a commit to choose one explicitly. It syncs dependencies, restarts,
tests and notifies. **Neither tool restores or downgrades the database automatically.**

Both commands take `flock -n /run/pyx-deploy.lock`. A second run exits 1. Use that same
lock for manual checkout changes (`flock /run/pyx-deploy.lock git -C /opt/pyexchangeserver …`).

SIGHUP, SIGINT or SIGTERM after recording a deploy trigger recovery. A power cut or
SIGKILL may leave `in-progress` behind. If no deploy is running, compare
`git -C /opt/pyexchangeserver log -1` with `previous_sha` in the record before running
`pyx-rollback`.

### Migrations: what a rollback can rely on

Each SQLite migration and its revision stamp share one transaction. An interruption leaves
the last completed revision. The previous release must still understand the result because
it serves during migration and may run again after rollback.

For maintainers, add nullable or defaulted columns, tables and indexes. Stage removals,
renames or type changes across releases. Code that introduces derived data, flags or
counters must detect and repair gaps left by a rollback. If clients appear out of sync,
use `reset-sync <address>` or `reset-sync --all`.

| What you see | How to proceed |
|---|---|
| Migration failed | The deploy stops before restart, restores the old code and tests it. Check the alert and printed restore command. |
| Tables but no `alembic_version` row | Compare schemas before considering `alembic stamp <revision>`. |
| Database ahead of the target | Compatible older code leaves the newer database in place. Rollback prints downgrade commands using a scratch `git worktree` and `python -m pyxops.migrate downgrade …`. A downgrade can drop data. |
| Divergent histories | The deploy refuses to migrate. Compare `last_deploy.json` with `sqlite3 <db> 'select * from alembic_version'`. Deploy the code that owns the revision or undo it deliberately. |
| Rollback target needs migrations | Use `pyx-deploy --checkout <commit>` to bring the database forward. |

### Rolling back across the blob store

Release 0.1.0 already uses blobs. Older code may show a stored message as empty. If you
must cross that boundary, use the newer release to restore the old columns first.

1. Run `python -m pyxops.newform count` from the tools directory. Deploy and rollback
   also count automatically. If they print a `NOTE` that counting failed, refresh the
   tools and check manually. They can proceed after that warning.
2. Back up. Stop the service. With the newer code still installed, run
   `pyexchange-admin unshare-blobs --dry-run` and review it. Then run
   `pyexchange-admin unshare-blobs`. It restores bytes and removes unreferenced blobs.
3. Run `pyx-rollback`. A pre-deploy database restore is another option if losing newer
   writes is acceptable.

For incompatible rows, deploy exits 1 before creating a copy or maintenance window.
Rollback asks for `yes` and refuses without confirmation. `--dry-run` previews this.
`--force` bypasses the protection and leaves incompatible data unreadable.

### Rehearsal on a restored copy

For a large migration, run `python -m pyxops.rehearsal --help` from the target checkout's
`deployment/ops/`. Use a separate unit with a memory limit. It restores the latest backup
or copies `--backup FILE` privately, runs migrations and blob conversions, compares bytes
and checks integrity and folders with the new and previous code (`--previous-dir`).
It leaves the live database alone and removes its scratch files.

## 7. Monitoring and alerts

Try one pass first. A dry run shows what you'd hear about without sending alerts.

```bash
# Docker
docker compose run --rm monitor python -m pyxops.monitor --dry-run

# systemd
(cd /usr/local/lib/pyx-ops && venv/bin/python -m pyxops.monitor --dry-run)
```

### Choose what to check

**Docker** uses the [monitor profile](install-docker.md#10-optional-components). It checks
services over the Compose network, uses IPv4 by default and skips systemd bundle checks.

**systemd** uses `pyx-monitor.timer`. Set `PYX_OPS_PUBLIC_HOST` in
`/etc/pyexchangeserver/ops.env` or let it use `PYEXCHANGE_HELO_NAME` and then the wizard's
mail host. Set `PYX_OPS_IP_FAMILIES=v4` if you have no AAAA record. The default checks
IPv4 and IPv6. Set `PYX_OPS_WEBMAIL_HOST=webmail.example.org` to include web sign-in.
The panel's monitor switch writes its choices to `/etc/pyexchangeserver/backup/monitor.env`.

### Get notified even if the server stops

Set a private ntfy topic URL in `PYX_NTFY_URL`. On systemd use **Admin → Backups** to
send a test push, or edit `/etc/pyexchangeserver/backup/ntfy.env`. On Docker use
`secrets/monitor.env` and [run `docker compose up -d` once](install-docker.md#alerts-on-your-phone),
so that the server gets the URL as well as the monitor. Anyone with the URL may read alerts.
Some alerts identify affected accounts. Keep the URL private.

Two kinds of alert arrive there. A title that begins with `[pyx]` comes from the monitor or
another maintenance job and names what failed or recovered. The title `pyexchangeserver admin`
comes from the server, which tells you of [a change somebody made](#notices). It doesn't need
the monitor for that.

For an independent warning, set `PYX_HEALTHCHECK_URL` to an external service that alerts
when pings stop. Choose a 30-minute period and one hour of grace. The monitor sends a ping
after each healthy run. If your host or network dies, that service can still reach you.

Checks start after three minutes and repeat every five. Most need two failures in a row.
Disk, certificate, queue, blob garbage, two-step locks, snapshot and overdue job checks
can alert immediately. Each run sends at most one notification about changes. Persistent
problems repeat every six hours, recovery produces one OK and failed sends retry next run.

### Read an alert

| Alert | First action |
|---|---|
| Server inactive | Check [the logs](#13-troubleshooting) and any [recent deploy](#6-upgrading-and-rolling-back). |
| EWS or ActiveSync | Expect 405 on GET `/EWS/Exchange.asmx` and 200 on OPTIONS `/Microsoft-Server-ActiveSync`. For a 502 check the upstream. For a timeout check DNS, routing and firewall for the affected IP family. |
| Webmail | Expect 200 on `/signin`. If Exchange works but webmail returns 502, check the web listener and proxy route. |
| SMTP 25 | No 220 greeting means incoming delivery is affected. Check the service and port today. [421 can indicate a limit](#9-mail-front-door-hardening). |
| TLS on 443, 25 or 587 | Rejected certificate or fewer than 14 days left. [Check renewal](#8-the-web-ui-behind-a-proxy-or-on-its-own). |
| Outbound queue | No attempt in 10 minutes, waiting over two hours or five failures in 24 hours. Read the last error under **Mail queue** and the outbound logs. |
| Blob store garbage | Reclaim overdue by an hour or inconsistent references. [Run storage checks](#11-the-blob-store). |
| Disk 85% full | Check `df -h` and `docker system df`. Review journal size, captures and old pre-deploy copies. Preserve verified backups. |
| Litestream inactive or behind | Run `pyx-litestream list` and `journalctl -u litestream -n 50`. Check the socket, bucket access, disk and network if last sync is over three minutes old. |
| No snapshot in 36 hours | Run `pyx-litestream ltx -level 9 /var/lib/pyexchange/pyexchange.db` and look for compaction errors. |
| No configuration backup in 36 hours | Check `journalctl -u pyx-config-backup -n 30` for credentials, missing DKIM files or files over 16 MiB. Retry `systemctl start pyx-config-backup.service`. |
| Restore drill failed or overdue by nine days | [Review the failed step](#52-check-that-a-restore-works). Treat a failed latest restore as urgent. |
| rspamd, Redis or proxy container | Check `docker ps -a` and `docker logs --tail 50 <name>`. Mail still arrives unscored if rspamd stops. Set `PYX_OPS_FRONT_DOOR_CONTAINER` for a proxy on systemd. |
| Two-step sign-in | A wrong code followed a correct password. Ten wrong codes can lock the account. Contact the owner and check for an exposed password before [recovery](#recovery). |
| `pyexchangeserver admin` | Read [the notice](#notices) in your Inbox. If nobody you trust made the change, look at **Admin → Audit log** and **Forwarding** and change the password of the account behind it. |

### Plan maintenance and weekly reports

`pyx-deploy` opens a maintenance window automatically. For a manual window on systemd,
run these from `/usr/local/lib/pyx-ops`. Close the window when you're done.

```bash
venv/bin/python -m pyxops.maintenance on 30 "planned maintenance"
# After maintenance
venv/bin/python -m pyxops.maintenance off
```

`systemctl stop pyx-monitor.timer` pauses scheduled checks. Start it again afterwards
and remember the independent ping service. Thresholds and alert rules live in
[checks.py](../deployment/ops/pyxops/checks.py) and [alerts.py](../deployment/ops/pyxops/alerts.py).
[Reinstall the tools](install-systemd.md#6-the-ops-tooling) for updates to reach the host.

Once you have a [DMARC report mailbox](dns-and-deliverability.md#dmarc-reports), try
`venv/bin/python -m pyxops.dmarc_digest --dry-run` there. Enable the Monday 08:00 summary
with `systemctl enable --now pyx-dmarc-digest.timer`. It includes counts, source addresses
and reporter names. Docker's monitor schedules it too.

## 8. The web UI: behind a proxy, or on its own

Webmail, Admin, ActiveSync, EWS and Autodiscover share a process with SMTP. The wizard
supports two ways to serve HTTPS.

| Question | Direct TLS (`PYEXCHANGE_DIRECT_TLS`) | Reverse proxy |
|---|---|---|
| Who answers on 443? | The server routes by host name. | Your proxy routes to two private listeners. |
| Who renews the certificate? | The server uses Let's Encrypt and port 80. | You maintain the public and SMTP certificates. |
| Which address counts for sign-in limits? | The socket peer. | A client address supplied by a trusted proxy. |

### Watch the first renewal

Under direct TLS, leave port 80 reachable for HTTP-01 and HTTPS redirects. The server
checks five minutes after startup and daily thereafter. At 30 days remaining it renews
the setup certificate (`tls/fullchain.pem` and `tls/privkey.pem` under the state directory)
and loads the new files immediately.

**Renewal tests use a simulated certificate authority.** Around 60 days after setup,
check the real renewal. Look at `tls/renewal.json` and the logs, for example
`journalctl -u pyexchangeserver | grep -i renew`. Failure produces an error and a retry
six hours later. Check port 80 and [the DNS names](dns-and-deliverability.md#7-the-certificate-and-the-autodiscover-names)
first. A restart schedules another check within five minutes. Repeated failed orders can
hit Let's Encrypt limits.

The server loads a new certificate together with its key before it stores the two. A download
that went wrong counts as a failed renewal, and the old certificate stays. If the stored files
are damaged or gone all the same, the running server keeps the certificate it has loaded and
orders a new one at its next check. **Don't restart it before that:** a server can't start with
a damaged pair.

If it's down already, or its log says that the stored certificate cannot be read, order the
pair with the server stopped. On systemd the command is under
[Recover TLS before startup](#54-disaster-recovery-the-machine-is-gone). On Docker:

```bash
docker compose stop pyexchange
docker compose run --rm --service-ports pyexchange pyexchange-admin tls-order
docker compose up -d
```

### Route a reverse proxy

1. Bind `PYEXCHANGE_HTTP_HOST` and `PYEXCHANGE_WEB_HOST` to loopback or a private
   address. Allow only the proxy to reach these ports. With a remote proxy, set that
   private address explicitly. Custom installations now default to loopback. Check
   `PYEXCHANGE_SMTP_HOST` and `PYEXCHANGE_MSA_HOST` too. Direct TLS and trusted proxy
   installs retain public SMTP listeners by default.
2. Send mail and Autodiscover HTTPS requests to `PYEXCHANGE_HTTP_PORT`, allowing bodies
   of at least 64 MiB. Send webmail to `PYEXCHANGE_WEB_PORT` (wizard default 8444).
   Preserve `Host` and set `PYEXCHANGE_WEB_ORIGIN` to the public HTTPS webmail origin.
3. Configure `PYEXCHANGE_TLS_CERT` and `PYEXCHANGE_TLS_KEY` for SMTP STARTTLS on 25 and
   587 and implicit TLS on 465. With this pair both web backends speak HTTPS too. Configure
   the proxy for HTTPS. A proxy on another machine should verify the upstream certificate:
   turn verification on and set the upstream server name to the certificate's host name,
   because the backends listen on a private address that the certificate doesn't name.
   Without the pair the backends use HTTP, and the submission listeners won't start.
4. List only actual proxy source addresses or narrow networks in
   `PYEXCHANGE_TRUSTED_PROXIES`. Have the proxy overwrite `X-Real-IP` with the client's
   address and append it last in `X-Forwarded-For`. The server prefers `X-Real-IP` and
   otherwise reads the last hop. It ignores headers from other peers.
5. Check the logs from two different networks. If everyone appears as the proxy or gateway,
   fix NAT or the [Docker port driver](install-docker.md#3-client-addresses-the-port-driver-read-this-first)
   before relying on sign-in limits.

The wizard rejects public and wildcard proxy binds. The web listener requires a trusted
proxy list in proxy mode. Exchange without trusted proxies permits plain HTTP only on
loopback. A standalone TLS listener uses the socket peer for limits. Keep sign-in limits
enabled for all network listeners.

For externally managed certificates, `PYEXCHANGE_TLS_RELOAD_INTERVAL` controls file checks
(default 3600 seconds, 0 disables). A changed path, modification time or size triggers
validation. A valid pair applies to new SMTP and HTTPS connections and logs
`TLS certificate reloaded`. An invalid pair leaves the old certificate active, logs a
warning and retries at each interval.

### Check startup after a web change

A bad web setting can stop **every protocol**. Check `journalctl -u pyexchangeserver -f`
or `docker compose logs -f pyexchange` after a restart. Confirm the service stays active.
For a restart loop or exit 2, look for "refusing to start" and check `ss -ltnp` for a
port conflict. Verify the HTTPS origin and proxy settings. Keep `PYEXCHANGE_WEB_DEV` off
on servers. It's restricted to loopback.

To take webmail offline behind a proxy, remove its route. To stop the separate listener,
unset `PYEXCHANGE_WEB_PORT` in the effective settings and restart. Direct TLS serves the
web interface on its shared listener.

### Web sign-in and forwarded mail

Users can sign in with their primary address or an alias. Two-step setup uses an
authenticator QR code and ten recovery codes shown once. `PYEXCHANGE_WEB_REQUIRE_TOTP`
can require enrollment on first sign-in. Sessions expire after 12 hours idle or 30 days
with **Keep me signed in**. Changing the password ends sessions. To sign people out,
use `web-sessions-revoke <address>` or `web-sessions-revoke --all`.

For scripts, send one line to `set-password <address> --password-stdin`. A password passed
as an argument is visible in process listings. Request logs (`proto=WEB`) include method,
route pattern, status, user, IP and duration. Treat logs as private even though message
bodies, subjects and query strings are excluded.

Under **Settings → App settings → Forwarded mail**, list Outlook.com or Gmail accounts that forward your
mail here. This can keep mail in the Inbox when forwarding alone broke DMARC. Extend the
provider list with `PYEXCHANGE_FORWARDER_PROVIDERS`. The log records `trusted forwarder`,
mailbox ID and domains. See [the design decision](decisions.md).

### App passwords

**With two-step sign-in, each iPhone, Mac or SMTP app needs its own password.**
Your regular password and code still sign you in to webmail. Accounts without two-step
use their regular password on devices.

1. In webmail, open **Settings → Sign-in and security → App passwords**.
   Give the device a recognizable name.
2. Enter your account password and a fresh authenticator or recovery code. If you just
   signed in, wait for the next code. Choose **Create app password** and copy it now.
   You won't see it again.
3. [Add the Exchange account](getting-started.md#2-get-your-sign-in-details) or update the password on the existing
   account. Keep the address, server and calendars as they are. For a separate SMTP app,
   create another password and choose 587 with STARTTLS or 465 with TLS.

Each app password gives mailbox access through ActiveSync, EWS, Autodiscover and SMTP.
It can't open webmail. Each user can have up to 20. To retire a phone or replace a lost
password, revoke its entry on that page. The next protocol request or SMTP submission
checks the change. Other devices keep their passwords.

**Changing or resetting the account password revokes every app password.** Removing or
resetting two-step also revokes them and allows the regular password on devices until
enrollment resumes. [Check recovery steps](#recovery) if a password may have leaked.

**Upgrading from 0.1.4 or earlier?** Before upgrading, check that everyone with two-step
can open webmail and has an authenticator or recovery codes. The new `app_password`
table starts empty. Those users, including the wizard-created admin, need device passwords
as soon as the new release starts. Rolling back restores the older sign-in behavior.

## 9. Mail front-door hardening

Port **25** receives mail from other servers. Use **587 with STARTTLS** or **465 with TLS**
for submission. Only if a legacy client requires it, set `PYEXCHANGE_SMTP_MX_AUTH=1`
with a certificate and key and restart. This enables AUTH after STARTTLS for **all**
clients on the inbound listener.

### Understand a delayed or rejected message

A 4xx reply asks the sender to retry. A 5xx reply is permanent. Check the reply and the
client address before adjusting [limits](configuration.md). Restart after changing settings.

| Reply | What it means |
|---|---|
| `451 4.7.1` after DATA | rspamd asked for a retry (greylisting). |
| `451 4.7.1` at MAIL FROM | The sender reached the per-session or hourly message limit. |
| `421 4.7.0` | Too many connections or unknown recipients. |
| `452 4.5.3` | Too many recipients on one message. |
| `421 4.3.2` or `451 4.3.2` | Server-wide connection, memory or authentication capacity reached. |
| `452 4.3.1` | Free space dropped below the reserve. |
| `550 5.7.1` at MAIL FROM | Check whether the sender claimed one of your own names. |
| `552` | Message too large. |

### Greylisting and sender identity

With rspamd enabled, a score of 4 enters the greylist range. The header threshold is 6
and rejection threshold 15. An unfamiliar message in the greylist range is deferred at
the end of DATA without storage. Retrying the same message after 300 seconds can succeed
from another network. `PYEXCHANGE_GREYLIST_MIN_WAIT` bounds the wait for the same message.

Authenticated clients, non-global addresses, null senders and SRS return addresses skip
greylisting. Without rspamd it's inactive. `PYEXCHANGE_GREYLIST=0` turns it off.
See the [shipped rspamd settings](../deployment/rspamd/local.d/).

A public, unauthenticated client claiming the server's name, a local mail domain or its
address literal can trigger `HELO forgery refused`. The check accounts for the server's
own addresses, configured outbound source and forward-confirmed reverse names. It uses
`PYEXCHANGE_HELO_NAME`, `PYEXCHANGE_INBOUND_AUTHSERV_ID`, `PYEXCHANGE_SRS_DOMAIN`,
`PYEXCHANGE_DKIM_DOMAIN`, local user and alias domains and `PYEXCHANGE_HELO_OWN_NAMES`.
`PYEXCHANGE_HELO_FORGERY_REJECT=0` disables this check.

Other HELO and reverse DNS issues contribute to the rspamd score under RFC 5321 section 4.1.4.
The server sends `Hostname` only after forward confirmation.

| Signal | rspamd hfilter score |
|---|---|
| No dot, `localhost` or `*.local` | 3.0 |
| IP literal | 3.0 or 4.5 |
| Name resolves elsewhere | 1.0 or 0.3 |
| Dynamic-looking reverse name | 0.5 to 3.0 |
| Missing reverse name | 2.5 plus 2.0, enough for greylisting |

### Connection and message limits

| Scope | Default |
|---|---|
| Client IP or IPv6 /64 | 10 open connections and 30 new ones per minute. Refusals count too. |
| Session | 100 messages. After 20 unknown recipients the server closes the connection. |
| Incoming sender by address | 100 recipients per message and 200 messages per hour. |
| Authenticated user by account | 500 recipients per message and 500 messages per hour. |
| SMTP message | 32 MiB on 25 and 48 MiB on 587 or 465, including encoding. |
| Webmail and Exchange | 35 MiB of attachments in webmail. `PYEXCHANGE_HTTP_MAX_BODY_BYTES` defaults to 64 MiB for EAS and EWS. |

SMTP checks a declared `SIZE` up front or drains an oversized message before refusing it.
The 300-second idle timer resets on incoming message bytes. SMTP size limits are constants
in `smtp/datastage.py`.

Counters live in memory and reset on restart. Look for `SMTP rate limits on` at startup
and `SMTP limit` refusals, logged once per minute per type and client. Loopback, self
connections and `PYEXCHANGE_SMTP_LIMIT_EXEMPT` bypass limits. Exempt addresses also skip
HELO checks. Keep exemptions narrow. `PYEXCHANGE_SMTP_LIMITS=0` disables rate limiting.

### Protect a small host

Keep the DATA memory budget well below available memory and leave space for incoming mail
and database writes. These defaults govern the whole server.

| Setting | Default and effect |
|---|---|
| `PYEXCHANGE_SMTP_MAX_TOTAL_CONNECTIONS` | 200 concurrent connections. |
| `PYEXCHANGE_SMTP_DATA_MEMORY_MIB` | 128 MiB shared by incoming messages. Excess DATA is drained and deferred. |
| `PYEXCHANGE_SMTP_DATA_TIMEOUT` | 900 seconds for a message after DATA, then disconnect. |
| `PYEXCHANGE_SMTP_INBOUND_AUTH_CONCURRENCY` | Three SPF, DKIM and DMARC checks at once, leaving workers for sign-ins and sync. Others wait up to 30 seconds. |
| `PYEXCHANGE_SMTP_MIN_FREE_MIB` | 512 MiB free on the database volume. Check at MAIL FROM and after DATA. |

Port 465 applies connection limits before TLS, so over-limit connections can close silently.
The handshake allows up to 100 concurrent connections and ten seconds to finish. For a
stricter host limit, review the [firewall unit](../deployment/firewall/pyx-smtps-connlimit.service).
It requires `iptables` and `ip6tables` and resets the 21st connection from an IPv4 address
or IPv6 /64. On systemd, install it from the checkout if you need it.

```bash
install -m 0644 deployment/firewall/pyx-smtps-connlimit.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now pyx-smtps-connlimit.service
```

Stopping the unit removes the rules. Disable it to keep them off after reboot.

### See who's sending as your domain

[Collect aggregate DMARC reports](dns-and-deliverability.md#dmarc-reports) and run
`pyexchange-admin dmarc-report --days 7`. Options include `--json` and `--no-dns`.
A failing source might be a forgotten sending service, a forwarder or a spoofed sender.
To stop weekly notifications on systemd, use `systemctl disable --now pyx-dmarc-digest.timer`.

## 10. The `pyexchange-admin` commands

[Use your installation's command prefix](#1-running-pyexchange-admin). Run
`pyexchange-admin --help` or `pyexchange-admin <command> --help` for exact arguments.
Most commands accept a primary address or alias.

### Accounts and access

| Command | Use it to |
|---|---|
| `list-users` | Check account status and primary addresses. |
| `add-user` | Create a mailbox. Options include `--mailbox-type Room`, `--no-login` and `--password-stdin`. |
| `set-password` | Reset a password interactively or with `--password-stdin`. This revokes app passwords and sends the user [a notice](#notices). |
| `enable-user`, `disable-user` | Allow or block sign-in. Disabled accounts still receive mail. |
| `delete-user` | Delete a disabled account, mailbox, devices, rules and queue. Repeat the address with `--confirm`. |
| `add-alias`, `remove-alias`, `list-aliases` | Manage other addresses, including across domains. `--no-dns` skips the MX check. |
| `grant-admin`, `revoke-admin`, `list-admins` | Manage admin roles while keeping at least one active admin. |
| `admin-enrol-code` | Issue a one-hour code for an admin without two-step. |
| `web-sessions-revoke` | End web sessions for a user or `--all`. |
| `web-totp-reset` | Turn off two-step, end web sessions and revoke app passwords. [Read recovery steps first](#recovery). |
| `remove-device` | Remove device partnerships and sync state. `--device-id` selects one device. Revoke lost devices' app passwords separately. |
| `reset-sync` | Start sync over for one mailbox or `--all` after a restore. |
| `get-folder-permission`, `set-folder-permission` | View or change a person's role on a folder. |
| `add-delegate`, `remove-delegate`, `list-delegates` | Manage delegates on a mailbox. |

### Setup and maintenance

| Command | Use it to |
|---|---|
| `init-db` | Create database tables. |
| `setup-url` | Replace a pending setup token. |
| `tls-order` | Issue a direct TLS certificate with the server stopped and DNS pointing here. Options include `--mail-host`, `--webmail-host` and `--email`. |
| `settings-revert` | Restore settings saved before the last Apply. |
| `admin-allow-clear` | Clear the stored admin IP allow-list. |
| `dkim-keygen` | Generate a signing key and print the public TXT record (`--selector`, `--dir`). |
| `dmarc-report` | Read and summarize aggregate reports. |
| `check-folders` | Find missing or moved default folders. |
| `check-blobs`, `repair-blobs` | [Check stored content and recount references](#11-the-blob-store). |
| `store-blobs`, `unshare-blobs` | Convert between old and new storage formats. [Check rollback instructions](#rolling-back-across-the-blob-store). |
| `reparse-mail` | Re-read stored MIME after a parser fix. Narrow by `--folder`, `--since`, `--before` or `--limit`. Preview before `--apply`. |
| `repair-all-day` | Preview or `--apply` repairs to older all-day events. |
| `empty-mailbox` | [Preview a mailbox cleanup](#12-emptying-a-mailbox) before deleting data. |

## 11. The blob store

The database keeps each unique message body and attachment once, identified by its hash.
When its last reference goes away, the server normally reclaims the space within seconds
or at next startup. The file keeps free pages for reuse. Old content can remain in
replicas and backups for the retention period.

**If Health reports blob garbage**, look for `reclaim` in the logs and run these in order.

1. `pyexchange-admin check-blobs` checks references, counts and lengths without changing
   data. Exit 1 indicates a problem. `--deep` recomputes every SHA-256 hash and
   `--compare-legacy` checks rows present in both formats. Output contains counts and IDs.
2. If counts disagree, preview `pyexchange-admin repair-blobs`. Exit 1 means a recount
   is pending. A high count wastes space. A low count risks premature deletion, though
   foreign keys still protect referenced data.
3. After a backup, `repair-blobs --apply` recounts references. It leaves message bytes
   alone. For missing data or incorrect lengths, investigate the [backups](#4-backups)
   before proceeding.

### Convert older data

Databases created by 0.1.0 or later already use blobs. To migrate earlier columns,
`store-blobs` works online in batches of up to 8 MiB or 200 rows. Use `--dry-run`,
`--pause MS` or `--verify` to review and control the work.

**`store-blobs --release-legacy --i-have-a-fresh-backup FILE` clears old columns.**
Take an [online SQLite backup](#make-a-local-copy-on-systemd) after the final conversion.
The command checks that the backup contains every affected byte and the new form matches
before clearing old values. For the reverse direction, [stop the service before using
`unshare-blobs`](#rolling-back-across-the-blob-store).

## 12. Emptying a mailbox

Use this for a test mailbox you're ready to hand over. **The cutoff uses creation time on
the server** and applies to mail, contacts, calendars, reminders, notes and other items
across all folders. Back up first. Preview with your address and UTC cutoff.

```bash
pyexchange-admin empty-mailbox alex@example.org --before 2026-01-15T12:00:00Z
```

Review counts by folder and item type. The preview omits names and subjects.

- The cleanup removes older items including those in Drafts, Sent, Junk, Deleted Items
  and hidden folders. It removes their attachments, recipients, properties and related
  records, older queued mail, and older user folders left empty.
- It keeps newer items, the account, password, aliases, default and system folders,
  devices, permissions, delegates, automatic replies, rules and other people's copies.
- No cancellation, bounce or read receipt is sent. All devices start a fresh sync.

Only after confirming the preview, repeat with `--apply` and check folders afterwards.

```bash
pyexchange-admin empty-mailbox alex@example.org --before 2026-01-15T12:00:00Z --apply
pyexchange-admin check-folders
```

This works online in short transactions (`--batch-size`) and can be repeated safely with
the same cutoff. [Storage reclamation and backup retention](#11-the-blob-store) still apply.

### 12.1 Scheduled messages (send later)

**Mail queue → Scheduled** shows sender and scheduled time. The sender manages the message
in their Outbox. Admins can't retry or remove it from the queue. To stop a compromised
account from sending, disable it. The relay checks account status again at send time.

Each user can schedule up to 50 messages totaling 50 MiB. A scheduled message has an
`outbound_message` row with state `scheduled` and time `next_attempt_at`. The relay checks
every 15 seconds. An hourly limit delays another attempt by five minutes. A released
message becomes `sent`. A refusal at send time becomes `failed` with a reason under
**Last error**, and the message returns to Drafts. See [Send later](send-later.md).

## 13. Troubleshooting

Start with the last few log lines from your installation. Keep tokens, IPs, account
addresses, message details and private keys out of shared screenshots or issue reports.

```bash
# Docker
docker compose ps
docker compose logs --tail 100 pyexchange

# systemd
systemctl status pyexchangeserver
journalctl -u pyexchangeserver -n 50 --no-pager
```

| Symptom | Check next |
|---|---|
| A device rejects the password but webmail works | Use an [app password](#app-passwords) if two-step is on. Check for recent password changes. |
| Everyone is locked out | Check `list-users` and the sign-in limiter in the logs. Stop repeated attempts, allow the initial 15-minute block to expire and verify real client addresses reach the server. |
| Sync stalled after a restore | Run `reset-sync` for the affected mailbox or `reset-sync --all` [after replacing a database](#53-replace-the-live-database). |
| Mail stopped arriving | Check [public port 25 and MX](dns-and-deliverability.md#5-testing-mail), `ss -ltnp` and recent SMTP logs. |
| Mail won't leave | Read **Mail queue → Last error**. Check outbound 25, relay settings, PTR and SPF. |
| The server keeps restarting | Check the named setting or occupied port. [Revert changes](#settings-safe-apply) and inspect environment overrides. |
| The server won't start and the log ends with an SSL error | The certificate files are damaged or don't belong together. [Order a new pair](#watch-the-first-renewal). |
| A public client gets 403 or webmail returns 502 | Check proxy logs, blocklists and [upstream routing](#route-a-reverse-proxy). |
| An upgrade still says `in-progress` | [Check the deploy record](#6-upgrading-and-rolling-back) before running another command. |
| An unfamiliar alert arrives | [Try a dry run and look up the alert](#7-monitoring-and-alerts). |

Still stuck? [Open an issue](https://github.com/pyexchangeserver/pyexchangeserver/issues)
with your version, installation method, the steps you tried and only the redacted log
lines needed to explain what happened.
