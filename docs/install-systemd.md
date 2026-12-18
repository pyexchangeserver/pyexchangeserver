# Installing with systemd (alternative)

The recommended install is Docker ([install-docker.md](install-docker.md)). Use this one if you want the server as a
plain systemd service under a dedicated account, with the root-owned admin helper that lets the admin panel restart the
server, switch rspamd and backups on and off, and read the journal.

This is a young project with one maintainer. The installer is tested on Debian and Ubuntu only.

## 1. The layout

| What | Where |
|---|---|
| Code (a git checkout, owned by root, read-only to the server) | `/opt/pyexchangeserver` |
| State: database, setup and ACME certificates | `/var/lib/pyexchange` (account `pyexchange`) |
| Configuration: `pyexchange.env`, `ops.env`, DKIM keys, backup credentials | `/etc/pyexchangeserver` |
| Database copies taken before a deploy | `/var/backups/pyexchangeserver` |
| Server unit | `/etc/systemd/system/pyexchangeserver.service` |
| Ops tooling, independent of the checkout | `/usr/local/lib/pyx-ops`, with `pyx-deploy` and `pyx-rollback` in `/usr/local/sbin` |
| Admin helper socket | `/run/pyx-admin-helper.sock` |

The ops tooling is installed apart from the checkout on purpose: rolling the checkout back can never remove the tool
that rolls it back. Every path and unit name above is a default that you can change in
`/etc/pyexchangeserver/ops.env` (shell variable assignments, such as `PYX_APP_DIR=...`; `deployment/ops/lib.sh` lists
them). A reverse proxy in front of the server is optional, and the tooling does not depend on one.

## 2. What you need

* Debian or Ubuntu with systemd, root, and a public IP address.
  The system `/usr/bin/python3` must be 3.11 or newer (Debian 12, Ubuntu 22.04 and later): the root helper and the ops
  tooling run on it, and `install.sh` refuses an older one. The server itself runs on the Python 3.12 that `uv` fetches.
* A domain whose DNS you can edit ([dns-and-deliverability.md](dns-and-deliverability.md)). Ports 80 and 443 must be free
  for the Let's Encrypt mode, and 25, 465 and 587 for mail.
* Docker only if you want rspamd (spam filtering): the helper starts it as containers. Without Docker the wizard says
  how to install it, or lets you skip it.
* Network access for `uv` to fetch Python 3.12 or newer and the locked dependencies.

The setup wizard's preflight checks the clock, disk, memory, Docker, the public addresses and whether a connection out
on port 25 works.

## 3. Install

```
git clone https://github.com/pyexchangeserver/pyexchangeserver.git
cd pyexchangeserver
git checkout v0.1.5                      # a release tag
sudo deployment/install-server.sh --dry-run     # prints every step, changes nothing
sudo deployment/install-server.sh
```

The script is idempotent: run it again to refresh the units. It never overwrites the env file, the database or the
keys. It:

1. checks the OS and that it runs as root; installs `uv` if it is missing (the official installer into
   `/usr/local/bin`, or `--uv-bin FILE` for a binary you downloaded);
2. makes the system account `pyexchange` (no login) and the directories under `/var/lib/pyexchange` and
   `/etc/pyexchangeserver`;
3. puts the code in `/opt/pyexchangeserver`: a git clone of the commit you ran it from (so `pyx-deploy` can move it
   later), or a plain copy if the source is not a git checkout; then runs `uv sync --frozen --no-dev` there;
4. writes `/etc/pyexchangeserver/pyexchange.env` once: the database URL, `PYEXCHANGE_SETUP_PORT=8445`,
   `PYEXCHANGE_DKIM_DIR`, `PYEXCHANGE_STATE_DIR` and the mail ports (`PYEXCHANGE_SMTP_PORT=25`,
   `PYEXCHANGE_MSA_SUBMISSION_PORT=587`, `PYEXCHANGE_MSA_SMTPS_PORT=465`; without them the server listens on the
   development ports 8025, 1587 and 1465, and an env file from an older run of the script needs these three lines
   added by hand). The wizard stores everything else in the database;
