# Why the server works this way

This is the record of choices that are easy to undo by accident. Each entry describes the
behaviour someone would notice, the reason for it and what to check before changing it.
The numbers stay fixed so you can follow references from the [changelog](../CHANGELOG.md)
or a test.

| If you're looking into… | Read first |
|---|---|
| One odd message that affects a whole folder | [PD-24](#pd-24-deliver-the-rest-of-a-folder) |
| Which messages a button in webmail takes | [PD-26](#pd-26-act-on-what-a-mail-row-stands-for) |
| Invitations to single days of a series | [PD-25](#pd-25-give-each-invited-day-its-own-event) |
| How web apps fit together | [PD-23](#pd-23-one-place-for-account-and-app-settings) and [PD-11](#pd-11-keep-the-inbox-ready-after-a-quiet-weekend) |
| Device passwords, automatic replies or Junk | [PD-22](#pd-22-device-passwords-and-automatic-replies), [PD-8](#pd-8-trust-forwarded-mail-per-recipient) and [PD-6](#pd-6-protect-sign-in-downloads-and-room-bookings) |
| A sync that loses or repeats changes | [PD-21 through PD-15](#pd-21-keep-edits-made-after-a-retried-add) and [PD-7](#pd-7-send-read-flags-only-for-items-the-mac-holds) |
| Names, alerts or repeating tasks | [PD-14 through PD-12](#pd-14-keep-a-custom-contact-filing-name) |
| Speed of the database, or what a power cut may cost | [PD-27](#pd-27-put-a-change-on-the-disk-before-answering) |
| Mail that breaks a length limit | [PD-28](#pd-28-take-long-lines-and-pass-them-on-as-they-came) |
| Conversations in other people's mail programs | [PD-29](#pd-29-write-the-ids-of-a-mail-as-they-are) |
| Alerts on the phone and notices in the Inbox | [PD-30](#pd-30-tell-the-phone-that-something-happened-and-the-inbox-what) |
| Writing mail in webmail | [PD-31 through PD-34](#pd-31-send-what-the-composer-shows) |
| Time zones or outgoing mail | [PD-10](#pd-10-describe-every-offset-change-in-a-year) and [PD-9](#pd-9-retry-recipient-limits-on-the-same-connection) |
| Installation, DNS or the first public release | [PD-5 through PD-1](#pd-5-keep-code-and-mail-in-separate-places) |

## PD-34 Go Back beside the mail that is being written

In webmail, Back and Forward replace what is in `<main>` and nothing else. The composer hangs beside
it and stays, as it does when you open another folder. Back to the address a composer was opened at
brings the page without a second composer. On a phone the composer covers the page, so Back would
seem to do nothing. There it does what the composer's **x** does.

htmx puts a page it got for Back in the place of the whole body unless an element has
`hx-history-elt`. `components.js` writes that word into the page on its way in, and the markup doesn't
have it. A tab that was opened before an update has a `<main>` without it, and would put the content
of `<main>` in the place of everything, the top bar included.

## PD-33 Put into To what was typed

The suggestions under **To**, **Cc** and **Bcc** help with a part of a name: Enter and Tab take the
first of them. An address is taken as it stands, and the beginning of one stands for an address that
begins so. What looks like a whole address counts as a beginning too, if a longer one is known and
another part of its domain is still missing, unless it ends with `.com`, `.net`, `.org` or the like.
Before, `ann@example.net` and Tab could put Joann into **To**, because her address contains it. The
suggestion that is marked is the one Enter takes, and there may be none. The arrow keys, the mouse and
a finger choose any of them.

The price is that Tab no longer corrects a slip at the end of a whole address. `Compose.meant()` in
`compose.js` is the one place that decides.

## PD-32 Send a draft once, and as it stands

A message in Drafts was not sent: the transaction that sends it deletes it. So webmail goes by the
draft and not by its `Message-ID`, which a copy made on the Mac or a sent mail moved back to Drafts has
as well. Such a draft goes out under a new one. When the draft is gone, webmail looks for what became
of it, in Sent and in the Outbox, and compares. The same sender, people, subject and text mean that it
went. Anything else is an earlier version, and the page keeps what was written since. Looks and files
are left out of the comparison: the editor writes another program's HTML in its own way, and the page
itself says whether they were changed.

A draft in which nothing was changed goes out as it is stored, because another program may have
written or signed it. Only the date, the `Message-ID` and the sender are written anew: the date is the
time it is sent, and the sender the one webmail shows. The iPhone, for one, stores its drafts without
the user's name. A message with HTML alone gets a plain text beside it. A mail that was received and
is used again loses the marks of its first way.

Webmail puts a new frame around the same text, files and pictures when the stored message can't go as
it is: when a line is longer than a mail server has to take, or nothing says how its letters are
written. One that holds a mail or the report of a bounce goes as it is all the same, because the
composer can't write those as they were. An EWS program that sends its own draft gets what it wrote.

A signed draft that is changed goes out without its signature. An encrypted one can't be changed.
After a change in webmail the pictures in the text of a draft from a phone or a Mac are ordinary files,
on every device: the editor shows no pictures, and the list has to name every file that goes along.

A forwarded invitation is a mail and invites nobody. Its calendar file goes along as
`application/ics`, because a `text/calendar` part would invite whoever gets it.

An EWS program can't send a draft that names somebody without an address either. The iPhone's own way
of sending and the release of a scheduled message still reach the others and end in a report to the
sender. To refuse when the time has come would lose the mail for everybody.

## PD-31 Send what the composer shows

The composer's requests all read and write one draft, so they take turns. Each is made when the one
before it has ended, with the text and the draft as they are then. A save goes before the files that
wait, and beside the one that is uploading, because that can take minutes. It names that upload, so
the server doesn't refuse it for coming after a newer request. Nothing is waited for longer than two
minutes, plus the time a long text takes on a slow line, and an upload no longer than one minute
without progress.

**Send**, **Send later** and **Save** on closing come last. They look at the files first and stop at
one that isn't attached or couldn't be removed. Such a file keeps its line in red until the user
removes it or attaches it again.

A page knows its own writes by a name it gives itself and a number that counts up. The server
remembers the last write of a thousand pages, in memory, and goes by the draft's change number alone
after a restart.

While a draft was changed on another device, nothing is saved or sent until the user chooses **Keep
mine** or **Reload**. **Don't Save** deletes a draft only if this page made it, nobody saved it on
request and nobody has changed it since.

Somebody in **To** who has no address yet stays in the draft as a recipient made of words, as in a
draft from the iPhone. **Send** refuses it by name.

## PD-30 Tell the phone that something happened, and the Inbox what

A new account, a password reset by an admin and a change to an admin role, an alias, a domain or a rule
that sends mail put a notice in the Inbox of those concerned and send the phone one of a few fixed
sentences. The alert service is often a public server where anybody who knows the topic can read along.
So the sentence names no account, address or rule, and the notice has the details.
`adminops/pushhook.py` holds the sentences.

On systemd only the root helper knows the address of the alert service. A container has no helper, so
`compose.yaml` gives the server `secrets/monitor.env`, the monitor's own file. Don't give the server
any other file of `secrets/`: the backup's keys are there.

The alert leaves once, after the change is stored. One that fails is a single warning and isn't
repeated, because the notice is in the Inbox anyway. A redirect counts as a failure: followed, it looks
like a success and delivers nothing. `pyexchange-admin` waits up to ten seconds for its alert, since
its process ends with it.

New accounts and alias changes from the command line aren't reported while every admin still has an
unused enrollment code. Whoever makes them is setting up the server, and the Interop suites count what
is in the first account's Inbox.

## PD-29 Write the ids of a mail as they are

`Message-ID`, `In-Reply-To`, `References` and the other fields that hold ids are never encoded or cut,
however long an id is. Mail programs compare the bytes, and an encoded id is another id to them. Two
kinds are the exception. An id longer than 997 characters is left out, because no line may hold it and
a strict server would refuse the mail. One with letters beyond ASCII is encoded in every field but
`Message-ID`: written raw it would need `SMTPUTF8` of every server on the way.

Ids that an earlier version stored in their encoded or cut form are not rewritten. A repeated mail or
Send is looked for under both forms.

## PD-28 Take long lines, and pass them on as they came

A line of a message may be as long as the message. The mail standard asks senders for at most
998 characters, but ordinary programs write a whole web page or a long list of `References` in
one line, and other servers take such mail. Refusing it told only the sender. The limit on the
size of a message holds for a long line too.

What the server composes itself has short lines, also when it quotes or forwards such a mail. A
redirect rule passes the message on unchanged, and a forward as an attachment holds it unchanged,
long lines and all: wrapping them would break the sender's DKIM signature, and the copy would
look forged. A server that refuses long lines then refuses that copy.

## PD-27 Put a change on the disk before answering

Every commit waits until the disk has it (`synchronous=FULL` in `store/database.py`). The usual
advice for SQLite with a write-ahead log is `NORMAL`, which leaves the last commits to the
operating system. After a power cut or a reset of the machine, up to half a minute of them was
gone, though each had been answered. A sending server had been told that its mail was accepted,
so it didn't send it again. The numbers of the lost messages went to the next ones, and the
iPhone and the Mac passed those over because they knew the numbers.

The price is one flush of the log for each commit, about five milliseconds on a small virtual
machine and twenty with a photo in the mail. If a job that changes many items gets too slow, put
more of them into one transaction before you think of this setting.

## PD-26 Act on what a mail row stands for

With **Organize by conversation** on, a row in a webmail folder stands for a conversation. It
shows the newest message and a count, and moving, deleting or flagging it takes the
conversation's messages in that folder. The results of a search, Flagged and Drafts list each
message by itself. There the same buttons take that message alone, also when it's open and the
reader shows the conversation around it. Opening it marks that message as read and no other.

The page used to go by the setting instead of the list, so deleting one search result deleted
mail that nobody had listed. `is_grouped` in `web/apps/mail/model.py` is the one place that says
what a row is. The list, **Select All**, the dialogs and the reader's buttons all ask it.

A tick covers what the user has seen. A ticked conversation that gets a new message loses its
tick, because the rest would take the reply along unread. The question before something is
deleted from Trash counts the messages it found, and its button takes those and nothing that
arrives later.

## PD-25 Give each invited day its own event

Someone invited to two Mondays of a colleague's weekly meeting never receives the series. Each
day arrives with the series' UID and its own `RECURRENCE-ID`. Exchange keeps a calendar item for
each of them, and so do we. `meeting_by_uid` in `delivery.py` looks for the series first, then
for the item of that very day. A message about the whole series has no copy while only single
days are held.

A day is found by its exact original start, and failing that by its date. The date is all that
Exchange goes by, and an organizer who moves the whole series, or makes it all-day, names each
day anew. An organizer who writes in UTC doesn't say where the date changes, so there we look
for a day less than twelve hours away. Two meetings of one series on the same date can be mixed
up this way. We know no calendar program that makes such a series.

When the invitation to the series arrives, those days become exceptions of it and keep their
answers. An exception can't hold files or categories, so the series gets them. A day the series'
message doesn't mention stays as the guest knew it, even when the message is newer. Some
organizers' programs list every changed day in that message, others send each day separately, so
silence says nothing. A day it does mention follows the later message.

Every changed day has a `SEQUENCE` and a `DTSTAMP` of its own, also when it's listed beside the
series in one message. The copy of a series remembers them for each day. An older message can't
bring back a day the organizer took out, while a guest can still accept a day they declined
themselves. Programs differ in what they write there, so a message counts as old only when it's
older by one of the two and not newer by the other. Where they disagree, the message that
arrived last counts. A message about the series that leaves a day at its time doesn't replace
that day's own invitation, which may still wait for an answer.

A series that was cancelled for a guest stays on their calendar until they remove it. An
invitation to one of its days that was sent afterwards gets an event of its own beside it. If
that invitation overtakes the cancellation, the day goes with the series, and its invitation
waits in the Inbox.

The iPhone is told which day an item is through `airsyncbase:InstanceId`. A command that names
the day this way means the item itself.

## PD-24 Deliver the rest of a folder

One invitation dated 31 December 9999 used to stop a phone from receiving anything else in the
same folder. The phone asked again, the server failed again, and nothing told the owner why.

Known causes are fixed where they arise. For the next one, a Sync leaves out an item it can't
read, logs the traceback and moves on. The phone isn't recorded as holding that item, so it gets
it as new once the item can be read and changes. `GetItem` answers `ErrorItemCorrupt` for that
item alone. Database and storage errors still fail the request, because a retry can succeed.
[`unreadable.py`](../src/pyexchangeserver/unreadable.py) lists what counts as unreadable. Treat
each logged traceback as a bug to fix.

A calendar part is read while the sending server waits, so `content/imip.py` limits how many
events, time zone rules, deleted days and guests one part may hold. The limits are far above
what calendar programs write. Beyond them, the message is delivered as ordinary mail.

## PD-23 One place for account and app settings

Someone reading mail should be able to change a signature or revoke a lost phone's app
password without guessing which menu to open. The five apps share a top bar, app switcher,
account menu and **Settings** link. Account settings cover dates and times, sign-in and
security, and signed-in browsers. **App settings** leads to each app's controls. Lists in
Reminders and folders in Notes are managed in the apps themselves. Server administration
has its own access checks.

The server builds HTML in Python with htpy. htmx requests can replace a section of the page
using the same views. This keeps page structure, validation errors and permission checks
together. A normal visit to a page still needs a complete document. Keep JavaScript for
interactions that need it, such as live updates and keyboard handling.

Shared styles honour `prefers-reduced-motion`. Keep focus, selection and save feedback
understandable without an animation. Before changing the shared layout, check direct visits,
htmx updates, keyboard navigation, narrow screens and reduced motion across the five apps.
[Web app guide](../src/pyexchangeserver/web/apps/README.md)

## PD-22 Device passwords and automatic replies

**Device sign-in.** A phone can't ask for a fresh two-step code on each sync. Exchange clients
and SMTP AUTH therefore need [app passwords](operations.md#app-passwords) after two-step
enrolment. A stolen account password alone no longer grants device access.

Each app password grants full protocol access, appears once after both factors are checked
and is stored as a digest tied to the account password hash. The server checks the current
list even during an open SMTP session. After upgrading, update existing clients. Rolling back
leaves the new table unused and restores access with the account password. Use 587 or 465 for
submission. Older devices can use `PYEXCHANGE_SMTP_MX_AUTH=1` with STARTTLS on port 25.

**Out of Office.** Delivering a letter to the Inbox doesn't establish who sent it. For
external automatic replies, our receiving server must see an SPF or DKIM pass aligned with
the From domain. Some legitimate forwarded mail misses a reply as a result. This supersedes
PD-6's Out-of-Office choice. Removing the alignment check in `store_delivery` would again allow replies to
unverified senders.

## PD-21 Keep edits made after a retried Add

Imagine a phone creates a note, loses the reply and retries the same `SyncKey` and `ClientId`.
In between, someone edits or deletes the note on a Mac. Acknowledging the creation and
advancing past that later change left the phone showing a stale or deleted note.

The retry returns the original `ServerId` and Status 1. Suppress only the duplicate creation.
If a Delete or a different change number follows the one in `own_changes`, keep the new key
just below the later change. Send that change on the next Sync. Sending both in the retry
would mention the ID in `Commands` before the device learnt it in `Responses`.

- A stale Change with `Conflict=1` now gets Status 7 until the phone sees the edit. If the
  watermark-zero filter hid a deletion's tombstone, keep the watermark the device presented.
- A tracked collection may already hold a self-created item after `GetChanges=0`. Its next
  Add becomes a Change when the recorded ClientId and held set confirm that. An ID from
  `MoveItems` has no content yet and still needs the destination Add (MS-ASCMD R289).

The relevant code in `eas/commands/sync.py` is `_changed_since_creation`, `hold_below` and
the Add-to-Change branch. Removing them restores the 0.1.3 behaviour.

## PD-20 Reverse a filter while pages are arriving

A phone can switch from showing all tasks to incomplete tasks and back before the previous
sync finishes. In one case it ended up with 11 of 13 tasks, with no more changes pending.
Narrowing and widening had stopped on opposite sides of the last timestamp.

The four readers in `eas/commands/sync.py` overlap their cursors by one microsecond.
`_exit_set` and `_exit_set_pim` start at the boundary minus one microsecond. `_backfill_set`
and `_backfill_set_pim` read up to the boundary plus one. The record of items the phone
holds prevents duplicate deliveries. This catches a partially delivered group of equal
timestamps (PD-18). A new cutoff exactly at the interrupted cursor can still look complete.

**Amended in 0.1.4.** An edit to a hidden item can arrive on the first page as an Add,
regardless of its age. In testing, a 40-day-old message survived a return to FilterType 3.
Calendar showed the same problem. When the held set belongs to the presented key, narrowing
now examines every held item below the new cutoff, oldest first, in pages of `WindowSize`.
Keep the cursor floor for a set seeded from an estimate. Completed tasks share one cutoff
and don't exhibit this second problem.

To revisit the amendment, trace `authoritative` from `_compute_synthetics`. Removing `_TICK`
from the four readers reverses the overlap independently.

## PD-19 Share one Sync limit across folders

Two collections under a Sync-level `WindowSize` of 2 used to return four changes. MS-ASCMD
applies the outer limit to the entire request. `_ChangeLimit` in `eas/commands/sync.py`
serves collections in request order from the remaining allowance. Each uses its own limit,
then the outer limit if none was given, then 100.

When the allowance runs out, still apply the device's commands. Probe for one pending change
to set `MoreAvailable`, advance the SyncKey and keep the old watermark, as for `GetChanges=0`.
A busy folder listed first can keep later folders waiting. A move pair can exceed a small
remaining allowance (PD-16). A phone syncing a single collection sees the usual behaviour.
Making `_ChangeLimit.window` ignore `left` restores the earlier per-collection interpretation.

## PD-18 Page through items with the same date

All completed tasks share a single point in the sync window, called their horizon.
Keeping equal horizons together once returned 13 SoftDeletes for a `WindowSize` of 2.

Calendar and Tasks now order by horizon and ServerId and stop at the requested page size.
A narrowing window includes the last horizon again. A widening window starts one microsecond
above it and reads newest first. Mail backfill uses the same overlap so messages with
identical dates stay visible.

The acknowledged held set tells us which items to add or remove on the next page, so we
can revisit a timestamp safely without changing the stored cursor to a timestamp and ID
pair. See `eas/syncwindow.py` and PD-20. Restoring `_whole_groups` in
`eas/commands/sync.py` would again let a single date fill an arbitrarily large page.

## PD-17 Let a device request server-wins conflicts

MS-ASCMD section 2.2.3.34 defines `Conflict=0` as client wins and `1` or an omitted option
as server wins. **We deliberately default to client wins.** In the iPhone recording only
mail collections supplied `Conflict=0`. The phone sent calendar edits without the option.
Applying the specification's default discarded edits after a Mac change or even an
attendee tracking update. The device scenarios reproduced this.

| What the device sends | What the server does |
|---|---|
| Explicit `1` and a Change to an item edited since the key | Keep the server copy, return item Status 7 and include the server version in the same sync response. |
| Explicit `0`, or no value ever supplied | Accept the client's edit. There is no field-by-field merge. |
| No option on a later request | Reuse the collection's last option, including one sent when priming with SyncKey 0. Re-priming keeps it unless overridden. |
| Delete or Fetch | Skip the conflict check. |

A device's own recent writes can also be ahead of its key after paging, replay or
`GetChanges=0`. The cached `own_changes` remembers up to 500 change numbers for Adds and
Changes while a presentable key could still precede them. An echoed Change counts as the
device's own. A subsequent Mac edit to a note created by this phone can still conflict.
Re-priming clears the record.

Without a recorded version, only an item already in the folder at the key can conflict.
A device may have received a new ID from `MoveItems` before syncing its contents. The
`sync_held` table stores IDs only, so the client wins in this gap when the item is newer
than the key. Closing the gap would require storing versions too.

To adopt the specification's default, change `_conflict_guard` in `eas/commands/sync.py`.
To revisit Add tracking, check `note_applied` in `_apply_client_add` and the
`known is None` branch of `_ConflictGuard.server_changed` together.

## PD-16 Keep changes with the same number together

Moving an item within its folder creates a new ID. The old ID's tombstone and the new row
share a change number so EWS can pair them as a Moved event. Since the next page reads
strictly above its starting number, splitting this pair lost the Delete permanently.
Tests reproduced it with EAS pages of 25 and EWS pages of 50 and 512.

`sync_folder_items` in `store/sync.py` stops before a group that would cross the page
boundary and sets `more_available`. **If the first group itself exceeds the limit, send
the entire group.** A limit of one can therefore return two changes on either protocol.
A Sync limit of two shared across folders can return three (PD-19).

Enforcing the exact limit would require an ID alongside the change number in EAS SyncKey
and EWS sync state. Reconsider this if a client needs such small pages. Giving the new
row its own number in `move_item` would also require revisiting event pairing in
`store/notifications.py` and how Add and Change are distinguished.

## PD-15 Move a whole folder tree into or out of view

An ActiveSync device sees only the visible mailbox tree (IPM). Moving a folder to the
mailbox root and back once updated just its parent, leaving the device with missing
children. `sync_hierarchy(scope_fid=...)` relies on change numbers and a watermark.

`move_folder` calls `store.service._cross_visible_subtree` when a move crosses this boundary.
Each descendant gets a change number. Leaving produces a Delete for each folder. On entry,
`created_cn` is also reset for the top folder and its descendants, producing Adds.

A device offline for both moves can receive an Add for a folder it still has. EWS hierarchy
sync already tracks membership, though a root-wide sync can see extra descendant updates
and EWS notifications report incoming folders as Created. Removing the call in `move_folder`
reverses the change without a schema migration.

## PD-14 Keep a custom contact filing name

An iPhone can rename someone without sending `FileAs`. A contact created on the Mac once
kept the old surname in both FileAs and DisplayName after such a rename.

When first, middle or last name, suffix or company changes, `ContactsClass.update` checks
what the old name would have produced. If the stored FileAs matches that exactly,
`contactfields.renamed_file_as` rebuilds it from the new parts. It uses the stored
`FileAsMapping` via `compose_file_as` or the default “Last, First” from `effective_names`.

Preserve an explicit custom string and the mapping `None`. Drop an empty computed value
so readers fall back to the name parts. With no stored value, EWS already computes one.
A hand-entered string identical to the computed one remains indistinguishable. Removing
the recomposition call restores the old behaviour.

## PD-13 Remember an alert's lead time while it's off

Setting an alert to “off, 30 minutes” once gave different results depending on which EWS
field arrived last. `fieldmaps.settle_calendar_reminder` now combines `ReminderIsSet` and
`ReminderMinutesBeforeStart` once per CreateItem or UpdateItem.

| Change | Result |
|---|---|
| Turn off, with or without minutes | Keep the minutes in `ews:calendar:ReminderMinutes`. EAS sees no `Reminder`. |
| Turn on again | Use the saved minutes or fall back to 15. |
| Supply only minutes | Turn on the alert. Some clients only supply the lead time. |
| Delete either field with DeleteItemField | Clear both the alert and saved minutes. |

An EAS edit that turns off the alert leaves any previously saved minutes alone. Tasks
keep their separate `ReminderSet` and `ReminderTime` fields. Mapping both EWS calendar
fields back to `eas:Calendar:Reminder` would make field order matter again.

**A single occurrence.** An empty `<Reminder/>` explicitly disables the alert (MS-ASCAL
section 2.2.2.38). `fieldmaps.occurrence_reminder` uses the same rule for reading and
writing exceptions. An occurrence's own minutes live in the EWS-only `ReminderKept`
field while disabled. Re-enabling restores those minutes or inherits from the series.
Changing the reminder replaces or clears this field.

Since 0.1.4, changing an unrelated field such as subject, location or start also preserves
the saved minutes. EAS continues to read and write `Reminder` alone. Reverting would mean
treating an empty value as inheritance again in `_occurrence_values` and dropping
`ReminderKept`.

## PD-12 Keep separate histories for similar repeating tasks

Two lists can each contain “Water the plants” with the same dates. Completing both once
filed only one finished copy (`DeadOccur`). The retry check matched class, subject and
dates across different tasks.

Each copy now stores its source task ID in `eas:Tasks:_filed_from`, an internal property
the clients never see. `taskstate._already_filed` includes it in the match. Retries on a
single task still produce one copy. Old copies have no ID, so a retry spanning the upgrade
could create an extra entry. Removing the ID check restores the ambiguity.

## PD-11 Keep the Inbox ready after a quiet weekend

On a small VM with one CPU and 927 MiB of memory, opening `/mail` took about 0.1 seconds
while active. After hours of quiet it took 1.8 seconds, once nearly five. Much of the
process had moved to swap.

The web app now reads and renders the Inbox for up to three recently active users, then
discards the result. It starts five seconds after launch and repeats every 60 seconds.
It selects valid sessions seen in the past seven days, most recent first. It skips a
round if the web database workers are busy. It writes nothing, leaves `last_seen_at`
unchanged, wakes no streams and logs only at DEBUG.

### What the measurements showed

We used the Dockerfile image with `--cpus 1 --memory 350m --memory-swap 1500m`, one signed-in
user and 8,550 Inbox messages. Seven runs per condition simulated idle time by reclaiming
memory through the cgroup's `memory.reclaim` and evicting database pages with
`posix_fadvise DONTNEED`.

| First visit to `/mail` | Median | Maximum |
|---|---:|---:|
| Warm | 0.14 s | 0.18 s |
| Cold | 1.41 s | 1.95 s |
| Cold, after one background render | 0.27 s | 0.39 s |

Dropping database pages alone gave 0.46 s and reclaiming process memory alone gave 1.58 s.
About 1,700 major page faults hit Python, the heap and SQLite. The sidebar, list and render
took 0.4, 0.25 and 0.13 s cold, compared with 12, 68 and 13 ms warm. The list already
[uses a covering index](../tests/web/mail/test_list_cost.py).

Under four minutes of mild memory pressure the first visit took 0.31 s with the task and
1.10 s without it. The first cold round took about one second, then 0.11–0.15 CPU seconds
per round (about 0.2% of one CPU at one round a minute). Heap use peaked at 0.5 MiB and
retained 14 KiB. The remaining 1.9× gap to a warm visit missed the 1.5× target. A static
file could still take 90 ms. Exercising the listener, middleware and response write too
would add a request to the access log each minute.

See `web/core/warm.py` and `web/apps/mail/warm.py` for the read-only `DbWork` call,
`load_folder` and views. Add other pages via `WARMER_BUILDERS` in `web/apps/__init__.py`.
Increase `PYEXCHANGE_WEB_WARM_INTERVAL` to run less often or set it to `0` to stop.
A `Config` built directly in code defaults to off.

## PD-10 Describe every offset change in a year

An annual daylight saving rule has room for two changes. The 2026 time zone data used
here gave Casablanca three, on 15 February, 22 March and 20 September. The West Bank
can have four starting in 2040. Before this change, testing `Africa/Casablanca` every
three hours across 2025–2027 found correct internal times, but EWS and iCalendar were
an hour out from 20 September through December 2026 (411 of 1,460 samples that year).

`content/calzone.py` uses `zoneinfo` for calculations. For years with more than two
changes, `year_changes` also supplies the exact transitions to formats that can carry them.

| Format | What we send |
|---|---|
| EAS `TimeZone` blob and EWS 2007 `MeetingTimeZone` | The first two changes. Both formats support one annual rule. |
| EWS 2010+ `TimeZoneDefinition` | A transitions group for each distinct constant-offset period. Top-level transitions target groups. Set the group in effect on 1 January, then use `AbsoluteDateTransition` at each change in the previous offset's wall time. |
| iCalendar `VTIMEZONE` | Group onsets with the same offsets. Use `DTSTART` for the first and `RDATE` for the rest, retaining `X-PYX-YEARS`. |

EWS groups reuse the single `t:Transition` form for a year without daylight saving.
Only group IDs appear at the top level, following Exchange's own definitions. We had
no Apple or Exchange client available to verify that output. Our own reader still
reduces it to the first two changes for the blob.

At the time, the pinned `python:3.12-slim-bookworm` image used Debian tzdata 2026f.
The locked Python fallback was tzdata 2026.3 (IANA 2026c). Both contained the September
change. `zoneinfo` prefers the system database, so older system data can still miss it.
The tests compare offsets, which also works on systems that label standard time and
daylight saving differently. Returning an empty mapping from `year_changes` restores
the 0.1.0 approximation.

## PD-9 Retry recipient limits on the same connection

A Microsoft 365 server sometimes accepted one recipient and answered the rest with
`452 4.5.3 Too many recipients`. Waiting for the queue's next retry for each address
made delivery unnecessarily slow.

Following RFC 5321 section 4.5.3.1.10, `_further_rounds` in `smtp/outbound.py` starts
a new transaction on the same connection for the affected recipients. This applies
to a smarthost and direct delivery. Each round can send the entire message again.

- Retry immediately only for 452 with enhanced status 4.5.3 or no enhanced code. A full
  mailbox (4.2.2) or exhausted storage (4.3.1) still gets ordinary queue backoff.
- Allow up to 500 extra rounds or ten minutes per connection, with 60 seconds per command.
  This accommodates a message with 500 recipients even if only one succeeds per round.
- Stop if nobody succeeds, the connection closes or a transaction fails. Preserve earlier
  successes and leave the rest pending to avoid duplicates and false bounces.

Set `MAX_EXTRA_ROUNDS` to zero to restore the previous behaviour. Change
`_too_many_recipients` to reconsider which replies qualify.

## PD-8 Trust forwarded mail per recipient

Forwarding through Outlook.com or Gmail can change a message enough to break the original
DKIM signature. A strict DMARC policy can then send the message to Junk. ARC can't help
when the provider supplies no seal.

A user can list up to 20 forwarding addresses under **Forwarded mail** in Settings. This
only affects where that user's own copy is filed. The server can move it to the Inbox
when **all** of these checks pass.

1. DMARC alone caused Junk placement after ARC checks. There is one readable From domain
   and a definite failure. Errors, timeouts and ambiguous senders never qualify.
2. SPF passes for the envelope sender, which matches the recipient's list. Accept a matching
   local part plus a tag to accommodate Gmail's `+caf_=` and Outlook.com's `+SRS=`.
3. Every `Authentication-Results` field for the provider reports a DMARC pass for the
   From domain or its organisational domain. A missing or mixed result fails the check.
4. Rspamd hasn't independently placed the message in Junk.

A sender could add a forged pass beside the provider's real failure. That is why every
matching field must pass. Strip comments and use only the exact header name. Ignore
`ARC-Authentication-Results` and `Authentication-Results-Original` for this decision.

We rely on the provider restricting senders to their own accounts or verified addresses.
The built-in services use `mx.microsoft.com` and `mx.google.com`. Check that assumption
before adding a provider through `PYEXCHANGE_FORWARDER_PROVIDERS`. Unknown domains are
refused. We don't verify ownership of list entries because a mistaken entry can weaken
only that user's own filtering.

To disable this exception, remove the `smtp.forwarders` evidence from
`InboundHandler._deliver`. The `trusted_forwarder` table can stay or be removed
(migration `d7a3c9e1f5b8`).

## PD-7 Send read flags only for items the Mac holds

macOS Mail needs `t:ReadFlagChange` to learn the read status of a calendar item in a mail
folder. Sending only a flag is safe when the client already has the content. The EWS
`SyncFolderItems` handler looks for two pieces of evidence.

1. **A complete sync.** The `i2` state records epoch, watermark, folder, a floor and a
   clean bit. The floor is the last fully delivered, unfiltered watermark. Priming starts
   at zero and continuation pages keep the previous floor. A `NumberOfDays`, `MaximumCount`
   or `MinimumCount` window or non-empty Ignore list clears the clean bit. That state
   can no longer advance the floor or emit a read-only change.
2. **Only the read flag changed.** `item.read_toggle_change_number` records the toggle.
   The handler trusts `content_change_number` only while the marker agrees with
   `change_number`. Any other writer advancing the number invalidates the marker.
   Pending work or a prior unnumbered flush of the item or a child in the same transaction
   also rules out a read-only change.

Associated items can belong to another sync scope. A delegate may also lack permission
to see a private item. Neither gets a read flag that could reveal hidden information.

Older `s1` and `i1` states start clean with a zero floor and upgrade without a resync.
A client that previously used a window, ignored items or changed scope could receive
one incorrect flag after its next complete sync. Apple captures showed no such use.
Numbers must be ASCII digits no greater than `2**63-1` or the response is
`ErrorInvalidSyncStateData`.

To treat older states more conservatively, return `floor_clean=False` from
`decode_item_sync_state` until the client primes again. Removing the read-flag branch
from `ews/operations/syncfolderitems.py` entirely makes Mail loop on calendar items.

## PD-6 Protect sign-in, downloads and room bookings

Three choices made for the public release affect daily use.

- Ten incorrect two-step codes lock the code step. One error expires every eight hours.
  The earlier daily reset allowed nine guesses every day indefinitely. The new count
  tolerates occasional typos without changing the schema.
- Downloads retain the stored content type for listed documents, archives, calendars,
  contacts and media. Unknown types use `application/octet-stream`. A list of known
  dangerous types missed new ones.
- Rooms automatically book internal invitations. External invitations on port 25 wait
  in the room's Inbox for a person to review.

PD-22 supersedes the original decision to send Out of Office replies to unauthenticated mail.

## PD-5 Keep code and mail in separate places

The [systemd installation](install-systemd.md) keeps the Git checkout read-only to the
server. Deploy and rollback can switch releases, copy the database, run migrations and
check startup while the live state stays in place.

| Location | Contents |
|---|---|
| `/opt/pyexchangeserver` | Root-owned Git checkout |
| `/var/lib/pyexchange` | State owned by the `pyexchange` service account |
| `/etc/pyexchangeserver` | Configuration, including path and unit overrides in `ops.env` |
| `/var/backups/pyexchangeserver` | Database copies |

The tooling works with or without a reverse proxy. Its defaults live in
`deployment/ops/lib.sh` and `deployment/ops/pyxops/common.py`.
[Docker](install-docker.md) is the other installation option.

## PD-4 Publish the server address once

To move the server to a new IP, change the mail host's A and AAAA records and the
provider's reverse DNS. The wizard and admin panel recommend CNAME records for webmail
and Autodiscover. SPF names the mail host (`v=spf1 a:mail.example.org -all`).
Additional domains refer to the primary mail host in MX, CNAME and SPF records.

Earlier webmail address records and explicit `ip4:` or `ip6:` entries in SPF still pass
with a note. See `adminops/dnscheck.py`, `expected_records` and the [DNS guide](dns-and-deliverability.md).

## PD-3 Keep private search terms outside the repository

A list of names we never want to publish would itself disclose them.
[The scanner](../scripts/pii_scan.py) accepts a private term list separately.
[The repository check](../tests/repo/test_no_personal_data.py) runs its generic checks
without secrets. It looks for non-example domains, public IPs, home paths, private keys
and recognised token formats. Small dotted numbers like `3.1.4.1` often refer to
specification sections and are reported separately.

## PD-2 Link to Microsoft's specifications

The [specification index](protocol-specs.md) identifies each edition used during
development. Microsoft's distribution notice permits portions and schemas. Download
the complete documents from Microsoft. The [schema guide](../tests/schemas/README.md)
distinguishes the MIT-licensed Interop files from excerpts of the specifications.

## PD-1 Start public history from a snapshot

The public repository began with a `git archive` snapshot of the private tree. The
release process combined the local preparation commits into one initial commit and
ran release checks against that snapshot before publishing. The author name was
“pyexchangeserver”. The project uses the MIT licence.
