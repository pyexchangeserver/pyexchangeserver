<a id="inbox-rules-editor-webmail-and-the-sending-rule-safeguards"></a>

# Organize incoming mail with rules

You can file receipts in a folder, pass enquiries to a colleague or acknowledge a
request while your laptop is closed. The server runs your rules as mail arrives.
Changing a rule affects new arrivals. It leaves the mail you already have in place.

<a id="what-it-is"></a>

## Where to start

| If you want to… | Open… |
| --- | --- |
| Sort your mail or forward messages from this account | **Mail → Inbox rules** in the sidebar, or **Mail settings → Rules** (`/mail/settings/rules`) |
| Tell the server which other accounts forward mail *into* this inbox | **Settings → App settings → Forwarded mail** (`/settings/forwarding`) |
| See who sends mail automatically or limit forwarding for a domain you host | **Admin → Forwarding** (`/admin/forwarding`) |

On a phone, **Show mailboxes** beside search opens the Mail sidebar.

### File receipts from a supplier

Suppose the supplier sends both receipts and order updates. You want to put receipts
and invoices in your **Receipts** folder and keep delivery updates in the Inbox.

1. Create **Receipts** in Mail if you don't already have that folder.
2. Open **Inbox rules → New rule**. Name it “File supplier receipts” and leave
   **Rule is on** checked.
3. Choose **Messages that meet all the conditions below**. Put
   `billing@example.org` in **From contains**. In **Subject contains**, put
   `receipt` on one line and `invoice` on the next.
4. Under **Move to folder**, choose **Receipts**. If you want other rules to
   leave those messages alone, check **Stop processing more rules**.
5. Choose **Save rule**. Check the next receipt and the next delivery update to
   make sure each went where you intended.

Every filled box must match. Within a box, **any one line** is enough. You can
also match **Body contains** or **Sent to (To) contains**. These are text matches,
so a sender match alone doesn't prove who sent a message. To apply a rule to every
arrival, choose **All messages** and leave the condition boxes empty.

Use **Copy to folder** to keep the original where it arrived. You can also mark
messages as read. **Delete** moves a message to Deleted Items and stops further
processing. Leave **Move to folder** empty if you choose it.

### Check the order

Rules run from top to bottom. Use **Up** and **Down** to move one, or **Turn off**
to pause it without losing the settings. If a message goes to the wrong folder,
look for an earlier rule that deletes the message or stops processing.

Order also affects privacy. For example, a rule that stops payroll mail can keep it
away from a broad forwarding rule below it. Moving the forwarding rule above that
stop changes which mail can leave your account. Webmail asks you to confirm the
change even though you didn't edit a destination.

## Send a message automatically

Start with a narrow condition and a test message. Open **Forward, redirect or reply
automatically** in the rule editor, then choose the action that fits the recipient.

| Action | What the recipient gets |
| --- | --- |
| **Forward to** | A new message from your primary address with the original inline. Replies normally come to you. |
| **Forward as an attachment to** | A new message from you with the original message attached as a file. |
| **Redirect to** | The original message with its original sender. Replies normally go to that sender. Some receiving servers refuse redirected mail. |
| **Reply with a template** | A reply to the sender using the subject and body of a draft you choose. |

Forwards and redirects take **one address per line**. Use a bare address such as
`orders@example.org`. Leave out display names, angle brackets, quotes and commas.
You can't forward to your own primary address or an alias of this account.

For a reply, first save a draft in your mailbox. Webmail copies the subject and body
when you save the rule. Editing or deleting the draft later leaves that copy alone.
To change the reply, save a revised draft, then select it in the rule and save again.
A matching sender can receive several replies. For an absence, consider Mail's
auto-reply settings instead.

### Why webmail asks for your password

A rule can send private messages to someone else. When you create, enable or change
an active rule that sends mail, enter your **account password** and, if enabled,
your **two-step code**. Confirm each such change separately. Adding a destination
or changing a forwarding method can require confirmation even on a disabled rule.

