# Send later (timed sending)

A message can be given a time to go out. It is held by the server, survives restarts, goes out within about
a minute of its time, and then lands in Sent Items like any send. The web mail compose panel has "Send
later"; Outlook and other EWS clients that set the deferred-send time of a message are honoured through the
same mechanism. This page is the design and the threat list; the tests named in it live under
`tests/sending/` and `tests/web/mail/`.

## Behaviour

* **Web.** The compose panel's "Send later" button asks for a date and time in the user's time zone (the one
  the web settings use) and schedules the draft. The time must be no more than two minutes in the past (a
  clock that is a little behind is forgiven; the message then goes out at the next pass) and no more than 365
  days ahead. **Scheduled** (in the sidebar, `/mail/scheduled`) lists the user's scheduled messages with
  their time, and each can be **cancelled** (it goes back to Drafts) or **edited** (cancelled, then opened in
  compose, where it can be scheduled again or sent now).
* **EWS.** A message whose `PidTagDeferredSendTime` (0x3FEF, `PtypTime`) is in the future, submitted by
  CreateItem or UpdateItem with a sending MessageDisposition, or by SendItem, is not sent: it is held, in
  the Outbox, as Exchange does ([MS-OXOMSG] 2.2.1.51; the message sits in the Outbox until its time).
  When the time comes it is sent like any send and the Outbox item is consumed. See
  `docs/protocol-coverage.md` for what is not modelled. EAS SendMail has no deferred-send field, so
  nothing is done for it.
* **One mechanism.** A held message is an `outbound_message` row in the new state `scheduled` plus the
  message itself, kept as a mail item in the user's **Outbox** folder. `next_attempt_at` is the due time
  (UTC); `compose_spec` says what the row is (`{"scheduled": {...}}`); the relay's pass (every 15 s, and at
  once when woken) first releases the due ones. The relay's own query is `state = 'queued'`, so it never sees
  a held row, and the previous release (a rollback) ignores the state as it ignores `composing`. No schema
  change: no migration. After a rollback to a release without this feature the held messages stay held (they
  sit in the Outbox and their rows are never queried) until a release that has it runs again; none is lost
  and none is sent early.

## Data model

| Where | What |
|---|---|
| `outbound_message.state = 'scheduled'` | held; `next_attempt_at` = due time, UTC; `attempts` counts releases claimed; `envelope_from` = the From address at schedule time (display only); `envelope_to` = `[]`; `mailbox_id` = the owner |
| `outbound_message.compose_spec` | `{"scheduled": {"item_id": <item.id>, "due": <ISO UTC>, "by": <user id>, "bytes": <size>}}`, plus `"copy": false` when no Sent copy is to be filed and `"fid"` when the copy goes to a folder other than Sent (EWS `SaveItemToFolder`) |
| the item | an `IPM.Note` in the Outbox folder of the same mailbox, property `tag:0x3fef` (PtypTime) = the due time, and the property `pyx:hold-token` (a random token, also in the row's spec as `tok`; the spec's `dg` is a digest of what was held) |
| states after | `sent` (released: the row stays, as every settled row does), `failed` (refused at send time; `last_error` says why, the message is back in Drafts) |

A cancelled row is deleted (nothing went out, and there is no retry record to keep); the item goes back to
Drafts without the property.

## Release (the send)

Due rows are found by `state = 'scheduled' AND next_attempt_at <= now`. A release is:

1. **Claim**, one `UPDATE` with the state and the due test in its `WHERE`: `attempts + 1`, `next_attempt_at`
   moved to the end of a lease (10 minutes). Whoever gets a row count of 1 owns the release. A process that
   dies with a claim is taken over when the lease runs out (the same device as `pendingsend`).
2. **Re-check, as for a send made now**, in a read: the user and the mailbox exist, the account is active
   (`user.is_active`), the item is still in the Outbox, is the held message (its token) and has the content
   that was held (its digest), the From of the message is still one
   the user owns (the send-identity gate; here it *refuses* where the web's immediate send rewrites, because
   a scheduled message must never go out as somebody else or as another identity than the one the user chose),
   there is at least one recipient, no more than the account's recipients-per-message limit, the sender's
   domain is still one this server hosts, the header limits, and the per-account hourly send limit,
   **counted now** from the rows the account has sent in the last hour (so scheduling cannot be used to
   exceed it: a row over the limit stays held and is tried again in five minutes, for at most a day).
   A refusal other than the limit ends the row `failed`, moves the message to Drafts and says why in
   `last_error`; nothing is sent.
