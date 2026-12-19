# Installing with systemd (alternative)

Choose this route if you want a dedicated Linux account and a service you can manage with
`systemctl`. The admin panel can ask a small root service to restart the server, show logs
and turn backups or spam filtering on and off. For a container install, follow the
[Docker guide](install-docker.md).

**Setting up a new server?** [Check the host](#2-what-you-need), [run the installer](#3-install)
and [finish setup](#4-the-first-run-wizard). Keep your current mail provider active until
you've tested delivery. If you've lost a server, follow [disaster recovery](operations.md#54-disaster-recovery-the-machine-is-gone)
before you create any accounts.

[Backups](#6-the-ops-tooling) · [Upgrades](#7-upgrading-and-rolling-back) ·
[Admin commands](#8-running-pyexchange-admin) · [Troubleshooting](#9-if-something-goes-wrong)

## 1. The layout

The installer creates these locations. When you move or back up the server, take care of
both the mailbox data and the files under `/etc/pyexchangeserver`.

| What you'll find | Default location |
|---|---|
| Root-owned code and virtual environment | `/opt/pyexchangeserver` |
| Database, setup state, ACME account and certificates | `/var/lib/pyexchange` |
| `pyexchange.env`, `ops.env`, DKIM keys and backup credentials | `/etc/pyexchangeserver` |
| Local database copies made before upgrades | `/var/backups/pyexchangeserver` |
| Server unit | `/etc/systemd/system/pyexchangeserver.service` |
| Maintenance tools and commands | `/usr/local/lib/pyx-ops` and `/usr/local/sbin` |
| Admin helper socket | `/run/pyx-admin-helper.sock` |

The tools live separately so you can roll back even if the checkout breaks. For custom
paths or unit names, see [the supported variables](../deployment/ops/lib.sh) and set them
in `/etc/pyexchangeserver/ops.env` as shell assignments. Keep the service units in sync.

## 2. What you need

- Debian or Ubuntu with systemd, root access, Git, curl and a public IP address. These
  are the distributions the project tests.
- **`/usr/bin/python3 --version` must report 3.11 or later** for the helper and maintenance
  tools. The installer uses `uv` to fetch Python 3.12 or newer for the mail server and
  install its locked dependencies. Allow network access for this step.
- A domain you control. [Confirm port 25 and reverse DNS](dns-and-deliverability.md#1-before-you-start)
  with your provider. Allow TCP 25, 465 and 587 for mail. For Let's Encrypt, the server
  also needs 80 and 443. Allow TCP 8445 from your computer during setup.
- Docker only if you want rspamd. You can skip spam filtering in the wizard and add it later.

## 3. Install

Choose a release tag and review what the installer would do before making changes.

```bash
git clone https://github.com/pyexchangeserver/pyexchangeserver.git
cd pyexchangeserver
git checkout v0.1.6
sudo deployment/install-server.sh --dry-run
```

When the paths look right, run the installer. Keep its output private.

```bash
sudo deployment/install-server.sh
```

Look for the **setup URL, one-hour token and certificate fingerprint** at the end. Use
that token even if you see another in the journal. The installer replaced the earlier one.

### What changed on the host?

- The installer finds `uv` or installs it in `/usr/local/bin`. Use `--uv-bin FILE` to
  supply a binary yourself. A Git source installs the current commit, while a plain source
  directory is copied. It runs `uv sync --frozen --no-dev` in the target.
- The service runs as `pyexchange`, a dedicated account without a login. Only its state and
  DKIM directories are writable in the installed layout. Its only capability,
  `CAP_NET_BIND_SERVICE`, lets it open low ports.
- The first run writes `pyexchange.env` with the database URL, state and DKIM paths, setup
  port and mail ports. The wizard stores its other settings in the database.
- The installer sets up maintenance tools with `deployment/ops/install.sh --no-credentials-yet`
  and enables the server and helper socket. Backup and monitor jobs wait for you to enable them.

You can rerun the installer to refresh units. It keeps your environment file, database and
keys. Use [the upgrade commands](#7-upgrading-and-rolling-back) to change an installed Git
checkout. Other options include `--source DIR` for a different source, `--no-start` to
leave services disabled on a new host and `--destdir DIR` to inspect staged files.

## 4. The first-run wizard

1. Open the printed URL on your computer. Compare the self-signed certificate's fingerprint
   with the one in the terminal. **Stop if they differ.** Enter the token once. If it
   expired, [request a new one](#8-running-pyexchange-admin).
2. Review the clock, disk, memory, Docker, public addresses and outbound port 25 checks.
   Choose your mail domain and host names. The wizard creates the DKIM signing key.
3. Publish the [DNS records](dns-and-deliverability.md#2-the-records) the wizard shows.
   **Wait on MX.** That record moves incoming mail.
4. [Choose who handles HTTPS](#tls-lets-encrypt-or-your-own-proxy). For a dedicated host,
   Let's Encrypt is the simplest option.
5. Create your first account. It's the administrator. Set up two-step sign-in and store
   the recovery codes somewhere you can reach without this mailbox.
6. Choose optional services now or later. Select **Finish**. The server exits successfully
   and `Restart=always` starts it again with your settings. Close the 8445 firewall rule.

The wizard saves your progress. It runs only with `PYEXCHANGE_SETUP_PORT` set, setup
unfinished and either an empty user list or an existing setup-in-progress marker.
Once you finish, an ordinary restart won't reopen setup.

### Check the result

Run `sudo systemctl is-active pyexchangeserver`. When it reports `active`, sign in at
`https://webmail.example.org/admin` using your own domain. Follow the dashboard checklist
to [test delivery and publish MX](dns-and-deliverability.md#3-publish-mx-last).
Then open **Settings → Sign-in and security → App passwords** in webmail and
[connect your iPhone or Mac](getting-started.md#2-get-your-sign-in-details).

### TLS: Let's Encrypt or your own proxy

- **Let's Encrypt.** The server answers HTTP-01 on port 80 and serves HTTPS on 443 for
  mail, webmail and Autodiscover. Leave 80 reachable. Renewal starts with 30 days remaining
  and retries six hours after a failure. Watch the journal around the first renewal.
  So far the renewal tests use a simulated certificate authority.
- **Your proxy.** Let it own 443. Bind the server's two backends to loopback or a private
  address and restrict access to the proxy. Configure trusted proxy addresses. Set
  `PYEXCHANGE_TLS_CERT` and `PYEXCHANGE_TLS_KEY` for SMTP. With that pair the proxy
  also connects to the backends over HTTPS. [Check the routing and headers](operations.md#8-the-web-ui-behind-a-proxy-or-on-its-own).

## 5. The admin helper

If the panel offers a command where you expected a button, check the socket first.

```bash
sudo systemctl status pyx-admin-helper.socket
sudo journalctl -u pyx-admin-helper --since -1h
```

The helper starts on demand and exits after two idle minutes. An inactive **service** is
normal. To restore the socket, run `sudo systemctl enable --now pyx-admin-helper.socket`.

The [helper](operations.md#3-the-root-helper-systemd-only) checks the socket permissions
(0660), caller UID and arguments. It accepts a fixed set of actions and logs calls without
their values. You can still run the server and use other admin features without it.

## 6. The ops tooling

**Protect the first mailbox before you depend on it.** For continuous backups, download a
Litestream 0.5.x binary, verify its checksum and install it from the project checkout.
Replace the example path with the executable you checked.

```bash
sudo deployment/ops/install.sh --no-credentials-yet --litestream-bin /path/to/litestream
```

Enter your S3 settings in **Admin → Backups** or the wizard. Save the encryption key
somewhere off the host when it's displayed. You need it for every restore. Then
[check replication and run a restore drill](operations.md#setting-it-up).

| Enable when ready | What it does |
|---|---|
| `litestream.service` | Replicates the SQLite database to S3 continuously. |
| `pyx-config-backup.timer` | Saves configuration and secrets nightly at 03:15. |
| `pyx-restore-drill.timer` | Restores and checks a private copy Sundays at 04:30. |
| `pyx-monitor.timer` | Starts health checks three minutes after boot, then every five minutes. |
| `pyx-dmarc-digest.timer` | Summarizes [DMARC reports](dns-and-deliverability.md#dmarc-reports) Mondays at 08:00. |

The tools use their own environment with hash-checked dependencies. After changes under
`deployment/ops/` rerun `sudo deployment/ops/install.sh` from the updated source. Include
`--no-credentials-yet` if you haven't configured all the credentials. If you edited
`litestream.yml`, the new version is saved alongside it as `litestream.yml.new`.

## 7. Upgrading and rolling back

[Take a backup](operations.md#4-backups) and read the [release notes](../CHANGELOG.md).
Use your target version in both commands that name a tag. Preview first.

```bash
sudo git -C /opt/pyexchangeserver fetch --tags
sudo pyx-deploy --dry-run v0.1.6
```

Run `sudo pyx-deploy v0.1.6` locally or start a separate unit over SSH so the work can
continue if you disconnect.

```bash
sudo systemd-run --unit=pyx-deploy-$(date +%s) --collect --setenv=HOME=/root \
    /usr/local/sbin/pyx-deploy v0.1.6
sudo journalctl -u 'pyx-deploy-*' -n 60 --no-pager
sudo cat /var/lib/pyx-deploy/last_deploy.json
```

The deploy checks the tree, makes a verified database copy, migrates, restarts and tests
the service. On a failed deployment it tries to restore the previous code. Look for `ok`,
`rolled-back` or `rollback-failed` in the record. For a manual rollback, review
`sudo pyx-rollback --dry-run` before `sudo pyx-rollback`. **The database keeps its current
contents and schema.** Check [compatibility and recovery steps](operations.md#6-upgrading-and-rolling-back)
before changing data.

## 8. Running `pyexchange-admin`

Use the service account and its environment so commands reach the right database.
This Bash function lasts for the current shell.

```bash
pyexchange_admin() {
  sudo runuser -u pyexchange -- bash -c '
    set -a
    . /etc/pyexchangeserver/pyexchange.env || exit 1
    set +a
    exec /opt/pyexchangeserver/.venv/bin/pyexchange-admin "$@"
  ' pyexchange-admin "$@"
}
pyexchange_admin --help
```

Try `pyexchange_admin setup-url` for a new token or `pyexchange_admin list-admins` for
account recovery. See the [command list](operations.md#10-the-pyexchange-admin-commands).

## 9. If something goes wrong

| Symptom | First check |
|---|---|
| No setup URL or server won't start | Run `sudo systemctl status pyexchangeserver` and `sudo journalctl -u pyexchangeserver -n 50`. An existing setup may already be complete. |
| Mail ports are wrong after an older install | Check `pyexchange.env` for `PYEXCHANGE_SMTP_PORT=25`, `PYEXCHANGE_MSA_SUBMISSION_PORT=587` and `PYEXCHANGE_MSA_SMTPS_PORT=465`. Without them you get 8025, 1587 and 1465. Restart after edits. |
| A setting broke startup | Allow 60 seconds for the helper to revert it. If needed, use `pyexchange_admin settings-revert` and `sudo systemctl restart pyexchangeserver`. Environment overrides need a file edit. |
| A deploy still says `in-progress` | Check for a running deploy. If none exists, compare `sudo git -C /opt/pyexchangeserver log -1` with `previous_sha` in the record. [Review rollback steps](operations.md#6-upgrading-and-rolling-back). |

For device sign-in, delayed mail and alerts, see [troubleshooting](operations.md#13-troubleshooting).
