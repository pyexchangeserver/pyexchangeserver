# DNS and deliverability

What to publish in DNS, what to set at your hosting provider, and what other mail servers check before they accept
mail from yours. The setup wizard and the admin panel's Domains page show the same records for your real names and
addresses, and check them live. This page explains them.

The examples use the primary domain `example.org`, an added domain `example.net`, and the documentation addresses
`203.0.113.25` and `2001:db8::25`. Replace them with yours.

## 1. Before you start

Your hosting provider must allow:

* inbound TCP port 25 (many clouds block it by default);
* outbound TCP port 25 (also often blocked; mail goes out directly to the recipient's server, unless you configure a
  smarthost);
* setting a reverse DNS (PTR) name for your IP address.

If port 25 is blocked, ask the provider to unblock it first. Approval can take days. The setup wizard's preflight and
the admin panel's Domains page both try an outbound port-25 connection to a large public provider and tell you if it
fails. Inbound is up to you to test from outside the server's network. Start a listener on the server (as root,
`nc -l 25`; stop the mail server first, or use another port) and from another machine run `nc -vz mail.example.org 25`.
Repeat for 80, 443, 465 and 587.

Choose the mail host name now. The default is `mail.<domain>`. It is at once the name in the MX record, the name the
server gives in its greeting (HELO/EHLO), and the name the reverse DNS of your address must return. Set the system host
name to match if you like (`hostnamectl set-hostname mail.example.org`); the server uses the configured mail host
name for HELO (`PYEXCHANGE_HELO_NAME`, which the wizard sets), not the machine's.

## 2. The records

The server's address is published in one place: the mail host. Every other name points at it, so moving the server later
means changing two records at the mail host and the reverse DNS, nothing else.

### Primary domain, `example.org`

| Name | Type | Value |
|---|---|---|
| `mail.example.org` | A | `203.0.113.25` |
| `mail.example.org` | AAAA | `2001:db8::25` (only if IPv6 reaches the server: not on rootless Docker today, see install-docker.md section 3) |
| `webmail.example.org` | CNAME | `mail.example.org` |
| `example.org` | TXT | `v=spf1 a:mail.example.org -all` |
| `mail._domainkey.example.org` | TXT | `v=DKIM1; k=rsa; p=<the public key the wizard shows>` |
| `_dmarc.example.org` | TXT | `v=DMARC1; p=none` |
| `autodiscover.example.org` | CNAME | `mail.example.org` |
| `example.org` | CAA | `0 issue "letsencrypt.org"` (optional: only if the domain has CAA records at all) |
| `example.org` | MX | `10 mail.example.org` (**publish last**) |

The DKIM selector is `mail` by default; you can choose another in the wizard, and the record name changes with it. The
value of `p=` is long. Paste it whole, without quotes. Some DNS hosts split long TXT values themselves; the admin
panel's check tells you if what it finds differs from what it expects, and where the first difference is.

### Reverse DNS (PTR), at the provider

| Name | Type | Value |
|---|---|---|
| `25.113.0.203.in-addr.arpa` | PTR | `mail.example.org` |
| `5.2.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.0.8.b.d.0.1.0.0.2.ip6.arpa` | PTR | `mail.example.org` |

The PTR is not part of your domain's DNS zone. It belongs to whoever owns the IP address, and you set it in your hosting
provider's panel (or by asking them). Set it for both addresses if you publish an AAAA record. Big providers reject or
down-rank mail from a server whose address does not name it back.

### An added domain, `example.net`

An added domain needs no address records of its own. It uses the primary's mail host:

| Name | Type | Value |
|---|---|---|
| `example.net` | TXT | `v=spf1 a:mail.example.org -all` |
| `mail._domainkey.example.net` | TXT | `v=DKIM1; k=rsa; p=<that domain's public key>` |
| `_dmarc.example.net` | TXT | `v=DMARC1; p=none` |
| `autodiscover.example.net` | CNAME | `mail.example.org` |
| `example.net` | MX | `10 mail.example.org` (**publish last**) |

Each domain has its own DKIM key, made when you add the domain in the admin panel, so the signature carries
`d=example.net` for mail from that domain and DMARC aligns. Aliases (several addresses on one mailbox, including on
different domains) need nothing beyond the domain's own records.

### Replace, never append

If the name already has records, replace them. Two SPF TXT records at one name are a permanent error for the receiver
(RFC 7208), and an old A record on `mail` or `autodiscover` sends mail clients to the wrong machine.

## 3. Publish MX last

MX decides where the world delivers your mail. Publishing it moves your incoming mail, so do it only when everything else
is right:

1. every record above except MX shows `ok` in the Domains page;
2. the inbound test (section 5) arrives;
3. the outbound test (section 5) is delivered and passes SPF, DKIM and DMARC at a receiver.

Then publish MX. If the domain had mail somewhere else, remove the old MX in the same change. A short TTL (300
seconds) on the MX record gives you a quick way back; raise it to an hour once you are sure.

## 4. The admin panel's DNS check

