# Changelog

All notable changes to this project are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/) (before 1.0, a minor version may change behaviour).

## [Unreleased]

## [0.1.1]

* Webmail: the first open after a quiet period is no longer slow. On a small host the server's memory sits in swap
  after hours idle and the first `/mail` took 1.4 s to 5 s against 0.1 s warm (measured: about 1.4 s median on a
  1 vCPU, 350 MiB simulation with an 8,500-message Inbox, 0.27 s with this change). A small task in the web
  application now reads and renders the Inbox page for the users with a live session, at most three, once soon
  after start and then every `PYEXCHANGE_WEB_WARM_INTERVAL` seconds (default 60; `0` turns it off), and throws
  the result away. It writes nothing, does not count as the session being used, and waits while the web's
  database threads are busy. About 0.1 s of one CPU a minute. See `docs/decisions.md` (PD-11).
* Inbound DKIM and ARC: a key lookup that fails temporarily is `dkim=temperror` / `arc=temperror`, never
  `fail`. SERVFAIL (or REFUSED from every server) used to read as "no key" and a `DnsTimeoutError` from the
  lookup as a failed signature; both are now temporary (a DKIM lookup is retried once, as a timeout always
  was) and DMARC reports `temperror` for an aligned signature that could not be checked. A key that does not
  exist (NXDOMAIN, or no TXT record) is still `fail`. A trusted sealer's ARC override still needs a
  validated chain. Tested against a real name server in the test process (`tests/support/fake_dns.py`).
  The same for a DMARC policy lookup: SERVFAIL (or REFUSED from every server) used to read as "no DMARC
  record" (`dmarc=none`, Inbox); it is now `dmarc=temperror`, filed as a timeout is (Inbox for a single From
  domain, Junk for several). NXDOMAIN or no TXT record is still "no record".
* Trusted forwarders: under Settings -> Forwarded mail a user lists the Outlook.com or Gmail accounts they
  forward their own mail from. Mail from such an account that is in Junk only because the original sender's
  DMARC failed in forwarding goes to that user's Inbox instead, when SPF for the envelope sender passed and
  the provider's own `Authentication-Results` say `dmarc=pass`. rspamd's Junk verdict still applies. New
  setting `PYEXCHANGE_FORWARDER_PROVIDERS` adds domains (a Google Workspace domain, say); new table
  `trusted_forwarder` (migration `d7a3c9e1f5b8`). See `docs/decisions.md` (PD-8).
* Morocco 2026 and other years no annual rule can say: Africa/Casablanca has three changes of its offset in
  2026 (Ramadan, then +00 for good from 20 September), which the EWS time zone definition and the iCalendar
  `VTIMEZONE` said wrongly for the last three months of the year (one hour off). They now say the year's changes
  exactly (`AbsoluteDateTransition` between one-period groups in EWS, `RDATE` onsets in iCalendar). The EAS blob and the 2007
  `MeetingTimeZone` hold one rule by protocol and keep the year's first two changes. Every other zone is
  unchanged. See `docs/decisions.md` (PD-10).
* Outbound mail to a server that takes few recipients per transaction (Microsoft 365 answers `452 4.5.3 Too
  many recipients` after the first) reaches all of them in one attempt: the relay sends the message again on the
  same connection to the recipients that got the 452 (RFC 5321 section 4.5.3.1.10), while each round delivers
  to somebody. Before, they arrived one per queue retry, an hour or more later. See `docs/architecture.md`.
## [0.1.0]

The first public release.

* Exchange ActiveSync 16.1 for iOS: mail, calendar, contacts, tasks (Reminders) and notes, push (Ping),
  search, the global address list, meeting requests and responses.
* Exchange Web Services for macOS Mail, Calendar, Contacts, Reminders and Notes, with streaming
  notifications, Autodiscover and free/busy.
* SMTP: inbound on port 25 with SPF, DKIM, DMARC and ARC, greylisting and optional rspamd; submission on
  587 and 465; DKIM signing per domain; forwarding with SRS; inbox rules and Out-of-Office.
* A web UI (mail, calendar, contacts, reminders, notes) and an admin panel with two-step sign-in.
* A first-run setup wizard, direct TLS with Let's Encrypt (`pyexchange-admin tls-order` orders the
  certificate of a restore or a move), and installs with rootless Docker or systemd.
* A `monitor` profile for Docker installs: the checks with ntfy alerts and a dead-man ping, the weekly restore
  drill and the DMARC digest, in one small container from the server's image.
* SMTPUTF8 (RFC 6531) and internationalised headers (RFC 6532): the SMTP listeners offer `SMTPUTF8`,
  accounts and aliases may have non-ASCII addresses (domains are stored as A-labels), messages with raw UTF-8
  headers are stored, shown and DKIM-signed as received, and the relay sends `SMTPUTF8` where the next hop
  offers it or fails the recipients with a `5.6.7` bounce where it does not.
* Send later: the web mail compose panel can schedule a message for a time up to a year ahead (a *Scheduled*
  view lists, cancels and edits them), and an EWS client's deferred-send time (`PidTagDeferredSendTime`) is
  honoured, in the Outbox, through the same queue. A scheduled message is checked again when it is sent
  (account, sender address, domain, limits). See `docs/send-later.md`.
