# Installing with Docker (recommended)

One Linux host can serve your family's or team's mail, calendars, contacts, reminders and
notes. The server runs in one container. A named volume, `pyx-data`, holds your mailboxes,
keys and certificates.

**First time here?** Work through sections 1–5. Leave your old mail service running until
you've checked the new one. The change that sends incoming mail here is the **MX record**,
and you can save it for last.

[Prepare Docker](#3-client-addresses-the-port-driver-read-this-first) ·
[Start setup](#5-install-step-by-step) · [Back up or restore](#7-backups-of-the-one-volume) ·
[Upgrade](#8-upgrade-by-image-tag-and-roll-back) · [Add spam filtering or alerts](#10-optional-components) ·
[Connect Apple devices](getting-started.md#2-get-your-sign-in-details)

## 1. What you need

- A Linux host running **rootless Docker** and Compose 2.24 or later. You'll need `sudo` for
  a host setting. If you prefer a dedicated Linux account, use [systemd](install-systemd.md).
- A domain you can edit and a public IP address. [Check your provider](dns-and-deliverability.md#1-before-you-start)
  for reverse DNS and port 25 in both directions before you commit to a host.
- Local disk space for your mail and a second copy of the database during backups.

Run these as the user who owns the rootless daemon. Look for `rootless` under Security Options.
Lingering keeps Docker running when you sign out.

```bash
docker info
docker compose version
sudo loginctl enable-linger "$USER"
```

## 2. The Docker files in this repository

Most people only edit two files next to [compose.yaml](../compose.yaml). Compose reads
`PYX_IMAGE` from `.env`. The server reads optional overrides from `pyexchange.env`. A third,
`secrets/monitor.env`, holds the address for [alerts on your phone](#alerts-on-your-phone).
Keep these files private and out of Git. The wizard saves other settings in the database.

| If you want to check… | Open |
|---|---|
| What runs and which ports it uses | [compose.yaml](../compose.yaml) |
| How the image is built | [Dockerfile](../Dockerfile) |
| How Docker decides the server is healthy | [healthcheck.py](../deployment/docker/healthcheck.py) |
| Where the backup profile writes | [litestream.yml](../deployment/docker/litestream.yml) |
| What the container test covers | [docker_rehearsal.sh](../scripts/docker_rehearsal.sh) |

## 3. Client addresses: the port driver (read this first)

**Do this before the first `docker compose up`.** RootlessKit's default `builtin` port
driver can make every connection look like it came from the same gateway. The server then
checks SPF against the wrong address. DMARC and greylisting suffer, and one person's failed
sign-ins can block everyone.

### 3a. slirp4netns network and port driver

For a small server, start here. Install `slirp4netns` 0.4.0 or newer from your distribution.
Run `systemctl --user edit docker.service` as the Docker user and add this override.

```ini
[Service]
Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_NET=slirp4netns"
Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_PORT_DRIVER=slirp4netns"
```

Run `systemctl --user restart docker`. This restarts the daemon for your other containers
too. If you run `dockerd-rootless.sh` by hand, export the same variables before starting it.

### 3b. pasta (needs a Docker and RootlessKit that support it)

For higher throughput, Docker 28 or later with a compatible RootlessKit can use `pasta` from
the `passt` package. Use this override in place of the one above and restart the daemon.
If it won't start, go back to slirp4netns.

```ini
[Service]
Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_NET=pasta"
Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_PORT_DRIVER=implicit"
```

### 3c. Check it before you rely on it

To check before setup, briefly allow TCP 9999 from a second machine and run this on the host.

```bash
docker run --rm -p 9999:9999 python:3.12-slim python -c '
import socket
with socket.create_server(("0.0.0.0", 9999)) as server:
    connection, address = server.accept()
    print(address[0])
    connection.close()'
```

Run `nc mail.example.org 9999` from the second machine, substituting your host or public IP.
You should see that machine's public address on the Docker host. If you see a private gateway
address, check the driver and restart Docker. Close the temporary firewall rule.

After setup, look for distinct `ip=` values in SMTP and web logs from different networks.
**Admin → Health → Client addresses** needs ten connections before it can warn you.

**Start with IPv4.** Both drivers preserved IPv4 addresses in testing. Neither delivered IPv6
to the container reliably, even with an IPv6 Compose network. Leave IPv6 blank in the wizard
and omit the AAAA record until you've verified a real IPv6 connection and its source address.

## 4. The low ports: one sysctl, once

Rootless Docker needs permission to publish the mail and web ports. On a dedicated mail host
you can allow **every unprivileged process on the host** to bind ports 25 and up.

```bash
echo 'net.ipv4.ip_unprivileged_port_start=25' | sudo tee /etc/sysctl.d/99-pyx-lowports.conf
sudo sysctl --system
```

On a shared host you may prefer firewall redirects or a TCP forwarder that preserves client
addresses. Publish high host ports by editing the left side of the `ports:` mappings and
forward the public ports to them. Repeat the address check.

Allow TCP at the provider and host firewalls. Restrict 8445 to your own address during setup.

| Host → container | Purpose |
|---|---|
| 25 → 2525 | Incoming mail from other servers |
| 587 → 2587 and 465 → 2465 | Sending from SMTP clients with STARTTLS or implicit TLS |
| 443 → 8443 | Webmail, admin, ActiveSync, EWS and Autodiscover |
| 80 → 8080 | Let's Encrypt challenges and HTTPS redirects |
| 8445 → 8445 | Setup only |

## 5. Install, step by step

### Start the server

Use a matching Git tag and image version. These commands assume a fresh checkout. On an
existing server, [upgrade in place](#8-upgrade-by-image-tag-and-roll-back) to keep your settings.

```bash
git clone https://github.com/pyexchangeserver/pyexchangeserver.git
cd pyexchangeserver
git checkout v0.1.8
echo 'PYX_IMAGE=ghcr.io/pyexchangeserver/pyexchangeserver:0.1.8' > .env
docker compose pull pyexchange
docker compose up -d
docker compose logs pyexchange
```

To build locally, leave `PYX_IMAGE` unset and use `docker compose up -d --build` in place
of the pull and start commands. The build fetches pinned base images and locked dependencies
and tags the result `pyexchangeserver:local`.

### Open the wizard from your computer

Look for `FIRST-RUN SETUP` in the logs. Keep this output private. Only setup and the port 80
certificate challenge run at first, so you can finish configuration before accepting mail.

1. Open `https://mail.example.org:8445/` using **your host's address**. The printed URL
   may show a container address your computer can't reach.
2. Your browser will warn about a self-signed certificate. Check the SHA-256 fingerprint
   against the one in the logs. **Stop if they differ.** Enter the one-time token. If an hour
   has passed, run `docker compose exec pyexchange pyexchange-admin setup-url` for a new one.
3. Check the preflight results. Enter your domain and host names, then publish the
   [DNS records](dns-and-deliverability.md#2-the-records) shown, leaving MX alone.
4. Choose Let's Encrypt for the port mappings above. Keep port 80 open for renewals.
   [Using your own proxy](operations.md#8-the-web-ui-behind-a-proxy-or-on-its-own) needs
   different port mappings and an SMTP certificate.
5. Create your first account. It's the administrator. Set up two-step sign-in and save your
   recovery codes somewhere outside this server. The **Extras** page shows the commands for
   [optional services](#10-optional-components). Run them after the next step.
6. Choose **Finish**. The server exits successfully and Docker restarts it in normal mode.
   Keep `restart: unless-stopped` so this works. Close the 8445 firewall rule.

### Check your first mailbox

Run `docker compose ps` and look for `healthy`. Sign in at `https://webmail.example.org/`
and open **Admin → Dashboard**. [Test delivery and move MX](dns-and-deliverability.md#3-publish-mx-last)
when you're ready. For each iPhone or Mac, make a password in
**Settings → Sign-in and security → App passwords**
and [add your Exchange account](getting-started.md#2-get-your-sign-in-details).

| If you're stuck | Try this first |
|---|---|
| Docker can't publish a port | Check `ss -ltnp` for an existing listener and review [the host permissions](#4-the-low-ports-one-sysctl-once). |
| Setup won't open | Check the host address, port 8445 and `docker compose logs --tail 100 pyexchange`. |
| Let's Encrypt can't verify a name | Check public DNS, port 80 and any unexpected AAAA record. |
| Setup finished but webmail won't load | Check `docker compose ps`, the restart policy and the webmail DNS name. |

## 6. The volume

Run `docker volume inspect pyx-data` to locate the volume under your Docker user's storage.
Inside the container, `/data` holds `pyexchange.db`, its `-wal` and `-shm` files, `dkim/`,
and `state/` with setup data, the restart marker, ACME account and TLS certificates.

Keep the database on a local filesystem. Inspect it through `docker compose exec pyexchange`.
Avoid editing the volume by hand. **`docker compose down -v` can delete your mail.**

UID 10001 inside the container maps to a high subordinate UID on the host. The named volume
handles this automatically. If you choose a bind mount, give a dedicated empty directory to
that mapped user first.

```bash
docker run --rm -v "$PWD/data:/data" --user 0:0 --cap-add CHOWN alpine chown 10001:10001 /data
```

## 7. Backups of the one volume

You need **the database and the keys**. Also save `.env`, `pyexchange.env`, any Compose
overrides and `secrets/` separately in encrypted storage. Try restoring to a scratch volume
before relying on a backup.

### Save a copy now

**A consistent copy on demand** uses SQLite's online backup. A plain copy of a running
database can miss recent writes in the WAL. Allow room on the volume for a second database
(`docker compose exec pyexchange du -h /data/pyexchange.db`). The 64 MiB temporary filesystem
is too small for most mailboxes.

Run this from the checkout with an encrypted home directory, or substitute another encrypted
directory outside the checkout. Run one backup at a time and avoid rotating keys during it.

```bash
(
  set -e
  umask 077
  backup_dir=$(mktemp -d "$HOME/pyx-backup-$(date +%F)-XXXXXXXX")
  docker compose exec pyexchange python -I -c "
import sqlite3
source = sqlite3.connect('file:/data/pyexchange.db?mode=ro', uri=True)
copy = sqlite3.connect('/data/.backup-copy.db')
source.backup(copy)
copy.close()"
  docker compose cp pyexchange:/data/.backup-copy.db "$backup_dir/pyexchange.db"
  docker compose exec pyexchange rm /data/.backup-copy.db
  chmod 600 "$backup_dir/pyexchange.db"
  docker run --rm -v pyx-data:/data:ro alpine tar czf - -C /data dkim state > "$backup_dir/pyx-state.tgz"
  printf 'Backup saved in %s\n' "$backup_dir"
)
```

The printed directory contains `pyexchange.db` with all your mail and `pyx-state.tgz` with
DKIM, TLS and ACME private keys. These files are private but unencrypted. Encrypt both before
taking them off the host. Move any older `pyx-state-*.tgz` and `pyexchange-*.db` backups out
of the checkout too.

### Keep an off-host copy with Litestream

**Continuous replication** covers the database. Repeat the copy above whenever keys or
certificates change, including after setup, adding a domain or rotating DKIM.

1. Create `secrets/` beside `compose.yaml` with `mkdir -p -m 700 secrets`.
2. Create `secrets/litestream.env` with your S3-compatible provider's values, one per line.
   Include `PYX_BACKUP_REGION` only if your provider needs it.

   ```dotenv
   LITESTREAM_ACCESS_KEY_ID=
   LITESTREAM_SECRET_ACCESS_KEY=
   PYX_BACKUP_BUCKET=
   PYX_BACKUP_ENDPOINT=https://s3.example.net
   PYX_BACKUP_REGION=eu-central-1
   ```

3. For a **new** replica, run `head -c 32 /dev/urandom | base64 > secrets/ssec.key`.
   Never overwrite an existing key. Litestream needs all 44 characters encoding 32 bytes.
   Keep a second copy in a password manager. [Losing the key loses the backups](operations.md#the-backup-key-the-one-thing-never-to-lose).
4. If you [share a bucket](#share-a-bucket-between-servers), assign each server a prefix.
   [Set file permissions](#give-the-containers-read-access), then run
   `docker compose --profile backup up -d`. Check `docker compose logs litestream` for a
   successful snapshot and replication. Litestream shares `pyx-data` to read the WAL and
   keep its working files.

### Give the containers read access

Repeat after adding or changing files in `secrets/`. Compose reads the environment files
as you, `monitor.env` for the server among them. The backup and monitoring services read
mounted files as UID 10001. Keep ownership with your user and grant the mapped group read access.

```bash
# Rootless Docker
docker run --rm -v "$PWD/secrets:/s" alpine sh -c 'chown 0:10001 /s /s/* && chmod 750 /s && chmod 640 /s/*'
```

For rootful Docker the equivalent command is
`sudo chown "$USER":10001 secrets secrets/* && chmod 750 secrets && chmod 640 secrets/*`.
If Compose says "permission denied", check that you still own each `*.env` file.

### Share a bucket between servers

Give each server a unique prefix **before** you start replication. Copy
`deployment/docker/litestream.yml` to `secrets/litestream.yml`, change `path:`, set permissions
as above and add this to `compose.override.yaml`. Both services must use the same replica.

```yaml
services:
  litestream:
    volumes:
      - ./secrets/litestream.yml:/etc/litestream.yml:ro
  monitor:
    volumes:
      - ./secrets/litestream.yml:/etc/litestream.yml:ro
```

### Restore to an empty volume

**A restore replaces mailbox data and brings back credentials from the backup date.**
Keep clients and incoming mail off this host until you've checked both. Use a fresh host
or test volume first. On an existing host, stop all active profiles with
`docker compose --profile "*" down`. Preserve and verify an independent copy of `pyx-data`
before you remove the old volume with `docker volume rm pyx-data`.

Set `backup_dir` to your decrypted backup directory. For older dated copies, update the two
`/in/` filenames. This example restores the on-demand pair and leaves the server stopped.

```bash
(
  set -e
  backup_dir="$HOME/pyx-backup-DATE-SUFFIX"
  docker volume create pyx-data
  docker run --rm -v pyx-data:/data --mount "type=bind,src=$backup_dir,dst=/in,readonly" alpine sh -ec '
    test ! -e /data/pyexchange.db
    chmod 700 /data
    cp /in/pyexchange.db /data/pyexchange.db
    tar xzf /in/pyx-state.tgz -C /data
    chown -R 10001:10001 /data'
)
```

To recover a newer database from S3, omit the `cp` line above and restore the key archive.
With the original backup settings and encryption key in `secrets/`, run the following
against the empty database path. `--no-deps` keeps the mail server stopped.

```bash
docker compose --profile backup run --rm --no-deps litestream \
  restore -config /etc/litestream.yml /data/pyexchange.db
```

If direct TLS has no certificate, point DNS here, make port 80 reachable and run
`docker compose run --rm --service-ports pyexchange pyexchange-admin tls-order` before starting.
It writes `fullchain.pem` and `privkey.pem` under `/data/state/tls/` for the mail and webmail
hosts and each `autodiscover` name already pointing here.

Review revoked devices and two-step changes since the backup. To reset an affected
password while the service is stopped, use
`docker compose run --rm --no-deps pyexchange pyexchange-admin set-password alex@example.org`
with the user's address. This revokes their [app passwords](operations.md#app-passwords).

Make every device fetch current data. Without this reset, old sync tokens can hide changes.
Keep client traffic blocked until the reset completes.

```bash
docker compose up -d
docker compose exec pyexchange pyexchange-admin reset-sync --all
docker compose ps
```

Restart your chosen profiles, verify replication, test sign-in and delivery, then reopen access.

## 8. Upgrade by image tag, and roll back

Read the [release notes](../CHANGELOG.md), check [device sign-in](operations.md#app-passwords)
and [make a backup](#save-a-copy-now). Keep the previous image (`docker image ls`). If you
maintain your own `compose.yaml`, compare it with the new release's. Replace both example
versions below with your chosen release.

```bash
git fetch --tags
git checkout v0.1.8
sed -i 's|^PYX_IMAGE=.*|PYX_IMAGE=ghcr.io/pyexchangeserver/pyexchangeserver:0.1.8|' .env
docker compose pull pyexchange
docker compose up -d
docker compose logs --tail 50 pyexchange
docker compose ps
```

Compose recreates the container and keeps the volume. The server migrates its database at
startup. Include the profiles you normally run so they upgrade too. For a local build use
`docker compose up -d --build`. Check for `healthy`, then send and receive a message.

To go back, check [database compatibility](operations.md#migrations-what-a-rollback-can-rely-on).
If compatible, restore the old checkout and `PYX_IMAGE` and run `docker compose up -d`. If the
old image can't read the newer data, [restore the pre-upgrade backup](#restore-to-an-empty-volume)
before starting it. That loses writes since the backup and requires `reset-sync --all`.

## 9. What differs from a systemd install

- **Admin controls.** Docker runs without the root helper. For host actions such as starting
  rspamd, backups or monitoring, the panel shows the Compose command. For logs, use
  `docker compose logs --tail 200 pyexchange`.
- **Settings.** Environment values override the panel and appear read-only. **Apply** saves
  the old settings, writes `/data/state/restart-marker.json` and exits cleanly. Keep
  `restart: unless-stopped` or `always`. Opening the listeners confirms the change. If startup
  fails first, the next start restores the previous settings. If that fails too, the panel
  reports `failed` and leaves recovery to you. [Check the logs](operations.md#13-troubleshooting).
- **Alerts.** The server itself tells your phone of a new role, account or forwarding rule. On
  systemd the root helper does. You enter the address [in a file](#alerts-on-your-phone), not
  in the panel.
- **Scheduled jobs.** The monitor profile replaces systemd timers. There's no nightly
  configuration archive under Docker. Remember to save your keys and local configuration.
- **Health.** Docker's health check tests the SMTP greeting or the setup port. The panel
  also checks whether client addresses reach the server.

## 10. Optional components

Add these when your first mailbox works. To keep several profiles together, use multiple
`--profile` flags when starting or updating, or set `COMPOSE_PROFILES=rspamd,backup,monitor`
in `.env` once you've configured all three.

### rspamd (spam filtering): `docker compose --profile rspamd up -d`

Run this once **in your shell** beside `compose.yaml`. It generates a shared controller
password. Compose treats `$(openssl rand -hex 16)` in an env file as literal text, which
makes that password predictable. To replace an old password, remove the previous rspamd
entries from both files before running the commands.

```bash
(
  set -e
  umask 077
  touch .env pyexchange.env
  chmod 600 .env pyexchange.env
  rspamd_password=$(openssl rand -hex 16)
  printf '\nPYX_RSPAMD_PASSWORD=%s\n' "$rspamd_password" >> .env
  printf '\nPYEXCHANGE_RSPAMD_URL=http://rspamd:11333\nPYEXCHANGE_RSPAMD_PASSWORD=%s\n' "$rspamd_password" >> pyexchange.env
)
```

Run `docker compose --profile rspamd up -d`. Add `--force-recreate` after rotating a password.
This starts rspamd, Redis and a private Unbound resolver on the Compose network.

Three extra volumes hold generated configuration (`pyx-rspamd-conf`), statistics
(`pyx-rspamd-data`) and learned spam and greylist data (`pyx-redis-data`). Losing them
costs the filter its training. Mail stays in `pyx-data`. If `172.31.53.0/24` overlaps your
network, change the subnet, resolver address and `rspamd-init`'s `options.inc` together.

### Litestream: `--profile backup`

[Configure the bucket, key and access permissions](#keep-an-off-host-copy-with-litestream)
before starting replication. No extra volume is needed.

### Alerts on your phone

Two senders share one address. **The server** tells you what somebody did: opened Admin from a
new address, gave a role, added an account or [a rule that forwards mail](operations.md#notices).
**The monitor** below tells you when a check fails. You can use either without the other.

1. Install the ntfy app and subscribe to a topic with a name nobody can guess.
2. Create `secrets/` if necessary with `mkdir -p -m 700 secrets`. Put the topic's address in
   `secrets/monitor.env` and [set permissions](#give-the-containers-read-access).

   ```dotenv
   PYX_NTFY_URL=https://ntfy.example.org/a-topic-nobody-can-guess
   ```

3. Run `docker compose up -d` **once**, and again whenever you change the address. The server
   gets it when its container is made, so a restart isn't enough. The monitor reads the file
   at each run.

`docker compose logs pyexchange` then says `alerts to the phone on`, and **Admin → Backups**
says **Set up**. To try it, open Admin from an address you haven't used, such as your phone's
mobile network. Treat the topic's address as a secret. Anyone with it may read alerts. What
the server sends is a fixed sentence without names or addresses. The details are in
[the notice](operations.md#notices), which goes to the Inbox.

**If you maintain your own `compose.yaml`,** the server gets the address only with the second
file in this list. You can also add it in `compose.override.yaml`. Without it the server runs
as before and sends no alerts of its own.

```yaml
services:
  pyexchange:
    env_file:
      - path: ./pyexchange.env
        required: false
      - path: ./secrets/monitor.env
        required: false
```

### Monitoring: `docker compose --profile monitor up -d`

Set up [alerts](#alerts-on-your-phone) first. Without an address you can read the checks in the
log, and there's no weekly digest. The monitor can also ping an outside service that warns you
when the pings stop, even when your server is offline. For that, add its address to
`secrets/monitor.env`. Use a 30-minute period and an hour's grace.

```dotenv
PYX_HEALTHCHECK_URL=https://hc-ping.example.org/your-uuid
```

```bash
docker compose run --rm monitor python -m pyxops.monitor --dry-run
docker compose --profile monitor up -d
docker compose logs monitor
```

The dry run sends and saves nothing. The scheduler runs jobs in UTC and catches up each
missed job once after downtime.

| When | What happens |
|---|---|
| Three minutes after start, then every five minutes | Check SMTP, EWS, ActiveSync, certificates, queue, storage, sign-in locks and configured services. |
| Sundays at 04:30 with backups | Restore to `/data/.drill-tmp`, check the copy against live data and remove it. Allow four times the database size plus 64 MiB of free space. Docker skips the systemd bundle and keyless-read checks. |
| Mondays at 08:00 | Send a [DMARC digest](dns-and-deliverability.md#dmarc-reports). |

Checks use the public mail name (`PYEXCHANGE_HELO_NAME`) and IPv4. After verifying IPv6,
add `PYX_OPS_IP_FAMILIES=v4 v6` to `pyexchange.env`. Set `PYEXCHANGE_DIRECT_WEB_HOST`
to include web sign-in. With the backup files present the monitor checks replication, the
latest snapshot and restore drill. With `PYEXCHANGE_RSPAMD_URL` it also checks rspamd and
Redis. See [what each alert means](operations.md#7-monitoring-and-alerts).

The monitor shares the image and volume, publishes no ports and needs no Docker socket.
Its memory limit is 384 MiB. A check or drill used about 90 MiB on a small database.

## 11. Hardening that is in place, and what to keep

Keep the read-only root filesystem, temporary `/tmp`, UID 10001, `cap_drop: [ALL]`
and `no-new-privileges`. Leave the Docker socket, privileged mode and writable source
mounts out of the service. A root job that runs code the server can edit would give
that code control of the host. Run checks from the image with `docker run --rm IMAGE …`
and keep up with releases that update base image digests.

## 12. What was proven on a real rootless host

The project tested Ubuntu 26.04 with Docker 29.9.3 rootless, one vCPU, 1 GB RAM and 2 GB
swap. These observations come from one small installation. Your memory needs may vary.

- Both port drivers kept IPv4 addresses. Low ports worked and lingering brought the server
  back after reboot. **IPv6 didn't reach the server reliably.**
- A local build took about 30 seconds. The wizard obtained a real Let's Encrypt certificate.
  ActiveSync, Autodiscover, EWS, webmail, STARTTLS on 25 and 587 and SMTPUTF8 worked.
  A UTF-8 message delivered over SMTP read back unchanged over EWS.
- A backup restored to another volume kept the account and certificate. A rebuild and
  upgrade preserved the database. UID mapping matched the host's subordinate range.
- rspamd scored and greylisted a message and Litestream replicated to S3. With a roughly
  60 MB database, these services and the server used about 520 MB of host memory.

The [container rehearsal](../scripts/docker_rehearsal.sh) also exercises setup, permissions,
restart and delivery on rootful Docker with the same restrictions, loopback ports and fake
DNS and ACME services. **Renewal has only been tested with a simulated certificate authority.**
[Watch the first renewal](operations.md#8-the-web-ui-behind-a-proxy-or-on-its-own) when
30 days remain.
