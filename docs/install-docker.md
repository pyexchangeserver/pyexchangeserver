# Installing with Docker (recommended)

pyexchangeserver ships as one container image for a **rootless** Docker host. The design is one `Dockerfile`, one
`compose.yaml` and **one volume** that holds all of the server's state.

* The image contains the code and its virtualenv, owned by root and read-only to the runtime user (uid 10001). It runs
  with a read-only root file system and a tmpfs `/tmp`, with every capability dropped and `no-new-privileges`.
* All state is under `/data` (volume `pyx-data`): the SQLite database and its `-wal` / `-shm` files, the DKIM keys
  (`/data/dkim`), the ACME account and certificates and the setup state (`/data/state`), and the restart marker.
* The container's ports are unprivileged (2525, 2587, 2465, 8443, 8080, and 8445 for the setup wizard). The host
  publishes 25, 587, 465, 443 and 80 onto them.
* The Docker socket is never mounted into any container, and there is no root helper in the container (section 9).

This is a young project with one maintainer. The image has been run on a rootful Docker host the way a rootless host
would run it; it has not yet been proven on a real rootless host. Section 12 lists what is still open. If you want the
alternative with a dedicated account and systemd, see [install-systemd.md](install-systemd.md).

## 1. What you need

* A Linux host with **rootless Docker** (`dockerd-rootless`) and the Compose plugin (`docker compose`, version 2.24 or
  newer, for the optional `pyexchange.env`). Run `loginctl enable-linger <user>` so the daemon survives logout.
* A public IP address, a domain, and control of its DNS. The wizard lists the records to publish; the background is in
  [dns-and-deliverability.md](dns-and-deliverability.md). Outgoing connections to port 25 must be allowed by your
  provider, and the address needs a reverse DNS name (PTR) set at the provider.
* **Client source addresses must reach the container (section 3). Do this before the first `up`.**
* The one-time low-port setting (section 4).

## 2. The Docker files in this repository

| File | What |
|---|---|
| `Dockerfile` | multi-stage; base images pinned by digest; `uv sync --frozen --no-dev --no-editable` |
| `compose.yaml` | the server, plus the optional profiles `rspamd` and `backup` |
| `deployment/docker/healthcheck.py` | the image's `HEALTHCHECK` (SMTP greeting, or the setup port in setup mode) |
| `deployment/docker/litestream.yml` | Litestream's configuration for the `backup` profile |
| `scripts/docker_rehearsal.sh` | the real-container test described in section 12 |

## 3. Client addresses: the port driver (read this first)

