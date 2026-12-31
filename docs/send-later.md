<a id="send-later-timed-sending"></a>

# Send mail later

Finish a proposal on Friday night and have it go out on Monday morning. Once the server
accepts the schedule, you can close the browser and turn off your laptop. The server keeps
the message in your Outbox until it’s time to send it.

<a id="behaviour"></a>

## Schedule a message

1. In **Mail**, write your message. Check **From**, recipients and attachments.
2. Choose **Send later** beside **Send** in the lower toolbar. On a phone, look for
   the calendar with a small clock.
3. Choose a date and time. Read the time zone shown in the dialog before you select
   **Schedule**. To change that zone, open **Settings → Date and time** in webmail.
4. Open **Mailboxes → Scheduled** in the Mail sidebar to check the recipients and time.
   On a phone, tap **Show mailboxes** beside search first.

The server normally starts sending within about a minute of the chosen time. The receiving
mail system decides when the message arrives. If the server is offline, it will pick up
overdue messages when it resumes processing outgoing mail.

### Change, cancel or send now

Open **Scheduled** (`/mail/scheduled`) in the account that scheduled the message.

| You want to | What to do |
| --- | --- |
| Change the text, recipients or time | Choose **Edit**. This cancels the original schedule and opens the draft. Choose **Send later** again to give it a new time. |
| Keep the message for another day | Choose **Cancel sending**. You'll find the message in **Drafts**. |
| Send it now | Choose **Edit**, review the draft and choose **Send**. |
| Clear a failure from the list | Read the reason first, then choose **Dismiss**. Dismissing an old failure leaves any newer schedule alone. |

**Editing cancels the original send immediately.** If you close the editor without
scheduling again, the message stays in Drafts. If the send has already gone through,
webmail tells you it’s too late to cancel. Check Sent Items before sending another copy.

**If the connection drops while you schedule,** choose **Schedule** again. The message is
scheduled once, for the time you chose last. If you have changed the text since, webmail
tells you that an earlier version is scheduled. **Cancel sending** then puts what you
have written in its place, as a draft.

### Times and limits

| Setting | What it means for you |
| --- | --- |
| Time zone | Webmail reads the time in your account’s zone and saves the instant in UTC. Changing the display zone later leaves the send instant alone. |
| Clock changes | If a local time occurs twice, webmail uses the first occurrence. A time in a spring daylight-saving gap moves forward by the length of the gap. Check **Scheduled** if you're sending overnight. |
| Scheduling window | Up to 365 days ahead. To allow for a slow clock, the server accepts a time up to two minutes ago and sends at the next opportunity. |
| Space per account | Up to 50 scheduled messages totalling 50 MiB. Sending or cancelling a message frees its space. |
| Sending limits | The recipient limit applies when scheduling and again when sending. The hourly account limit applies when sending. |

## If a message hasn’t gone out

Start with **Scheduled**. It shows pending messages in time order and recent failures
from the last seven days, newest failure first. A message waiting here can also appear in
the Outbox of an Exchange client.

- **It’s still scheduled.** Check the displayed zone and time. An account at its hourly
  limit retries every five minutes for up to a day. If several accounts are overdue,
  check that the server and its outbound relay are running.
- **It says “Could not be sent”.** Read the reason. The server checks that the account
  is active and still owns the From address, including aliases, and that the domain is
  still hosted here. Look in Drafts, fix the problem and schedule again. Re-enabling
  an account alone won't restart a failed send.
- **It’s missing.** Check Sent Items and Drafts. Moving the item out of the Outbox or
  deleting it in another client ends its schedule. A failure older than a week may also
  have dropped off the list.