**Admin > Domains** shows a live matrix: for each expected record, what the public resolvers (1.1.1.1, 8.8.8.8, 9.9.9.9)
and the zone's own name servers return, with a plain-words diagnosis when they differ or the record is missing. It also
recognises a few common DNS hosts and tells you their quirks (for example, to turn off Cloudflare's proxy on the mail
host's A record). You can export the expected records as a zone file. A record written in the older form (A and AAAA
records at the webmail name, `ip4:` / `ip6:` in SPF) still passes, with a note.

The checker compares what it finds with what the server would send. It can also sign a probe message with the domain's
private key and verify it against the published text, which catches a mangled DKIM value.

## 5. Testing mail

* **Inbound probe.** In the Domains page, open a probe for the domain: an address `probe-<random>@<domain>` that is valid
  for 30 minutes and takes one message. Send it a mail from any other provider. The page shows when it arrived, from
  which address, whether over TLS, and the SPF, DKIM and DMARC results the server computed. The message itself is
  discarded; nothing is stored or readable.
* **Outbound test.** Type an address; the server queues one fixed message from the domain, exactly as a client's mail
  goes, and the page follows it to delivered or failed. At most five tests an hour per admin.
* **Port-25 preflight.** Connects to a large public mail server on port 25 and reads its greeting, to tell you whether
  your provider lets mail out.

For a deliverability score from outside, send a message from your account to a third-party checker such as
mail-tester.com (an external service; the server has no part in it) and read its report. A score of 9 or 10 out of 10 is
a good sign. Also send to a Gmail and an Outlook.com address, open "Show original" (or the message headers), and look for
`SPF: PASS`, `DKIM: PASS` and `DMARC: PASS`.

## 6. What receiving servers check

* **SPF.** The receiver looks up the TXT record of the envelope sender's domain and checks that your sending address is
  allowed. `a:mail.example.org` allows the addresses of the mail host's A and AAAA records. `-all` says everything else
  is not allowed. If you add a smarthost or another sender, add it to the SPF record first.
* **DKIM.** Your server signs every outgoing message with the key of the domain in the From header. The receiver fetches
  the public key from `<selector>._domainkey.<domain>` and checks the signature. A domain with no published key fails.
  Rotating a key is a staged change in the Domains page (publish the new record, then switch).
* **DMARC.** A message passes when SPF or DKIM passes **and** the domain it passes for matches the visible From domain
  (alignment). The record `v=DMARC1; p=none` asks receivers to report but not to act. Your own server applies DMARC to
  mail it receives too, and routes failures to Junk rather than rejecting them.
* **Reverse DNS and HELO.** The receiver connects back from your IP address. The PTR should name your mail host, the
  mail host's A record should return the same address, and the HELO name your server gives should be that same name. The
  server refuses mail from a client that claims to be this server, but only scores other HELO and reverse-name problems
  (with rspamd), as RFC 5321 requires.
* **TLS.** Your server offers STARTTLS on port 25 with the certificate for the mail host.

### DMARC reports

To receive the daily aggregate reports that big providers send, create a mailbox nobody can sign in to and add
`rua=` to the DMARC record:

```
pyexchange-admin add-user dmarc-reports@example.org --no-login
```

```
_dmarc.example.org  TXT  v=DMARC1; p=none; rua=mailto:dmarc-reports@example.org
```

Reports start arriving about a day after the record is live. Read them with
`pyexchange-admin dmarc-report --days 7` (it flags sources that fail DMARC while using your domain). A weekly digest
(`pyx-dmarc-digest.timer`) is part of the systemd install. Keep `p=none` until you have weeks of reports in which every
legitimate source is aligned. Then move to `p=quarantine` in steps (`pct=10`, then 50, then 100), and to `p=reject` only
after a further quiet period.

## 7. The certificate and the autodiscover names

Clients find the server from an address and password through `autodiscover.<domain>`, so the TLS certificate must cover
that name. The certificate the wizard obtains from Let's Encrypt covers the mail host, the webmail host and
`autodiscover.<domain>` of the primary domain. When you add a domain, the server adds that domain's
`autodiscover.<domain>` to the certificate and orders a new one, but only once that name's DNS leads to this server
(it checks the CNAME's addresses against the mail host's). It compares the names every 15 minutes, and drops an
autodiscover name when its domain is removed. So publish the `autodiscover` CNAME of an added domain before expecting
its clients to connect, and give the first renewal a quarter of an hour.

If you run your own reverse proxy for 443 instead, your proxy's certificate must cover those names, and port 25's
STARTTLS needs a certificate configured separately (`PYEXCHANGE_TLS_CERT` and `PYEXCHANGE_TLS_KEY`).

## 8. A short checklist

1. Port 25 open in both directions; PTR set; mail host name chosen.
2. Records in section 2 published, except MX. All `ok` in Domains.
3. Inbound probe arrives with SPF, DKIM and DMARC sensible; outbound test delivered.
4. Publish MX. Check it turns `ok`.
5. Send to Gmail and Outlook.com; confirm SPF, DKIM and DMARC pass.
6. Optionally add `rua=` and watch the reports for a few weeks before tightening anything.
