# Security

pyexchangeserver holds mail, calendars and passwords, and listens on the internet. Reports of weaknesses
are welcome.

## Reporting a vulnerability

Use GitHub's private reporting: **Security > Report a vulnerability** on
https://github.com/pyexchangeserver/pyexchangeserver. Please do not open a public issue for a security
problem. Say what an attacker needs (network position, an account or none), what they can do, and how to
reproduce it; a test in the style of `tests/security/` is the most useful form.

You will get an answer within a week. A confirmed problem is fixed on `main` first and released as a
patch version; the advisory credits you unless you ask otherwise.

## Supported versions

The latest release. The project is young: there are no long-term branches.

## What is in place

The repository's `tests/security/` holds one file per weakness found by review, each asserting the secure
behaviour, plus the controls that must keep working. Among what they cover: argon2 password hashes and a
password policy; per-address limits on sign-in failures (SMTP, web, EAS, EWS); two-step sign-in for the web
UI with a wrong-code lockout; a fetch-metadata and Origin gate, a strict Content Security Policy and
sandboxed frames for mail bodies; attachment downloads served as `application/octet-stream` unless their
type is a listed document or media type; size and depth limits on every parser (WBXML, XML, MIME, iCalendar,
TNEF); SPF, DKIM, DMARC and ARC on inbound mail; a systemd sandbox for the server and a separate root helper
with a small fixed command set; a read-only, capability-free container.

## Known behaviours you should know about

**Device sign-in.** Accounts with two-step sign-in require [app passwords](docs/operations.md#app-passwords)
for ActiveSync, EWS, Autodiscover and SMTP. Each grants full protocol access to the account. Revoking
one stops future access with that credential. Resetting two-step allows the account password on devices
again until the next enrollment. Use authenticated submission on 587 or 465. The inbound SMTP listener
accepts AUTH only if explicitly enabled and protected with STARTTLS.

**Capture files** may contain message bodies, addresses and device information even with credential
redaction. Use test accounts, keep transcripts private and inspect them before sharing. Rotate any
credentials used with older versions of the standalone capture stub if the files were shared.

**Out-of-Office replies** to incoming Internet mail require an SPF or DKIM pass aligned with the
From domain. The server applies the domain's DMARC alignment policy, using relaxed alignment when
there is no record. The server suppresses these replies if inbound authentication is disabled
or the DMARC check encounters an error. It sends at most one reply per address per Out-of-Office
period.

Room mailboxes book themselves only for their own organization, as Exchange's resource mailboxes do by
default: an invitation that arrives from outside on port 25 stays in the Room's Inbox for a person to
answer.