If you run the server, the admin queue distinguishes scheduled messages from ordinary
outgoing mail. It shows queue metadata and errors. Only the mailbox owner can use webmail
to inspect or change a schedule. If you see an unexpected send, cancel it and review
the account’s [sessions and app passwords](operations.md#app-passwords).

<a id="left-out-documented-in-docsprotocol-coveragemd"></a>

## Which clients can schedule mail?

Webmail and Exchange Web Services (EWS) use the same queue. An EWS client can hold a
message by setting `PidTagDeferredSendTime` (0x3FEF, UTC `PtypTime` / `SystemTime`) to a
future instant and submitting it with `SendItem`, or with a sending `MessageDisposition`
on `CreateItem` or `UpdateItem`. This follows [MS-OXOMSG] §2.2.1.51. A delegate who tries
to defer mail for another mailbox gets `ErrorSendAsDenied`. Ordinary Outbox read permissions
still apply.

An owner's EWS `UpdateItem` with `SaveOnly` updates the held content. Changing the
deferred time moves the schedule. Clearing it on save returns the item to Drafts.
Submitting it for immediate sending instead ends the hold and sends it.

ActiveSync `SendMail` has no deferred-send field. Outlook recall, delay-delivery rules and
relative delay properties (0x3FEB and 0x3FEC) are outside this implementation. See
[protocol coverage](protocol-coverage.md) for details.

## How the server keeps a schedule

### Data model

A schedule has two parts in the same store as Drafts. The relay looks for due schedules
before it handles ordinary queued mail, normally every 15 seconds.

| Record | What it holds |
| --- | --- |
| Outbox item | An `IPM.Note` with `tag:0x3fef` set to the due time and a random `pyx:hold-token`. |
| `outbound_message` row | `state = 'scheduled'`, owner `mailbox_id`, UTC `next_attempt_at` and an `attempts` counter. `envelope_from` is for display and `envelope_to` starts empty. |
| `compose_spec.scheduled` | Item ID, UTC `due`, user ID (`by`), size in bytes, token (`tok`) and content digest (`dg`). EWS can suppress a Sent copy with `copy: false` or choose a folder in the same mailbox with `fid`. |

The normal relay selects `queued` rows, so a held message cannot enter that path early.
Scheduling needs no schema migration. A rollback to code without scheduled sends leaves
the items in the Outbox until a version that understands the rows runs again. Check
overdue schedules before resuming service after a rollback.

### Release (the send)

1. **Claim a due row.** A conditional update requires `state = 'scheduled'` and
   `next_attempt_at <= now`. It increments `attempts` and moves the next attempt ten
   minutes ahead. A worker proceeds only if it updated one row. If it dies, another can
   take over after the lease expires. Repeated failures are limited to five attempts.
2. **Check and prepare.** The server reloads the owner and message, checks the token,
   digest, identity, domain, recipients and header limits, then prepares the message
   outside the write transaction. It uses the normal large-message slot, sets the
   `Date` header to send time and finishes webmail’s plain-text and HTML parts.
   Losing the chosen identity stops the send.
3. **Commit once.** The worker rechecks the row's state and claim number, item change
   number, account, identity, recipient and hourly limits. A concurrent edit can cause
   another pass. A single transaction submits the message, files any Sent copy,
   removes the Outbox item and marks the schedule `sent`. This records submission to
   the mail system. Remote delivery may still be pending.
4. **Resolve concurrent changes.** SQLite serializes the writers. If cancellation wins,
   it removes the row and returns the message to Drafts without the deferred time.
   If submission wins, cancellation reports that the message has already gone out.
   A refusal marks the row `failed` with a reason in `last_error` and normally returns
   the item to Drafts. A missing item can simply end the hold.

<a id="trust-boundaries-and-the-threat-list"></a>

### What the tests protect

The reference numbers below correspond to the original scheduling threat review.

| Concern | Safeguards and regression coverage |
| --- | --- |
| Account, sender and limits (T1–T5) | Disabled and deleted accounts, removed aliases, unhosted domains, recipient and hourly limits, message count and size. See the core account, identity, domain, cap and limit tests. |
| Mailbox boundaries (T6, T19, T24) | Session mailbox checks, refusal of delegate holds and foreign copy folders, plus token and digest checks. EWS blocks cross-mailbox writes to held items. The core and EWS tests include `test_h1_*` and `test_l3_*`. |
| Time handling (T7, T8, T15, T23, T25) | UTC conversion, date range and overflow checks, send-time Date headers and reconciliation of owner edits. See `test_time_*`, `test_window_*`, `test_l2_*` and `test_l4_*`. |
| Restarts and competing edits (T9, T10, T12, T17) | Lease takeover, stale compose tabs, repeated Schedule requests, cancellation during preparation and atomic submission. See the core crash, double-release and cancellation tests and web compose tests. |
| Access and privacy (T11, T13, T16, T18, T26) | Owner-visible schedules, Origin and CSRF checks, admin metadata only and generic unexpected-error text. See web queue and CSRF tests and core `test_l5_*`. |
| Loops (T14) | Release uses the ordinary submission path, including its existing rules and automatic reply handling. |
| Stale item references (T20–T22) | Moving or deleting an Outbox item ends its hold. Token checks protect reused IDs. Dismissing a failure can't cancel a newer schedule. See `test_m1_*`, `test_m2_*` and `test_l1_*`. |

### Where things are

- [Queue, claims and release](../src/pyexchangeserver/scheduledsend.py),
  [relay](../src/pyexchangeserver/smtp/outbound.py) and
  [outbox moves and deletes](../src/pyexchangeserver/store/service.py)
  have [core tests](../tests/sending/test_send_later.py).
- [Compose](../src/pyexchangeserver/web/apps/mail/compose_routes.py),
  [Scheduled](../src/pyexchangeserver/web/apps/mail/scheduled.py) and
  [admin queue](../src/pyexchangeserver/adminops/queue.py)
  have [web tests](../tests/web/mail/test_scheduled.py).
- [EWS deferral](../src/pyexchangeserver/ews/operations/deferral.py) has
  [protocol tests](../tests/ews/test_ews_send_later.py).
