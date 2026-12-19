# Security

## Reporting a vulnerability

[Report a vulnerability privately on GitHub](https://github.com/pyexchangeserver/pyexchangeserver/security/advisories/new).
You can also choose **Security → Report a vulnerability** on the repository. Please keep the
details out of public issues.

Tell us which version you tested, what access you needed, what happened and how to
reproduce it with fictional accounts. A small test like those in [the security
suite](tests/security/) helps. Remove credentials, message content and device identifiers.

Expect a reply within a week. Confirmed problems are fixed on `main` first and released
in a patch. The advisory will credit you unless you ask to remain anonymous.

## Supported versions

Only the latest release receives security fixes. Check the [release notes](CHANGELOG.md)
for actions you need to take, then follow the [upgrade guide](docs/operations.md#6-upgrading-and-rolling-back).

## Protect your account

- **Use a separate [app password](docs/operations.md#app-passwords) for each device.**
  With two-step sign-in enabled, ActiveSync, EWS, Autodiscover and SMTP require one.
  Each password grants full protocol access to the account. A label helps you recognise
  the device. It doesn't restrict where the password can be used.
- **Lost a device?** Revoke its app password to block future requests and sign out its
  browser under **Settings → Signed-in browsers**. Data already downloaded can remain
  on the device. Changing your webmail password revokes all app passwords.
- **Lost an authenticator?** Use a recovery code if you have one. After a two-step reset,
  devices can use your account password again until you enrol. Follow the
  [recovery steps](docs/operations.md#recovery) promptly.
- **Keep captures private.** A file with credentials removed can still contain messages,
  addresses and device information. Use test accounts. If you shared captures made with
  older versions of the standalone recording tool, rotate the credentials you used.

## When you run the server

**Keep a recoverable backup.** Store the encryption key separately. A restore may bring
back old passwords, sessions or revoked credentials. Review them before you reopen access.
See [backup and restore](docs/operations.md#4-backups).

**Check that the server sees real client addresses.** Sign-in rate limits depend on them.
Follow the [rootless Docker instructions](docs/install-docker.md) or check the trusted
proxy settings in [Operations](docs/operations.md#8-the-web-ui-behind-a-proxy-or-on-its-own).

**Use authenticated submission on 587 or 465.** Inbound SMTP accepts AUTH only when
explicitly enabled and protected with STARTTLS.

**Know when the server answers for you.** Out-of-office replies to internet mail require
an SPF or DKIM pass aligned with the From domain. The server uses the domain's DMARC
alignment policy, falling back to relaxed alignment if there's no record. It suppresses
replies when inbound authentication is disabled or DMARC checks encounter an error, and
sends at most one reply per address per out-of-office period.

Room mailboxes automatically book meetings only for their own organisation. An invitation
arriving from outside on port 25 waits in the room's Inbox for someone to answer.

## What the security tests cover

The [security tests](tests/security/) check both the protection and the legitimate uses
that should still work. Examples include Argon2 password hashes, password policy, per-address
sign-in limits, wrong-code lockout, Origin and Fetch Metadata checks, a strict Content Security
Policy and isolated mail frames. Attachments default to `application/octet-stream` unless a
document or media type is explicitly allowed.

Other checks cover parser limits for WBXML, XML, MIME, iCalendar and TNEF, inbound SPF, DKIM,
DMARC and ARC, the systemd sandbox, the limited set of commands available to the privileged
helper and the read-only container with Linux capabilities dropped.