3. **Prepare** the wire message outside any write transaction (`outgoing.prepare_send`, the large-message
   slot, as every send): the `Date` is made the time of sending, not of scheduling. A message the web composed is finished as the web's Send finishes it (the plain-text part before the HTML one; the web app teaches the release how, so the release imports nothing of `web`).
4. **Commit**, one write transaction: the row must still be `scheduled` with **this claim's** `attempts`
   (otherwise it was cancelled or taken over: nothing is done), the item must still have the
   `change_number` it was prepared at and the caller's identity must be unchanged (otherwise the claim is
   given back and the next pass starts again), then `commit_submission`, the Sent copy, the deletion of
   the Outbox item and the row's move to `sent`: **all in one transaction**. A crash before it leaves a
   claimed row that is taken over later; a crash after it leaves a finished send. The message cannot be sent
   twice and cannot be lost.

Cancel and edit are write transactions that need `state = 'scheduled'`: they run strictly before or
strictly after the release's commit (SQLite's one writer). If the commit came first the user is told it has
gone ("too late, it was sent"); if the cancel came first the release's commit finds no row and does nothing.

## Trust boundaries and the threat list

| # | Threat | Mitigation | Test |
|---|---|---|---|
| T1 | A scheduled message goes out for an account that was disabled or deleted since | Release re-reads `is_active`; a disabled account ends the row `failed` (message stays in its Outbox, not sent). Deleting an account deletes its outbound rows and items (admin delete). | `test_send_later.py::test_disabled_account_*`, `test_deleted_account_*` |
| T2 | From / alias no longer the user's at send time (alias removed, grant revoked) | The refusing identity gate at release; row `failed`, message to Drafts | `test_identity_*` |
| T3 | Domain no longer hosted | Release checks the From's domain against the hosted domains | `test_domain_*` |
| T4 | Rate limits bypassed by scheduling (a thousand messages all due at one minute) | Per-user cap on scheduled messages (50) and bytes (50 MiB) at schedule time; per-account hourly count at **release** time | `test_cap_*`, `test_hourly_limit_at_release` |
| T5 | Recipient limits | recipients per message checked at schedule and at release | `test_recipient_limit_*` |
| T6 | Another user (or a delegate) sees, edits or cancels a scheduled message | Every web query is by the session's mailbox id; the row's `mailbox_id` is checked; a scheduled item sits in the *owner's* Outbox, and the web lists only own rows. A delegate holds no web session on the owner's mailbox. EWS: deferral by a delegate (the caller is not the mailbox owner) is refused (`ErrorSendAsDenied`), so a delegate cannot schedule in somebody else's name; reading the Outbox through EWS follows the folder permissions the owner granted, as for any folder | `test_other_user_*`, `test_a_delegate_*` (core, web, EWS) |
| T19 | A grantee of a folder permission on the owner's Outbox (Author/Editor, no send-as) rewrites a held message, which then goes out From the owner | (a) the row records a digest of what was held and a token; the release refuses a message that differs (row `failed`, message to Drafts, `last_error` says it was changed); the owner's own change over EWS (UpdateItem SaveOnly) and a new hold take the new digest through `reconcile_edit` / `hold`; (b) a cross-mailbox write (UpdateItem, DeleteItem, any non-read resolve) of an item that has a scheduled row does not resolve (the same answer as an item that is not there). EAS sees only the owner's own mailbox; its change to a held item is a change the release refuses | `test_h1_*` (core, EWS) |
| T20 | A held message deleted or moved out of the Outbox stays held (counts against the caps, goes out at its time anyway) | `delete_item` and `move_item` (the one place every path meets, `drop_scheduled_hold` in `store/service.py`) end the hold when the item is deleted or leaves the Outbox; the lists and the caps count only holds whose item is in the Outbox | `test_m2_*` |
| T21 | A dismissed old failure unschedules a later schedule of the same message | `cancel` moves the item only when no scheduled row names it any more | `test_m1_*` |
| T22 | An item id that SQLite reused is taken for the held message | the release checks the token the hold set on the item (a different item has none: the row is dropped, the item is left alone) | `test_l1_*` |
| T23 | A time that does not fit a `datetime` (year 9999 in a zone behind UTC, year 1 ahead of it) raises | `parse_deferred`, `check_due` and the web's `parse_when` answer "not a time" / a refusal | `test_l2_*` |
| T24 | A saved-copy folder of another mailbox is resolved in the sender's own at release | refused at hold time | `test_l3_*` |
| T25 | The deferred-send time is changed or cleared by a save of a held item | `reconcile_edit` moves the row's time or ends the hold (message to Drafts); the time is a `SystemTime` on every path (an update naming another type for the tag is refused) | `test_l4_*` |
| T26 | `last_error` shows an exception's text (bound parameters) in the admin queue | the row says a generic text; the detail is logged | `test_l5_*` |
| T18 | Cross-site request forging a schedule/cancel | The routes are POST and sit behind the web's CSRF and Origin checks like all web POSTs | `test_schedule_needs_the_csrf_token_and_origin` (web) |
| T7 | Time zone confusion, a naive local time taken as UTC | The browser sends the wall-clock text; the server converts it with the user's zone (DST gaps and folds resolved by `zoneinfo`) to UTC and stores UTC only; ambiguous/nonexistent local times are resolved the way the Auto-Reply form does | `test_time_*` |
| T8 | Scheduled far in the past or far ahead | window: now - 2 min to now + 365 days, in the route and in the core | `test_window_*` |
| T9 | Crash or restart at the due moment sends twice or loses the message | claim + atomic commit + lease (see Release); the idempotence rests on the row, not on memory | `test_crash_*`, `test_double_release_*` |
| T10 | Edit/cancel races with the send | state transition under SQLite's one writer; the release commit rechecks the state and the claim | `test_cancel_vs_release_*` |
| T11 | A stolen session schedules mail for a year out, to be hidden | The Scheduled view lists everything, any session can cancel; the count and bytes caps bound it; the admin queue shows scheduled rows distinctly. (No notification mail is sent: a "your message was scheduled" mail would itself be a channel to attacker-chosen recipients.) | test_admin_queue |
| T12 | A stale compose tab saves over / re-sends a scheduled item | The web draft routes find drafts in Drafts only; a scheduled item is in the Outbox, so a stale save answers "gone" | `test_stale_compose_*` |
| T13 | Scheduled message content leaks to admins | The admin queue shows envelope data only, as for every queued row, never the message | existing queue tests, `test_admin_queue_scheduled` |
| T14 | Loops / amplification | The release is a plain send: rule sends on local recipients are recorded as for any send; no new automatic sending is created | n/a |
| T15 | Message ID / Date: the old Date of the draft on a message sent a year later | `Date` is rewritten at release | `test_date_is_the_send_time` |
| T16 | Privacy: the Outbox item and the scheduled row hold the message at rest | the same store as Drafts; nothing is logged beyond the row id and state | n/a |
| T17 | A stale item left in the Outbox when the row is gone (cancelled by a crash between steps) | Cancel is one transaction (row and item); release is one transaction | `test_cancel_atomic` |

## Where things are

`src/pyexchangeserver/scheduledsend.py` (the queue: hold, cancel, release), `smtp/outbound.py` (the relay's pass
calls the release), `web/apps/mail/scheduled.py` and `compose_routes.py` (the web), `ews/operations/deferral.py`
(EWS), `adminops/queue.py` (the admin view). Tests: `tests/sending/test_send_later.py` (core),
`tests/web/mail/test_scheduled.py`, `tests/ews/test_ews_send_later.py`.

## Left out (documented in `docs/protocol-coverage.md`)

EAS SendMail (no deferred field exists in [MS-ASCMD]); Outlook's *recall* and *delay delivery rule* UI; EWS
deferral by a delegate; time zones other than as UTC `PtypTime`; `PidTagDeferredSendNumber/Units/Time`
(0x3FEB/0x3FEC): only the absolute time 0x3FEF is read.