5. runs `deployment/ops/install.sh --no-credentials-yet` (section 6);
6. installs the server unit and the admin helper, with the helper's socket group set to the `pyexchange` account;
7. enables and starts the helper socket and the server, and prints **the setup URL, a one-hour token and the
   certificate's fingerprint**.

Other options: `--no-start` installs without starting, `--source DIR` installs a different checkout, `--destdir DIR`
stages the files under `DIR` without touching the machine (for inspection and tests).

The server unit runs as `pyexchange` with `CAP_NET_BIND_SERVICE` as its only capability, a read-only file system except
the state and DKIM directories, and `Restart=always`.

## 4. The first-run wizard

On the first start the server has no account, so it serves **only** the setup wizard, on port 8445, with a self-signed
certificate. Open the printed URL in a browser on your own computer, compare the certificate fingerprint with the one
the browser shows, and enter the token. The token is spent when you use it. If it is lost or an hour has passed, run
`pyexchange-admin setup-url` as the `pyexchange` account (section 8) for a new one.

The steps, each saved so that you can resume:

1. preflight (clock, disk, memory, Docker, addresses, outbound port 25);
2. domain and host names (the DKIM key is made here);
3. DNS: publish the records it lists, except MX; the live checker shows which are right;
4. TLS: Let's Encrypt (this server owns 443 and answers the HTTP-01 challenge on port 80), or your own reverse proxy;
5. the first account, which becomes the admin, with two-step sign-in and recovery codes;
6. optional components (rspamd, monitor and alerts, backups);
7. finish.

Finish ends setup mode. The process exits and `Restart=always` brings it back in normal mode, and the last page moves
to `https://webmail.<domain>/admin`. Publish the MX record last, when the Dashboard's launch checklist says to.
Before connecting your phone or Mac, open webmail and [create a password for each device](operations.md#app-passwords)
under **Settings → App passwords**.

Setup mode runs only when `PYEXCHANGE_SETUP_PORT` is set, setup is not complete, and the database has no users (or
carries the in-progress marker that setup mode itself writes). A database that has users can never enter setup. The
setup port serves nothing but the wizard.

### TLS: Let's Encrypt or your own proxy

In Let's Encrypt (direct) mode the server owns 443, gets a certificate for the mail, webmail and autodiscover names, and
renews it by itself when 30 days are left. A failed renewal is retried after six hours and is logged as an error. In
proxy mode your proxy owns 443 and the server listens on plain HTTP on one private or loopback address that you choose;
set `PYEXCHANGE_TLS_CERT` and `PYEXCHANGE_TLS_KEY` in the env file so that port 25's STARTTLS has a certificate. Renewal
has been tested only against a fake ACME server, not a real one, so watch the journal around the first real renewal.

## 5. The admin helper

`pyx-admin-helper` is a small root service on `/run/pyx-admin-helper.sock` (mode 0660). It starts when the server
connects and leaves after two idle minutes. It does only what a fixed table of verbs allows (restart the server,
rspamd on and off, the monitor and backup units, alert settings, the last lines of one of a fixed list of units' journals,
and the audit anchors), checks every argument against a strict pattern, never takes a path or a shell string, and logs
each call without its arguments. It checks the caller's user id against `PYX_HELPER_ALLOWED_UIDS` (root and the server's
account).

* See it: `systemctl status pyx-admin-helper.socket`, `journalctl -u pyx-admin-helper --since -1h`.
* Without it, each panel that needs the machine says so and shows the command to run by hand. Everything else still
  works. Start it with `systemctl enable --now pyx-admin-helper.socket`.

More on the admin panel itself is in [operations.md](operations.md), sections 2 and 3.

## 6. The ops tooling

`deployment/ops/install.sh` installs the tooling under `/usr/local/lib/pyx-ops` (with its own virtualenv and hash-checked
dependencies), the commands `pyx-deploy`, `pyx-rollback` and `pyx-litestream`, and these units, none enabled until you
or the wizard turn them on:

| Unit | What | When |
|---|---|---|
| `pyx-monitor.timer` | checks the server's health and sends alerts (a push notification, if you set them up) | 3 minutes after boot, then every 5 minutes |
| `pyx-config-backup.timer` | bundles configuration and secrets | nightly at 03:15 |
| `pyx-restore-drill.timer` | restores the latest backup to a scratch file and checks it | Sundays at 04:30 |
| `pyx-dmarc-digest.timer` | summarises the DMARC reports in one notification | Mondays at 08:00 |
| `litestream.service` | continuous replication of the database to S3 | once backups are configured |

