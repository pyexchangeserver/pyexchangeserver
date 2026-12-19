# pyexchangeserver

**One Exchange account for Mail, Calendar, Contacts, Reminders and Notes on your iPhone,
iPad and Mac. You run the server.**

I wanted to accept a meeting on my phone, open my Mac and see the right time, even after
the organiser moved it. I also wanted to set up my own address once on each device and
keep using the apps that came with it.

IMAP solved the mail part. Getting the rest to work together is why I wrote
pyexchangeserver from scratch. It started on a small VM for my own mail. Today you can
run it for yourself, your family or a small team.

[Try it locally](#try-it-locally) · [Set up your server and devices](docs/getting-started.md) ·
[Check client support](docs/protocol-coverage.md) · [Release notes](CHANGELOG.md)

![Webmail home with the five apps and shortcuts to write a message, create an event or add a contact](docs/images/webmail.png)

## What you get

- **On your devices** you get push mail, meeting invitations, free/busy lookups, contacts,
  tasks and notes. The iPhone and iPad use Exchange ActiveSync 16.1. The Mac uses Exchange
  Web Services. Autodiscover helps them find your server.
- **In a browser** you can use all five apps, [schedule a message](docs/send-later.md),
  set an out-of-office reply or [file incoming mail automatically](docs/rules-editor.md).
- **On your server** one Python process and a SQLite database handle multiple domains,
  aliases, SMTP delivery and authenticated submission. The web admin panel takes care of
  users, DNS checks and the mail queue. The setup wizard can arrange certificates through
  Let's Encrypt.

This is a young project with one maintainer. Apple's built-in apps are the clients I use
and test. There's no IMAP or POP3 service, and Outlook for Mac is unsupported. If other
people rely on your mail, [check the limits](docs/protocol-coverage.md) and try their
actual devices before moving your domain.

## Try it locally

The screenshot shows the web interface in this source tree. The published 0.1.5 image
has the earlier layout.

You can explore webmail without a domain or a public server. With Python 3.12 or later,
[uv](https://docs.astral.sh/uv/) and Git installed, run

```bash
git clone https://github.com/pyexchangeserver/pyexchangeserver.git
cd pyexchangeserver
uv run python scripts/web_dev_instance.py
```

Open [local webmail](http://127.0.0.1:18444/signin) on the same computer. Use the
`bob@example.invalid` password printed in your terminal. Open a message, try a reply and
check the local mail sink the script prints. Outgoing messages stay on your machine.
Press Ctrl+C to stop. This demo uses disposable accounts, sample data and plain HTTP
on loopback. Keep it local. To try a particular branch, check it out before starting
the script.

## Install

[Start with a test mailbox](docs/getting-started.md) or go straight to
[rootless Docker](docs/install-docker.md) or [systemd](docs/install-systemd.md).
**Leave your current MX record in place** while you check port 25, client IP addresses,
DNS and backups. The [mail delivery guide](docs/dns-and-deliverability.md) walks through
the switch.

**Upgrading to 0.1.5?** If you use two-step sign-in, create an
[app password for each device](docs/operations.md#app-passwords) in webmail. Your usual
password and code still get you into the browser.

## Documentation

| I want to… | Read |
|---|---|
| Add a phone, check invitations or find a setting | [Getting started](docs/getting-started.md) |
| Reach other mail servers and stay out of junk | [DNS and delivery](docs/dns-and-deliverability.md) |
| Add users, back up, restore or upgrade | [Operations](docs/operations.md) · [Configuration](docs/configuration.md) |
| Follow a message through the server | [Architecture](docs/architecture.md) · [Design decisions](docs/decisions.md) |
| Check a client or protocol detail | [Coverage and limits](docs/protocol-coverage.md) · [Microsoft specifications](docs/protocol-specs.md) |

## Tests

A meeting invitation is a good example of why the tests go beyond individual requests.
A phone might accept an invitation, sync the event and later receive a change to just one
occurrence. The sequence matters.

The suite includes ordinary unit and integration tests, replays of sanitised traffic from
a real iPhone and Mac, and selected Microsoft Interop protocol tests on Windows. See
[how we test](docs/testing.md) for commands, what the recordings cover and how coverage
is measured.

## Contributing and security

[Report a bug or contribute a fix](CONTRIBUTING.md). Please
[report security problems privately](SECURITY.md) and keep real mail and device recordings
out of public issues.

## Licence

[MIT](LICENSE) · [Third-party software and data](THIRD_PARTY.md)
