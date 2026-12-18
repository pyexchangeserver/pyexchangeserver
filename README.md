# pyexchangeserver

A self-hosted mail, calendar and contacts server that speaks Microsoft Exchange's protocols, so the apps that
come with an iPhone, an iPad and a Mac (Mail, Calendar, Contacts, Reminders and Notes) work with it as they do
with Exchange: push mail, meeting invitations, shared free/busy, the address book, tasks and notes, all in sync.

* **Exchange ActiveSync 16.1** for iOS and iPadOS, **Exchange Web Services** and **Autodiscover** for macOS;
* **SMTP**: receiving on port 25 with SPF, DKIM, DMARC and ARC checks, greylisting and optional rspamd; sending
  with DKIM signatures per domain; authenticated submission on 587 and 465;
* a **web UI** (mail, calendar, contacts, reminders, notes) and an **admin panel** with two-step sign-in;
* **send later**: schedule a message from the web or with an Outlook-style deferred-send time, up to a year ahead
  (see [docs/send-later.md](docs/send-later.md));
* several mail domains and aliases, inbox rules (edited in webmail Settings > Rules or in Outlook, one shared
  set), forwarding and redirect with SRS and ARC, with safeguards (password to enable a sending rule, notice mail,
  an admin switch for outside forwarding, rate caps), Out-of-Office;
* a first-run setup wizard, Let's Encrypt certificates, backups with Litestream.

It is written in Python, keeps everything in one SQLite database, and runs as one process.

## Status

Young, with one maintainer, and in daily use on a small installation. The target is Apple's built-in clients:
nothing else is promised. Outlook for Mac is not supported (it needs a Microsoft 365 activation before it will
talk to any server), and there is no IMAP or POP3. See [docs/protocol-coverage.md](docs/protocol-coverage.md)
for what is implemented and what is not.

## Install

The recommended way is the published container image on **rootless Docker** with one volume:

```bash
git clone https://github.com/pyexchangeserver/pyexchangeserver && cd pyexchangeserver
echo "PYX_IMAGE=ghcr.io/pyexchangeserver/pyexchangeserver:0.1.5" > .env
docker compose pull && docker compose up -d
docker compose logs pyexchange          # the setup URL and a one-hour token
```

Read [docs/install-docker.md](docs/install-docker.md) **before** the first start: a mail server must see each
client's real address, and rootless Docker hides it unless its port driver is set up. A systemd install is the
alternative: [docs/install-systemd.md](docs/install-systemd.md). Then publish the DNS records the wizard lists
([docs/dns-and-deliverability.md](docs/dns-and-deliverability.md)), MX last.

**Connecting a device after setup or an upgrade.** If you use two-step sign-in, open webmail and
go to **Settings → App passwords**. Generate one password for each iPhone, Mac or SMTP client.
Use it with your existing address in the device's account settings. Your regular password still
signs you in to webmail. See [device sign-in and revocation](docs/operations.md#app-passwords).

## Documentation

| | |
|---|---|
| [install-docker.md](docs/install-docker.md), [install-systemd.md](docs/install-systemd.md) | installing |
| [dns-and-deliverability.md](docs/dns-and-deliverability.md) | DNS records, reverse DNS, getting mail delivered |
| [operations.md](docs/operations.md) | the admin panel, backups, upgrades, monitoring, the command line |
| [configuration.md](docs/configuration.md) | every setting |
| [architecture.md](docs/architecture.md) | how the server is built |
| [protocol-coverage.md](docs/protocol-coverage.md) | what each protocol and client gets |
| [testing.md](docs/testing.md) | the tests, the coverage figure, the Interop suites |
| [protocol-specs.md](docs/protocol-specs.md) | the Microsoft specifications it is written against |

## Tests

About 27 000 tests (27 212 for this release) in three layers: unit and integration tests by area; Microsoft's own **Interop protocol test
suites**, run against a live server on Windows runners, which are the acceptance gate for protocol behaviour;
and the traffic of a real iPhone and a real Mac, recorded, stripped of anything personal and replayed against
a fresh server. Every EAS and EWS response a test produces is also validated against Microsoft's schemas.

Line coverage of the server's code is **96.0 %** on the release commit, measured with the whole suite:

```bash
uv sync
scripts/test_in_image.sh     # the whole suite with coverage, on the shipped Python, in Docker (about three hours on two cores)
```

[docs/testing.md](docs/testing.md) gives the figure per layer and says exactly what is measured.

## Contributing and security

Contributions are welcome: [CONTRIBUTING.md](CONTRIBUTING.md). Report vulnerabilities privately:
[SECURITY.md](SECURITY.md). Third-party software and data: [THIRD_PARTY.md](THIRD_PARTY.md).

## Licence

MIT: [LICENSE](LICENSE).