`install.sh` is idempotent. Run it again after any change under `deployment/ops/`: the installed copy does not follow
the checkout. It keeps an edited `/etc/pyexchangeserver/litestream.yml` and writes the new one beside it as
`litestream.yml.new`.

**Backups** need Litestream's binary, which a new box does not have. Download a 0.5.x release, check its checksum, and
run `deployment/ops/install.sh --litestream-bin FILE` (it refuses a binary whose version is not 0.5.x). Then use the
admin panel's Backups page, or the wizard's optional step, to enter the S3 settings; the helper writes them to
`/etc/pyexchangeserver/backup`, makes the encryption key if there is none, and shows it once. Save that key somewhere
else: without it a restore fails.

## 7. Upgrading and rolling back

```
git -C /opt/pyexchangeserver fetch --tags
sudo pyx-deploy --dry-run v0.1.5         # read-only checks; prints every step
sudo pyx-deploy v0.1.5
sudo pyx-rollback                        # if you need to go back
```

`pyx-deploy <ref>` takes a branch, tag or commit that is in the checkout's repository. It refuses a dirty work tree.
By default the ref must be a fast-forward of what is checked out (a newer release tag is); `--checkout` does a detached
checkout of any commit and `--merge` allows a merge. In order it:

1. takes a consistent copy of the database with SQLite's backup API to `/var/backups/pyexchangeserver` (mode 0600,
   integrity-checked; a failed copy stops everything);
2. records the previous commit in `/var/lib/pyx-deploy/last_deploy.json` and opens a 15-minute maintenance window so
   that the monitor does not alert about the planned restart;
3. moves the code and runs `uv sync --frozen`;
4. runs the database migration while the old code still serves (so migrations must be additive);
5. restarts the service and smoke-tests it;
6. if the smoke test fails, puts the previous code back, restarts it and tests again, and sends an alert.

The database is never restored or downgraded automatically; the exact commands are printed instead. A deploy takes
minutes. Run it detached so that a dropped SSH session cannot interrupt it:

```
sudo systemd-run --unit=pyx-deploy-$(date +%s) --collect --pipe --wait --setenv=HOME=/root \
    /usr/local/sbin/pyx-deploy v0.1.5
journalctl -u 'pyx-deploy-*' -n 60 --no-pager
cat /var/lib/pyx-deploy/last_deploy.json       # in-progress | ok | rolled-back | rollback-failed
```

`pyx-rollback [--dry-run] [--force] [<commit>]` puts the code back on the commit before the last deploy, or on the one
you name, then syncs, restarts and smoke-tests. It never touches the database; to go back to older data, restore a
copy deliberately. `pyx-deploy` and `pyx-rollback` share one lock (`/run/pyx-deploy.lock`), so a second run is refused
while one is going. Exit codes: 0 done; 1 refused or failed before anything changed; 2 the deploy failed and was rolled
back; 3 the rollback failed too and needs a person.

## 8. Running `pyexchange-admin`

As root, use the `pyexchange` account's environment:

```
runuser -u pyexchange -- bash -c 'set -a; . /etc/pyexchangeserver/pyexchange.env; set +a; exec /opt/pyexchangeserver/.venv/bin/pyexchange-admin <command>'
```

`pyexchange-admin --help` lists the commands; the common ones are `setup-url`, `add-user`, `list-admins`,
`grant-admin <address>`, `set-password <address>`, `settings-revert` and `dmarc-report`.

## 9. If something goes wrong

* The service does not start: `systemctl status pyexchangeserver` and `journalctl -u pyexchangeserver -n 50`.
* A settings change broke the server: the helper reverts it by itself if the server does not answer within 60 seconds.
  By hand, `pyexchange-admin settings-revert` (section 8), then `systemctl restart pyexchangeserver`.
* A deploy was interrupted and `last_deploy.json` says `in-progress` with no `pyx-deploy` running: compare
  `git -C /opt/pyexchangeserver log -1` with the record's `previous_sha`, then run `pyx-rollback`.