With two-step enabled, Exchange Web Services (EWS) clients sign in with an
[app password](operations.md#app-passwords). If a change there would activate or
change automatic sending, that rule waits for you in webmail. A client can report
success while showing the rule as disabled.

1. Open **Inbox rules** and find **Waiting for your confirmation**.
2. Check the conditions, destinations and order. If you recognize the change, enter
   your password and code, then choose **Confirm and turn on**.
3. If you didn't request it, leave it off or delete it. Check for other unfamiliar
   rules, review signed-in browsers and app passwords, and change your account
   password if someone else may have access.

The server delivers a notice to your Inbox when an active sending rule is added,
changed or enabled, or one needs confirmation. It includes the rule, destinations,
time, client, source address and how to undo the change. The administrators get one too.
Notices bypass inbox rules, automatic replies and outbound relay.

<a id="safeguards-owner-decision-outside-forwarding-allowed-for-everyone-with-safeguards"></a>

## Manage forwarding for a domain

**Admin → Forwarding** lists sending rules, including disabled rules and those
waiting for confirmation. You can see the account, action, destinations, state and
date. The page doesn't display message bodies.

When someone adds, changes or enables a sending rule, or one waits for confirmation, every
admin gets a [notice](operations.md#notices) that names the account, the rule and its
destinations. If you've set up alerts, on [Docker](install-docker.md#alerts-on-your-phone) or
[systemd](operations.md#get-notified-even-if-the-server-stops), your phone tells you what
happened without naming the account.

Outside forwarding starts enabled. In **Forwarding to outside addresses**, choose
**Block outside forwarding** for the sending mailbox's domain to keep forwards and redirects
within the server. Choose **Allow outside forwarding** to restore outside forwarding.

- A local destination must resolve to a user or alias on this server. A domain you
  host with an unassigned address or catch-all is insufficient.
- The server refuses new outside destinations and checks existing rules at delivery.
  Allowed local recipients can still get their copies.
- A template reply goes to the incoming sender. The domain switch applies to
  explicitly addressed forwarding and redirection.
- Redirection needs both `PYEXCHANGE_SRS_SECRET` and `PYEXCHANGE_SRS_DOMAIN`.
  See [sender checks and forwarding](configuration.md#sender-checks-and-forwarding).

### Why a message might stay here

| Check | What happens |
| --- | --- |
| Junk and spam | A delivery to Junk, a previous rule moving the message to Junk, or an `X-Spam-Status: Yes` result prevents automatic sending. |
| Back-and-forth mail | The engine guards against automatic messages, sending to yourself and reflecting mail back to its source. |
| Addresses in a rule | Up to 5 distinct destinations across that rule's forwarding and redirect actions. |
| Addresses in a mailbox | Up to 20 rule-and-address pairs, including disabled rules. The same address in two rules counts twice. |
| Outside sends | Up to 100 outside recipients per mailbox in a rolling hour. A send that would exceed the cap skips its outside recipients. Local recipients remain eligible. The owner gets a notice at most once per hour. |
| Editor limits | Up to 100 rules, a name up to 100 characters and up to 10 values of 200 characters each in a condition box. |

A mailbox that already exceeds a destination cap can still remove or disable rules
and reduce its lists. A legacy client can resubmit an unchanged rule. Adding new
destinations while over the cap is refused.

<a id="not-done"></a>

## Rules created by other clients

Webmail and clients using EWS share the same server rules. If a rule uses a
condition or action the editor can't preserve, webmail lists it and directs you to
the original program for editing. You can still move it, disable it or delete it.
A sending rule that can't be edited here may also need the original client to enable it.

The engine doesn't implement exceptions or conditions based on importance, size,
date or categories. A rule with non-empty exceptions is inactive. Webmail preserves
existing Outlook category actions unless you choose to remove them. It doesn't offer
a category picker or permanent deletion.

An EWS client can name its own reply-template item. That item's lifecycle belongs
to the client. The private snapshot described above applies to drafts selected in
webmail. For accounts without two-step, EWS authenticates with the account password.

## Implementation and checks

### Shared write path

[The editor](../src/pyexchangeserver/rules/editor.py) builds a `RuleSpec` from
the form. It uses the same [XML conversion](../src/pyexchangeserver/rules/lowering.py)
as [EWS UpdateInboxRules](../src/pyexchangeserver/ews/operations/updateinboxrules.py).
The stored AQS predicate, `conditions_xml` and `actions_json` match the equivalent EWS
request. `spec_of()` offers editing only when it can reproduce the stored predicate
and actions exactly. `priority` controls delivery order. `rules.engine.template_ref`
makes the reply-template ID without coupling the web app to EWS.

[The web write path](../src/pyexchangeserver/web/apps/mail/rules_model.py) checks new
destination and action pairs. It then compares [sending rules](../src/pyexchangeserver/rules/changes.py)
before and after the change in a savepoint. A changed action, condition, stop flag
or loss of a preceding stop or delete rule can trigger re-authentication.
`SignIn.guarded_check` applies the sign-in limiter. Without the required credentials,
the change rolls back. EWS applies the same [destination checks](../src/pyexchangeserver/rules/safeguards.py)
and returns `InvalidValue` or `UnsupportedRule` for refusals. A two-step rule
resubmitted unchanged while awaiting confirmation stays off without another notice.

Forward and template replies use the mailbox owner's primary address. Redirect
preserves the original message and DKIM signature, rewrites the envelope sender
with SRS and adds an ARC seal when DKIM signing is configured and inbound authentication
stamped the message.
The server doesn't add its own DKIM signature to the
original. Rule sends use the existing durable `composing` queue.

### Data model

Migration `e5a1c7d3b9f2` adds `mail_domain.allow_outside_forwarding` (default true),
`inbox_rule.sending_since`, `inbox_rule.awaiting_confirmation` (default false) and
`ix_outbound_mailbox_created` on `outbound_message (mailbox_id, created_at)`. The
hourly count reads the recorded sends. Private template copies are associated Inbox
items of class `IPM.Note.Rules.ReplyTemplate.Microsoft`. Replacing the template or
deleting the rule removes the copy.

<a id="threat-list"></a>

### What the tests protect

The reference numbers correspond to the original rule-editor threat review.

| Concern | Checks and test files |
| --- | --- |
| Stolen session or missing second factor (T1, T2, T21, T22) | [Web tests](../tests/web/mail/test_rules_web.py) cover per-request proof, direct enable attempts, destinations on disabled rules and reordering. [Editor tests](../tests/rules/test_rules_editor.py) cover EWS confirmation and changes to preceding rules. |
| Notices and attribution (T3, T4, T25, T26) | [Notice tests](../tests/web/admin/test_notices.py) cover bypassing delivery hooks and stripping control and Unicode format characters. EWS tests check the signed-in principal during impersonation. [Push tests](../tests/adminops/test_pushhook.py) cover fixed, anonymous alerts. |
| Domain policy and visibility (T5, T15, T18, T19) | [Forwarding panel tests](../tests/web/admin/test_forwarding_panel.py) cover admin access, escaping, state and audit. Delivery rechecks domain policy. Limit logs use mailbox IDs and counts. |
| Abuse, loops and limits (T6–T9, T23, T24, T27) | [Safeguard tests](../tests/rules/test_rules_safeguards.py) cover spam, own aliases, caps and legacy rules. Address checks enforce single addresses, international domain normalization and length limits, rejecting IP literals and numeric final labels. [Migration tests](../tests/store/test_migrations.py) cover the hourly index. |
| Mailbox and request boundaries (T10–T14, T17) | The web and editor tests cover mailbox-scoped rule, folder and template IDs, CSRF, bounded input and refusing edits that would change an unsupported rule. |
| Durable submission and sender identity (T16, T20) | The existing rule engine and pending-send tests cover sender selection and the recorded send path. |
| Module boundaries (T28) | [Web import tests](../tests/web/test_import_rules.py) and the editor tests keep the shared modules independent of EWS. |