A mail server must see the real address of every client. SPF and DMARC checks of inbound mail, greylisting, the
per-address SMTP limits and the sign-in limiter all key on it. **Rootless Docker's default port driver (RootlessKit's
`builtin`) rewrites every client to one internal address** (the container network's gateway). With it the limiter blocks
or admits everybody as one client, greylisting treats all senders as one, and SPF is evaluated against the wrong
address. Nothing fails loudly; it just stops working.

Two port setups keep the source address. Pick one and set it **before** `docker compose up`.

### 3a. slirp4netns network and port driver

Install `slirp4netns` (0.4.0 or newer) from your distribution, then tell the rootless daemon to use it for both the
network and the published ports. For the systemd user service, as the Docker user:

```
systemctl --user edit docker.service
```

```
[Service]
Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_NET=slirp4netns"
Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_PORT_DRIVER=slirp4netns"
```

Then `systemctl --user restart docker`. If you start `dockerd-rootless.sh` by hand, export the same two variables. The
slirp4netns port driver preserves the client address. It is slower than the default, because every byte crosses a
user-space TCP/IP stack, which a small mail server does not notice.

### 3b. pasta (needs a Docker and RootlessKit that support it)

`pasta` (from the `passt` package) is faster and has the same property. It needs a Docker release whose rootless daemon
accepts it (Docker 28 or newer, with a RootlessKit that supports `pasta`; check your release's rootless page):

```
[Service]
Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_NET=pasta"
Environment="DOCKERD_ROOTLESS_ROOTLESSKIT_PORT_DRIVER=implicit"
```

Restart the daemon as above. If it fails to start, your Docker or RootlessKit is too old for pasta: use 3a.

### 3c. Check it before you rely on it

1. Once the server runs, open **Admin > Health**. The check **Client addresses** warns when every recent SMTP and web
   connection came from one internal address. It says "not enough connections yet" until ten connections have been
   seen, so make a few from outside the host first.
2. A direct test, from another machine, against any published port. On the host:
   `docker run --rm -p 9999:9999 python:3.12-slim python -c "import socket;s=socket.socket();s.setsockopt(1,2,1);s.bind(('0.0.0.0',9999));s.listen();c,a=s.accept();print('client address:',a[0])"`
   and `nc <host> 9999` from the other machine. It must print that machine's address, not `10.0.2.2` or `172.x.0.1`.
3. The server's own log: SMTP lines and the web access log carry `ip=`; they must not all show the same private address.

**IPv6.** On the host tested (section 12) neither driver delivered IPv6 connections to the container: slirp4netns
publishes IPv4 only, and pasta accepted IPv6 connections that never reached the server, even with RootlessKit's
`--ipv6` and an IPv6 Compose network. Until your Docker release proves otherwise (connect over IPv6 and look at the
address, as above), leave the IPv6 address empty in the wizard and publish **no AAAA record** for the mail host:
mail servers and Apple's clients then use IPv4, which keeps the client address with both drivers. A systemd
install has no such limit.

## 4. The low ports: one sysctl, once

Rootless Docker cannot bind below port 1024. The host side of `25:2525` and the others needs, once, on the host (as
root):

```
echo 'net.ipv4.ip_unprivileged_port_start=25' | sudo tee /etc/sysctl.d/99-pyx-lowports.conf
sudo sysctl --system
```

This lets every unprivileged process on the host bind port 25 and up. On a single-purpose mail host that is the usual
trade. If you do not want it, put a TCP forwarder or a firewall redirect (from 25, 587, 465, 443 and 80 to high host
ports) in front and change the left-hand side of the `ports:` lines in `compose.yaml`. A redirect must keep the client
address too, so prefer the sysctl.

Open the host firewall for 25, 587, 465, 443 and 80, and for the setup port (8445) during the first run.

## 5. Install, step by step

The published image is `ghcr.io/pyexchangeserver/pyexchangeserver:<version>`, and its git tag is `v<version>`. Compose
reads the image name from `PYX_IMAGE`.

```
git clone https://github.com/pyexchangeserver/pyexchangeserver.git && cd pyexchangeserver
git checkout v0.1.4                                  # the tag that matches the image you use
echo 'PYX_IMAGE=ghcr.io/pyexchangeserver/pyexchangeserver:0.1.4' > .env
docker compose pull pyexchange
docker compose up -d
docker compose logs pyexchange                       # the first run prints the setup URL and the one-hour token
```

To build the image on the host instead, leave `PYX_IMAGE` unset (the default name is `pyexchangeserver:local`) and run
`docker compose up -d --build`. The build needs network access to fetch the pinned base images and the locked
dependencies.

The first start has no account, so it runs **only the setup wizard**, on the setup port, with a self-signed
certificate, and port 80 for ACME. The log shows:

```
FIRST-RUN SETUP
  Open:        https://172.18.0.2:8445/
  Token:       <64 characters>   (one hour; `pyexchange-admin setup-url` makes a new one)
  Certificate: SHA-256 AA:BB:...   (the browser will warn: compare it)
```

The address in the `Open:` line is the container's own. Use your **host's** name or address with the same port
(`https://<host>:8445/`; `compose.yaml` publishes 8445 to 8445).

Open the URL in a browser on your own computer, compare the fingerprint with the one the browser shows, enter the
token, and follow the steps: preflight, domain and host names, DNS (publish the records it lists, except MX), TLS
(Let's Encrypt over port 80), the first account (the admin, with two-step sign-in), optional components, finish.

* A token lasts an hour. For a new one: `docker compose exec pyexchange pyexchange-admin setup-url`.
* **Finish** marks setup complete and the process exits with status 0. The `restart: unless-stopped` policy in
  `compose.yaml` starts it again, now in normal mode. A settings Apply relies on the same restart-on-clean-exit
  (section 9), so do not change the policy to `on-failure`.
* After finish the setup port closes. Webmail and the admin panel are at `https://webmail.<domain>/` and `/admin`;
  Exchange ActiveSync, EWS and Autodiscover are on the same port 443, chosen by host name. Then publish the MX record
  last (the Dashboard's launch checklist says when).
* In webmail, open **Settings → App passwords** and [create a password for each device](operations.md#app-passwords)
  before adding your first account to a phone or Mac.

## 6. The volume

```
docker volume inspect pyx-data        # Mountpoint: under the Docker user's ~/.local/share/docker/volumes
```

Never edit it by hand, and never put the database on a network file system. Inside the container the files are owned by
uid 10001. On a rootless host that uid is mapped into your subordinate uid range, so on the host the files belong to a
high uid; that is normal. To look inside, use `docker compose exec pyexchange ...` or
`docker run --rm -v pyx-data:/data ...`.

A **bind mount** instead of the named volume works only if the directory is owned by the mapped uid. From the Docker
user: `docker run --rm -v "$PWD/data:/data" --user 0:0 --cap-add CHOWN alpine chown 10001:10001 /data`. The named volume
avoids that.

## 7. Backups of the one volume

The state is one SQLite database plus a few small files, so a backup is that volume.

**A consistent copy on demand** uses SQLite's online backup and then saves the key files. Run this from the
checkout. It prints the private directory under your home directory once both files are ready.

```
(
  set -e
  umask 077
  backup_dir=$(mktemp -d "$HOME/pyx-backup-$(date +%F)-XXXXXXXX")
  docker compose exec pyexchange python -I -c "import sqlite3; s=sqlite3.connect('file:/data/pyexchange.db?mode=ro', uri=True); d=sqlite3.connect('/data/.backup-copy.db'); s.backup(d); d.close()"
  docker compose cp pyexchange:/data/.backup-copy.db "$backup_dir/pyexchange.db"
  docker compose exec pyexchange rm /data/.backup-copy.db
  chmod 600 "$backup_dir/pyexchange.db"
  docker run --rm -v pyx-data:/data:ro alpine tar czf - -C /data dkim state > "$backup_dir/pyx-state.tgz"
  printf 'Backup saved in %s\n' "$backup_dir"
)
```

The copy is made on the volume itself, so the volume needs free space for one more database of the same size for the
few minutes it exists (`du -h` on `pyexchange.db` tells you how much). The container's `/tmp` is a small in-memory
filesystem and is no place for it. The database holds all mail and the tarball contains the DKIM, TLS and ACME private
keys. The commands above create private files without encrypting them. Use a home directory on encrypted storage
or replace `$HOME` with a directory on an encrypted volume, outside the checkout. Encrypt both files before moving
them off the host. Move any earlier `pyx-state-*.tgz` and `pyexchange-*.db` backups out of the checkout too.
A plain file copy of `pyexchange.db` while the server runs can lose recent writes in the `-wal` file. Use the lines
above, or stop the container first.

**Continuous, encrypted, off-host: Litestream** (the `backup` profile). Prepare these two files next to `compose.yaml`:

* `secrets/litestream.env`: `LITESTREAM_ACCESS_KEY_ID=`, `LITESTREAM_SECRET_ACCESS_KEY=`, `PYX_BACKUP_BUCKET=`,
  `PYX_BACKUP_ENDPOINT=https://...` (any S3-compatible service).
* `secrets/ssec.key`: the SSE-C encryption key, 32 random bytes written as base64 (44 characters):
  `head -c 32 /dev/urandom | base64 > secrets/ssec.key`. Do not shorten it: the key must decode to exactly 32 bytes,
  or Litestream refuses it and nothing is replicated. **Keep a copy elsewhere**: without it a restore fails.

If your provider needs a region name, add `PYX_BACKUP_REGION=` (for example `eu-central-1`) to `secrets/litestream.env`.

**Who reads the secrets.** Compose reads the `*.env` files as you; the containers run as uid 10001 and read the files
mounted into them (`ssec.key`, and in the `monitor` profile the `*.env` files too). So every file in `secrets/` stays
yours, gets the group 10001 and mode 0640, and so does the directory (mode 0750), once after you create or change a
file there:

```
# rootless Docker (section 6: the container's root is you, its 10001 a subordinate id of yours)
docker run --rm -v "$PWD/secrets:/s" alpine sh -c 'chown 0:10001 /s /s/* && chmod 750 /s && chmod 640 /s/*'
# rootful Docker
sudo chown "$USER":10001 secrets secrets/* && chmod 750 secrets && chmod 640 secrets/*
```

Do not make 10001 the owner of a `*.env` file: Compose could no longer read it, and `docker compose` stops with
"permission denied".

Several servers can share a bucket, each under its own prefix: copy `deployment/docker/litestream.yml` to
`secrets/litestream.yml`, change its `path:`, give it the group and mode of the other secrets, and mount it in a
`compose.override.yaml` next to `compose.yaml` (Compose reads that file by itself):

```
services:
  litestream:
    volumes:
      - ./secrets/litestream.yml:/etc/litestream.yml:ro
  monitor:            # the same file: its checks and restore drill must read the same replica
    volumes:
      - ./secrets/litestream.yml:/etc/litestream.yml:ro
```

Then run `docker compose --profile backup up -d`. Litestream mounts the *same* `pyx-data` volume, because it must read
the WAL, and keeps its bookkeeping in a hidden directory beside the database, so it adds no second volume. The DKIM keys
and certificates live outside the database. Run the on-demand backup above after any change to them (the first run,
a domain added, DKIM rotated).

**Restore** into a new volume. On an existing host, run `docker compose down` and preserve the old volume before
removing it with `docker volume rm pyx-data`. Set `backup_dir` to the directory printed by the backup. For an older
dated pair, use the original file names in the two `/in/` paths below.

```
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
  docker compose up -d
  docker compose exec pyexchange pyexchange-admin reset-sync --all
)
```

Or run `litestream restore` from the bucket into `/data/pyexchange.db`, with the same `chown`. The last command matters: a backup carries each mailbox's old sync epoch, the server does not notice a restore, and
without `reset-sync --all` devices would silently miss changes. Test a restore on a
scratch volume name before you need one.

Restoring a database can also restore revoked credentials. Review changes since the backup before
reopening access. Resetting an affected account's password revokes its [app passwords](operations.md#app-passwords).

A restore in direct TLS mode that brought no certificate (the database alone, or a move from an install behind a
proxy) needs one before the server can answer on 443. Once DNS points at the new machine, order it before
`docker compose up -d`:

```
docker compose run --rm --service-ports pyexchange pyexchange-admin tls-order
```

It answers Let's Encrypt on port 80 itself and writes `/data/state/tls/fullchain.pem` and `privkey.pem`, for the mail
and webmail hosts and the `autodiscover.` name of each mail domain whose DNS already leads here (the daily renewal adds
the others once theirs does).

## 8. Upgrade by image tag, and roll back

```
# 1. back up (section 7)
# 2. pick the new tag and pull it
sed -i 's|^PYX_IMAGE=.*|PYX_IMAGE=ghcr.io/pyexchangeserver/pyexchangeserver:0.1.4|' .env
docker compose pull pyexchange
# 3. switch (the container is recreated; the volume is not touched)
docker compose up -d
docker compose logs --tail 50 pyexchange; docker compose ps       # "healthy"
```

Keep `compose.yaml` and the image on the same release: `git fetch --tags && git checkout <tag>` in your clone. The
server updates its own database schema when it starts.

**Rollback:** set `PYX_IMAGE` back to the previous tag and run `docker compose up -d`. If the new version changed the
database schema, the older image may refuse the database or misread it. In that case restore the backup from step 1
(section 7) before starting the old tag, and run `docker compose exec pyexchange pyexchange-admin reset-sync --all` once it
is up. Keep the previous image (`docker image ls`) until you are sure.

## 9. What differs from a systemd install

* **No helper.** `pyx-admin-helper` is a root service on the host. The Docker socket is never mounted, so a container
  cannot restart or reconfigure containers. The panels that need the host (rspamd on and off, monitor and backup
  toggles, the journal viewer) say so and show the `docker compose` command to run by hand instead of a button.
* **Settings Apply restarts the server by itself.** Apply keeps the values in force as a revert snapshot, writes a
  marker (`/data/state/restart-marker.json`) and the process exits cleanly; the restart policy starts it again. The
  marker counts the start. When the listeners open, the change is confirmed ("the settings are in use"). If a start dies
  before its listeners are open (a bad value, a port taken), the **next** start puts the old settings back, starts with
  them, and the Settings page says the new ones did not work. If even that start dies, the page says `failed` and
  nothing more is changed: look at `docker compose logs pyexchange`. This needs a restart policy that restarts on a
  clean exit (`unless-stopped` or `always`). Under systemd, `Restart=always` works the same with
  `PYEXCHANGE_SELF_RESTART=1` and no helper.
* **Logs** are the container's: `docker compose logs --tail 200 pyexchange` (the panel's Logs page shows this command).
* **Health** has the extra check "Client addresses" (section 3c). The container's own `HEALTHCHECK` shows in `docker ps`.
* The ops timers of a systemd install (monitor, restore drill, DMARC digest) are one container here: the `monitor`
  profile (section 10) runs the same tools on the same schedule. The nightly config bundle does not exist under Docker:
  the state is the one volume (section 7), and the secrets are files you keep.
* The image sets `PYEXCHANGE_DEPLOYMENT=docker` and the paths and ports of section 2. Anything you add under
  `environment:` or in `pyexchange.env` (see `compose.yaml`) is an *env setting* and shows read-only in the admin panel.

## 10. Optional components

### rspamd (spam filtering): `docker compose --profile rspamd up -d`

This starts rspamd, Redis and a private resolver (unbound) on the compose network. Run the following **in your shell**
next to `compose.yaml` to generate one controller password and give it to both rspamd and the server.
Compose reads `$(openssl rand -hex 16)` in an environment file as a literal, predictable password. If you used
that text, remove the old rspamd settings from `.env` and `pyexchange.env` before running these commands.

```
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

Then run `docker compose --profile rspamd up -d`. Add `--force-recreate` when rotating an existing password so
the running controller picks up the new configuration.

**The one-volume design does not hold for this component.** It needs
three more volumes: `pyx-rspamd-conf` (generated configuration), `pyx-rspamd-data` (statistics) and `pyx-redis-data`
(Bayes and greylist state). All three are disposable: losing them loses what rspamd has learned and the greylist
memory, never mail. The subnet `172.31.53.0/24` is used for the resolver's fixed address; change it in `compose.yaml`
(and in the `options.inc` line of `rspamd-init`) if it collides with yours.

### Litestream: `--profile backup`

No volume beyond the one (section 7). Its credentials are files in `secrets/`, not a volume.

### Monitoring: `docker compose --profile monitor up -d`

One small container from the server's own image (no extra volume, no published port, no Docker socket) that runs the
ops tools of a systemd install on their schedule, in UTC: the checks every five minutes (the first three minutes after
the start), the DMARC digest on Mondays at 08:00, and, when backup is set up, the restore drill on Sundays at 04:30.
The checks and alerts are described in [operations.md](operations.md), section 7. In this container:

* **It checks** that the server answers a `220` on its SMTP port, EWS and ActiveSync, the SMTP banner, the certificate
  on 443, 25 and 587 and (when `PYEXCHANGE_DIRECT_WEB_HOST` is set) the web sign-in page, all on the server's public
  name `PYEXCHANGE_HELO_NAME`; the outbound queue, the blob store, the web two-step locks and the free space of the
  volume. The public checks use IPv4 only, since IPv6 does not reach the container on a rootless host (section 3); if
  yours passes it, add `PYX_OPS_IP_FAMILIES=v4 v6` to `pyexchange.env` and they run over both. With the `backup`
  profile's files present it also checks that Litestream is replicating and has a snapshot under a day and a half old,
  and that the weekly restore drill succeeded. With `PYEXCHANGE_RSPAMD_URL` set it checks that rspamd answers `pong` and
  Redis `PONG` over the compose network.
* **It reads one more file**, `secrets/monitor.env`:

  ```
  PYX_NTFY_URL=https://ntfy.example.org/a-topic-nobody-can-guess
  PYX_HEALTHCHECK_URL=https://hc-ping.example.org/your-uuid
  ```

  The first is where alerts go (an [ntfy](https://ntfy.sh) topic; anyone who knows it can read your alerts). The second is
  optional: the monitor requests it after every run in which all checks passed. Create a check for it at an
  outside dead-man service (Healthchecks or your own) with a period of 30 minutes and a grace of an hour, and connect its
  alerts to the same topic: if the host, its network or this container is down, nothing here can say so, but the missing
  pings can. Without `monitor.env` the checks still run and show in `docker compose logs monitor`; the DMARC digest is not
  sent without an ntfy address.
* **Who can read the secrets.** The container runs as uid 10001 and reads `secrets/monitor.env`, and, for the drill and
  the replication checks, `secrets/litestream.env` and `secrets/ssec.key`, itself: give every file in `secrets/` the
  group 10001 and mode 0640 as section 7 shows, after you add `monitor.env`.
* **The restore drill** restores the newest backup into `/data/.drill-tmp` on the volume (a copy of the database in size,
  deleted afterwards; not a tmpfs, because the host may have little memory), checks it and compares it with the live
  database. Under Docker it does not do the systemd drill's two other steps (the bundle and the keyless-read probe),
  because there is no bundle and no S3 client in the image.
* **Run one pass by hand**, sending and saving nothing:
  `docker compose run --rm monitor python -m pyxops.monitor --dry-run`. The scheduler's log, and a job's, is
  `docker compose logs monitor`. A monitor that missed its slots because the container was down runs each late job once
  when it starts; it does not repeat them.
* **Memory:** the container is limited to 384 MiB. A pass of the checks, or the deep blob check of the drill, needs about
  90 MiB on a small database (the deep check reads blobs in pieces, so it does not grow with the mail).

## 11. Hardening that is in place, and what to keep

* `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`, uid 10001 and a tmpfs `/tmp`. Do not add `privileged`, a
  bind mount of the source tree, or the Docker socket.
* The code is baked into the image and the runtime user cannot write it. Nothing on the host runs as root from a path the
  container can write, and the Docker socket is not mounted. Keep it that way: a root service that runs code the server
  can write turns any bug in the server into root on the host. A drill or a smoke test runs as
  `docker run --rm IMAGE ...`, never from a checkout.
* Keep the image current. Take a new release at least when the base images are bumped (the digests in the `Dockerfile`).

## 12. What was proven on a real rootless host

`scripts/docker_rehearsal.sh` builds the image and runs it on a **rootful** Docker the way the target runs it:
`--read-only`, `--user 10001:10001`, `--cap-drop ALL`, `--security-opt no-new-privileges`, one named volume, a tmpfs
`/tmp`, and loopback high ports only. It shows that setup mode starts and logs its token and fingerprint; that the token
page answers over HTTPS; that nothing is written outside `/data` and `/tmp`; that a restart keeps the state; and that the
process runs as uid 10001 and cannot write `/app`. With the rehearsal's test hooks (loopback, fake DNS, a fake ACME
process) it then drives the wizard to its end, sees the process exit 0 and, restarted, serve ActiveSync and webmail on
one port and take SMTP.

**On a real rootless host** (Ubuntu 26.04, Docker 29.9.3 rootless from Docker's packages, one vCPU and 1 GB of memory
with 2 GB of swap, a public IPv4 and IPv6 address), installed as this guide says:

* the client address reaches the container with both the slirp4netns driver (section 3a) and pasta (section 3b):
  a connection from another machine was logged with that machine's address, and so is every SMTP and web client;
* after the sysctl of section 4, the published ports 25, 80, 443, 465, 587 and 8445 bind;
* the image builds on the host in about 30 seconds; the wizard ran to its end with the host's real DNS check and a
  **real Let's Encrypt certificate** over port 80 for `mail.`, `webmail.` and `autodiscover.<domain>`;
* afterwards ActiveSync, Autodiscover, EWS and webmail answer on 443 by name, and SMTP on 25 and 587 offers
  STARTTLS with that certificate (verified by the client) and SMTPUTF8; a message with UTF-8 headers was delivered
  over port 25 and read back over EWS unchanged;
* the volume's files belong to the container's uid 10001 mapped into the user's subordinate range (110000 for a
  range starting at 100000), as section 6 says; the backup copy of section 7 moved the whole state into a new
  volume and the server started on it with its account and certificate;
* with `loginctl enable-linger`, a reboot of the host brings the daemon and the container back by themselves;
* an upgrade by rebuilding the image and `docker compose up -d` kept the database (the server checks and migrates
  its schema at start).

* the `rspamd` profile (rspamd scored and greylisted a message given over port 25) and the `backup` profile
  (Litestream wrote its snapshot and replicated to an S3-compatible bucket) run there, with a copy of a real
  database of about 60 MB, in about 520 MB of the host's memory with all five containers up.

**Not yet proven:** IPv6 to the container (see section 3: it did not work on that host); certificate renewal against
Let's Encrypt (it has run only against a fake ACME server; it is due 30 days before the certificate's end). Reports of
what works and what does not are welcome.
