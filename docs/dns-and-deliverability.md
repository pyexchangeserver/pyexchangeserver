# DNS and deliverability

DNS tells other servers where to deliver your mail, helps them recognize mail you send
and lets an iPhone or Mac find your account. The wizard and **Admin → Domains** give you
the exact records for your server. Use those values when you edit DNS.

**Already receiving mail elsewhere?** Keep the old service running. You can prepare most
records, check your certificate and test sending before you change where incoming mail goes.

[Check your provider](#1-before-you-start) · [Copy records](#2-the-records) ·
[Switch incoming mail](#3-publish-mx-last) · [Test a message](#5-testing-mail) ·
[Add a domain](#an-added-domain-examplenet) · [Launch checklist](#8-a-short-checklist)

## 1. Before you start

Ask the host of your server about three things. Some providers take days to approve port 25.

| Ask whether you can… | Why it matters |
|---|---|
| Receive TCP connections on port 25 | Other mail servers deliver here. Check the host and provider firewalls. |
| Connect out on TCP 25 | The server delivers directly by default. If blocked, arrange a relay and [configure a smarthost](configuration.md#sending-and-dkim). |
| Set reverse DNS (PTR) for each sending address | Many providers reject mail from an address without a matching name. |

Choose one mail host, such as `mail.example.org`. Use it for the MX target, the server's
greeting (HELO/EHLO) and reverse DNS. The wizard sets `PYEXCHANGE_HELO_NAME`. Changing
the machine name with `hostnamectl set-hostname mail.example.org` is optional.

If you're moving an existing domain, save the old records and lower the MX time to live
(TTL) to 300 seconds at least one old TTL before switching. Changing the address of an
**existing MX target** can move mail early. Give the new server a distinct host name if
the old service already uses `mail`.

## 2. The records

These examples use reserved names and addresses. Replace them with yours. Some DNS editors
append the domain for you. Enter `mail` for `mail.example.org` in that case, and use `@`
for the domain itself. Choose **DNS only** on hosts that offer an HTTP proxy.

### Primary domain, `example.org`

| Name | Type | Value |
|---|---|---|
| `mail.example.org` | A | `203.0.113.25` |
| `mail.example.org` | AAAA | `2001:db8::25` only after testing IPv6 |
| `webmail.example.org` | CNAME | `mail.example.org` |
| `autodiscover.example.org` | CNAME | `mail.example.org` |
| `example.org` | TXT | `v=spf1 a:mail.example.org -all` if this is your only sender |
| `mail._domainkey.example.org` | TXT | `v=DKIM1; k=rsa; p=<public key from setup>` |
| `_dmarc.example.org` | TXT | `v=DMARC1; p=none` for a new policy |
| `example.org` | CAA | `0 issue "letsencrypt.org"` if an existing CAA policy needs to allow Let's Encrypt |
| `example.org` | MX | `10 mail.example.org` **last** |

**Leave AAAA out** until you can reach the server over IPv6 and verify the source address.
[Start with IPv4 on rootless Docker](install-docker.md#3c-check-it-before-you-rely-on-it).
A broken IPv6 route can affect mail, account setup and certificate issuance.

For DKIM, `mail` is the default selector. If you choose another one, change the record name
to match. Copy the complete public value from the wizard, without adding quotes. A DNS
editor may split a long TXT value into parts. The server checks the joined value. Keep
the private key on the server and in your encrypted backups.

### Reverse DNS (PTR), at the provider

Set reverse DNS in the IP provider's panel or ask their support team. Your domain's DNS
editor usually can't change it. Both directions should match for each IP you use.

| Address at your host | PTR target | Forward lookup to check |
|---|---|---|
| `203.0.113.25` | `mail.example.org` | A returns `203.0.113.25` |
| `2001:db8::25` if used | `mail.example.org` | AAAA returns `2001:db8::25` |

If you have `dig`, try the following with your actual addresses. After a move, update both
the forward and reverse records.

```bash
dig +short mail.example.org A
dig +short -x 203.0.113.25
dig +short mail.example.org AAAA
dig +short -x 2001:db8::25
```

### An added domain, `example.net`

Add the domain in **Admin → Domains** first. It gets its own signing key and shares the
primary mail host. An alias on an already configured domain needs no extra DNS.

| Name | Type | Value |
|---|---|---|
| `example.net` | TXT | `v=spf1 a:mail.example.org -all` if this is your only sender |
| `mail._domainkey.example.net` | TXT | `v=DKIM1; k=rsa; p=<public key for example.net>` |
| `_dmarc.example.net` | TXT | `v=DMARC1; p=none` for a new policy |
| `autodiscover.example.net` | CNAME | `mail.example.org` |
| `example.net` | MX | `10 mail.example.org` **last** |

[Check the new Autodiscover name](#7-the-certificate-and-the-autodiscover-names) before
asking someone to add the account. Mail from `example.net` should carry `d=example.net`
in its DKIM signature.

### Replace, never append

- Keep **one SPF policy** per domain. Two `v=spf1` TXT records cause a permanent error.
  Merge all legitimate senders, including your old provider during a move, into that one
  policy. Leave unrelated TXT records alone.
- Keep one DMARC policy. Preserve an existing policy and reporting addresses when you move.
- Retire stale addresses. A CNAME must stand alone at its name. If another sender still
  uses the DKIM selector, choose a new selector so both signatures can verify.

## 3. Publish MX last

1. Check [the DNS results](#4-the-admin-panels-dns-check) for each record except MX.
   Verify any deliberate differences, such as extra authorized senders.
2. Create the mailboxes and aliases you want to receive mail at. Make sure webmail opens
   and [test the public SMTP port and outbound delivery](#5-testing-mail).
3. When you're ready to receive mail, replace the old MX set with `10 mail.example.org`,
   using your host. Verify it with `dig +short example.org MX` and **Admin → Domains**.
4. From an unrelated mail provider, [send an inbound probe](#test-incoming-delivery).
   Send a real message to your new mailbox too and reply to it.

Keep checking the old mailbox while cached DNS answers expire. If you need to switch back,
restore the previous MX records and collect mail that reached either server during the change.
Once delivery is stable, raise the TTL to an hour. Changing MX leaves old messages at your
previous provider, so plan separately for any history you want to keep.

## 4. The admin panel's DNS check

Choose a domain in **Admin → Domains**. Compare expected values, the domain's authoritative
name servers and public resolvers (1.1.1.1, 8.8.8.8 and 9.9.9.9). You can export the
expected records as a zone file.

| What you see | What to check |
|---|---|
| Authoritative answers are wrong | Check the DNS provider, record name, duplicated domain suffix and any proxy switch. |
| Authoritative answers are right but public answers differ | Allow the previous TTL to expire before making more edits. |
| DKIM differs | Check the selector and first difference shown. Copy the entire public value and run the signature check again. |
| The page recognizes an older format | Direct webmail A/AAAA records and equivalent `ip4:` or `ip6:` SPF entries can still pass. |

The signature check signs a sample locally and verifies it against the published key.

## 5. Testing mail

### Test the server before changing MX

The wizard's outbound check and the one in **Domains** try a public mail server on port 25
and read its greeting. To check the other direction, run this **from a different network**
after setup, using a machine that can connect out on port 25.

```bash
nc -vz mail.example.org 25
openssl s_client -starttls smtp -connect mail.example.org:25 \
  -servername mail.example.org -verify_hostname mail.example.org -verify_return_error </dev/null
```

A successful connection and verified certificate show the route to your new host works.
You can also use `nc -vz` on 80, 443, 465 and 587. A timeout suggests a firewall or provider
block. A refused connection often means nothing is listening.

In **Admin → Domains**, run an outbound test to an external mailbox you control. The page
tracks a fixed test message through the normal queue. Each admin can run five per hour.
Check the received message's original headers for **SPF, DKIM and DMARC pass**. If possible,
try both Gmail and Outlook.com and check Junk. A third-party deliverability checker can
help diagnose problems. Use a harmless sample because the service receives that message.

### Test incoming delivery

Open an inbound probe in **Admin → Domains**. It gives you a random address valid for one
message or 30 minutes. The server discards the content and displays the arrival time,
source IP, TLS use and authentication results.

**A normal sender follows the current MX.** If your old provider still receives mail,
wait to send the probe from another provider until the new MX is visible. To test earlier
with a mail tool that supports a specific destination, direct the probe to the new host
on port 25. A direct test checks that host. Repeat through an outside provider after the
switch to check public routing.

## 6. What receiving servers check

| Check | What a passing result tells you |
|---|---|
| SPF | The envelope sender's domain authorizes the sending IP. `a:mail.example.org` includes its A and AAAA addresses. `-all` excludes other sources. Add any relay before using it. |
| DKIM | The receiver verified your message signature with the public key at `<selector>._domainkey.<domain>`. To rotate a key, publish the new selector and verify it before switching in **Domains**. |
| DMARC | SPF or DKIM passed for a domain aligned with the visible From address. `p=none` requests no enforcement. The server routes incoming DMARC failures to Junk. |
| Reverse DNS and HELO | The address points to the server's greeting name and that name resolves back. [Inbound checks](operations.md#9-mail-front-door-hardening) reject forged local names and score other inconsistencies with rspamd. |
| TLS | STARTTLS on 25 can encrypt the connection using the mail host's certificate. |

### DMARC reports

To learn which systems send as your domain, create a receive-only mailbox with the
[admin command for your installation](operations.md#1-running-pyexchange-admin).

```bash
pyexchange-admin add-user dmarc-reports@example.org --no-login
```

Add `rua=` to your existing DMARC policy. For a domain starting with monitoring only,
the resulting record looks like this.

```text
_dmarc.example.org  TXT  v=DMARC1; p=none; rua=mailto:dmarc-reports@example.org
```

Allow a day or two for reports. Run `pyexchange-admin dmarc-report --days 7` to look for
failing sources or enable the [weekly digest](operations.md#7-monitoring-and-alerts).
Check legitimate senders and forwarders before tightening policy. After several weeks of
alignment, consider `p=quarantine` in stages (`pct=10`, then 50, then 100). Move to
`p=reject` only when you're comfortable that intended mail will still arrive.

## 7. The certificate and the autodiscover names

The certificate needs to cover the mail host, webmail and `autodiscover.<domain>` for
**each** domain. This lets [Apple devices find your account](getting-started.md#2-get-your-sign-in-details).

With Let's Encrypt, the wizard orders the first certificate. The server compares names
every 15 minutes. It adds an Autodiscover name once its addresses match the mail host,
and drops it when you remove a domain. After adding a domain, allow a full check interval
for the certificate update. If you still get a warning, verify the CNAME and port 80.

If you run a [reverse proxy](operations.md#8-the-web-ui-behind-a-proxy-or-on-its-own), cover
those names on the proxy. Configure `PYEXCHANGE_TLS_CERT` and `PYEXCHANGE_TLS_KEY` for SMTP.

## 8. A short checklist

- [ ] Confirm inbound port 25. Check outbound 25 or arrange a relay for sending.
- [ ] Check the mail name, forward and reverse addresses, and all DNS records except MX.
- [ ] Check HTTPS, inbound SMTP reachability and a message sent to an outside account.
- [ ] Verify the recipient sees SPF, DKIM and DMARC pass.
- [ ] Publish MX, confirm the public answer and send an inbound probe and a real message.
- [ ] [Connect your devices](getting-started.md#2-get-your-sign-in-details) and [set up backups](operations.md#4-backups).
- [ ] If you collect DMARC reports, review them before changing policy.
