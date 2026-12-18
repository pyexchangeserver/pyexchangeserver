# Decisions

Judgement calls made while preparing the first public release, newest first. Each says what was decided,
why, and how to reverse it.

## PD-22: device sign-in and automatic replies

The Exchange clients and SMTP AUTH cannot prompt for a fresh code on every request. Once an account
enrolls in two-step sign-in, these clients need separate revocable app passwords. A stolen account
password alone can no longer read or send mail for that user. Each device password grants full protocol
access, so it is issued once after checking both factors, stored as a digest bound to the account
password hash, and checked against the current list even on an open SMTP connection. Existing clients
must update their credentials after the upgrade. A rollback leaves the new table unused and restores
account password access. SMTP submission belongs on 587 or 465. A legacy device that needs port 25
can use `PYEXCHANGE_SMTP_MX_AUTH=1` with STARTTLS.

For automatic replies, Inbox placement does not establish the sender's identity. External Out-of-Office
now requires the receiving server's own SPF or DKIM pass aligned with the From domain. A legitimate
forwarded message can therefore miss a reply. This supersedes PD-6 for Out-of-Office. Reversing that
decision would remove the alignment condition in `store_delivery` and allow replies to unverified mail.

## PD-21: a retried Add never hides what happened to the item since; the key stays below it

A phone whose Add response was lost retries it (same SyncKey, same ClientId). The dedupe answers the original
ServerId with Status 1 and drops the delta entries of that ServerId, so the creation is not sent twice. It
dropped them all, and the key minted was past them: an edit made on the server (EWS, another device) between the
commit and the retry, or a deletion, was never sent, and the phone kept a stale copy or a deleted item; a
Notes Change the phone then made under `Conflict` 1 was accepted over the unseen edit. Decided: only the
duplicate creation is suppressed. When the item's entry says more than the creation (a Delete, or a change
number other than the one the device's own Add left, from `own_changes`), the key is minted just under that
change, and the next Sync sends it. It is not sent in the retry's own answer: the schema puts `Commands` before
`Responses` in a Collection, so the device would be told of the ServerId before it learnt it. With the key under
the edit, a stale Change made at it is a Status 7 conflict as for any item the device holds, and a device that
has received the edit changes it freely. A deleted item whose tombstone the watermark-0 filter removed holds the
key at the one presented. The mirror of "a Change for an item the device does not hold is an Add" is also added:
an Add for an item the device created itself (its ClientId is recorded and the record says it holds it) is sent
as a Change (a GetChanges=0 Add left the key below it and the item came back as a second Add of the same
ServerId). It applies to tracked collections only, and not to a ServerId a MoveItems handed out: that one is
held without content and the destination's Add is the delivery ([MS-ASCMD] R289; the held-item tests pin it).
To reverse: remove `_changed_since_creation` and `hold_below` and the Add-to-Change branch in
`eas/commands/sync.py`; the retry then drops the entries and the key moves past them, as in 0.1.3.

## PD-20: a window pager reads one microsecond past its cursor, so a reversal mid-paging reconciles

The window cursor (`window_start`) is where the last pager stopped, and the two pagers stop at different
places around the same instant: narrowing (SoftDeletes, oldest first) stops AT the last date it sent, and
widening (Adds, newest first) stops one microsecond ABOVE the oldest date it sent (PD-18). A device that turned
the filter back while a pager was still paging (3 -> 0 after two pages of an 8 -> 0, or the mail equivalent)
met the other pager reading strictly beyond that cursor: the item or the run of equal dates it had just been
sent, or dropped, at the cursor was never offered again, so a Tasks folder of 13 completed tasks ended on the
phone with 11 and the server owing nothing. Decided: each pager reads one microsecond past the cursor on the
side the other one stopped on (`_exit_set` and `_exit_set_pim` from `boundary - 1 us`, `_backfill_set` and
`_backfill_set_pim` up to `boundary + 1 us`). That is safe for the same reason as PD-18: both only ever offer
items by what the device holds (a SoftDelete only for a held item, an Add only for one it lacks), so the
extra reach finds nothing in an ordinary crossing and exactly the interrupted tie group after a reversal.
A collection whose held record is untracked is seeded as before and is no worse off.

Amended (0.1.4): the tick only reaches the interrupted tie group. A narrowing is also the first to meet an
item the widening sent that is OLDER than where its backfill stopped: an item edited while hidden is a delta
Change, upgraded to an Add on the first page whatever its date, and the exit pagers (`_exit_set`,
`_exit_set_pim`) read nothing below the cursor, so after the reversal it was never SoftDeleted (a mail of 40
days stayed on a FilterType 3 phone; a Calendar event likewise). Decided: when the held record is
authoritative (`tracked`: the collection's rows were written for the key presented, not seeded from a guess),
the cursor is no floor for a narrowing: every held item below the new cutoff is SoftDeleted, oldest first,
paged at WindowSize. The floor stays for a seeded collection, where the record is the boundary's own guess.
Tasks cannot show it (a completed task has one horizon). To reverse: stop passing `authoritative` from
`_compute_synthetics`.

Not covered by the tick: a reversal whose new cutoff is exactly the interrupted cursor instant (the crossing
then looks finished). To reverse the tick: drop `_TICK` from the four readers in `eas/commands/sync.py`.

## PD-19: the Sync-level WindowSize limits all collections together, served in request order

[MS-ASCMD] makes the `WindowSize` that is a child of `Sync` a limit on the changes of ALL the collections,
and a collection's own `WindowSize` a limit on that collection; both must hold. It used to be only the default
of each collection (two collections under 2 sent 4 changes). Now a collection's limit is its own value, or
the Sync-level one when it has none, or 100; and the collections are served in request order from what is left
of the Sync-level one (`_ChangeLimit` in `eas/commands/sync.py`). Judgement calls: a collection the limit has
run out for is sent no changes, its Commands are still applied, and it is answered MoreAvailable when something
is pending (found by asking the store for one change); the answer moves its SyncKey on but holds its watermark
(as GetChanges=0 does), so the next request resumes it. A request that has one Collection (the phone's shape,
with its own WindowSize and none on Sync) behaves as before, as does one Collection under a Sync-level value
alone. A device that always lists the same busy collection first can starve the later ones for as long as that
one has changes; it only ever gets them in the same request, never lost. A group of changes sharing one change
number at the start of a collection's page is not split (PD-16), so when less is left than that group the request
carries more than the Sync-level value (see the known limit there). To reverse: make `_ChangeLimit.window`
ignore `left`.

## PD-18: a Calendar or Tasks window page is exactly WindowSize items; a run of equal horizons is cut anywhere

The window engine for Calendar and Tasks (`eas/syncwindow.py`) places an item by one instant, its horizon, and
its page cursor is an instant. To keep a page from splitting a group of items sharing one instant it used to
stretch the page over the whole group. All completed tasks share one horizon, so enabling "incomplete only"
over a Tasks folder answered WindowSize 2 with every completed task in one page (13 SoftDeletes seen), against
[MS-ASCMD] WindowSize. Decided: a page is exactly the budget, in (horizon, ServerId) order, and the cursor is
the horizon of the last item sent (inclusive, narrowing) or that plus one microsecond (widening, newest
first). That is safe because the engine only ever offers items by what the device holds: a SoftDelete leaves
the held record when the response is acknowledged and an Add enters it, so a page that re-reads the instant it
stopped on never repeats an item and never skips one. Email's backfill got the same cursor (the date plus one
microsecond) for the same reason: its next page used to start strictly below the last date and skipped the
rest of a run of equal dates. The alternative, a (horizon, id) pair in the stored cursor, would have changed
the cursor format for no gain while the held record exists. To reverse: restore the stretch (`_whole_groups`,
in the history of `eas/commands/sync.py`).

## PD-17: Sync `Conflict`: only an explicit 1 makes the server win (a deviation from the spec's default)

[MS-ASCMD] 2.2.3.34 says `Conflict` 0 means the client wins and 1 or an absent element means the server
wins. The handler never read it, so the client always won. Now a Change to an item whose change number is past
the SyncKey the client presented is, when the collection was told `Conflict` 1, not applied: item-scope Status 7
in `Responses`, and the server's version rides the same response (the delta is computed from the same key).
Delete and Fetch are not judged.

**Deviation.** A collection that was never given a `Conflict` stays CLIENT WINS, as before, where the spec says
the server wins. Reason: in the real iPhone recording `Conflict` 0 appears only in the Options of the email
collections; Calendar, Contacts, Tasks and Notes never carry one, including the Calendar Sync that carries a
Change. With the spec default every iPhone edit of an item the server or the Mac had touched since its key
(an organizer's meeting whose attendee tracking changed, an item edited on the Mac) would be answered Status 7
and the edit the user just made silently dropped; those are everyday flows (the device scenarios that pin
them failed exactly so). The last `Conflict` a collection was given is remembered in its cached options
(`conflict`), since an Options block is not repeated on every request.

"The server changed it" must not count the device's own changes: a Sync with GetChanges=0 or a paged one keeps
the key below what its Commands changed, and a replayed request presents the key from before them. The
collection keeps, in the same cached options (`own_changes`, no schema change), the change number each of the
device's recent Changes left on its item, only while a key the device may present is below that number, and at
most 500; the server's echo of a Change counts as the device's, and so does the device's own Add (the change
number the Add left on the item): a phone that Adds a note with GetChanges=0 holds a key below it, and a stale
Change to that note after a Mac edit is a conflict like any other. An item the device has no recorded version of
can conflict only if the key already covers it (it joined the folder at or before the key); a newer one is not
something the device can hold a version of. Any other change past the key counts, whoever made it; there is
no field-level merge.

The `Conflict` a request states is read before the SyncKey 0 (priming) return, as FilterType is, so one stated
only when the collection is primed governs the Syncs after it. A re-prime keeps the remembered `Conflict` unless
it states another, and drops `own_changes` (the device holds nothing then).

**Known limit.** An item the device is handed by MoveItems into this folder is held from that moment, but the
held record (`sync_held`) carries ids, not change numbers, so a Change to it before the device has synced it
is judged as "no recorded version" (client wins while the item is newer than the key). Covering it would need a
column on `sync_held`; not built.

To reverse (spec default): in `_conflict_guard` (`eas/commands/sync.py`) make a collection never told count as 1.
To reverse the Add rule: drop the `note_applied` call in `_apply_client_add` (and the `known is None` branch of
`_ConflictGuard.server_changed` goes back to the unconditional `added_to_folder_cn > watermark` skip).

## PD-16: a delta page ends before a group of equal change numbers that would straddle its limit

A move into the folder an item is already in (a new id, so its old id must stop resolving) stamps the old id's
tombstone and the new row with one change number, which the EWS Moved event pairs them by. The delta engine
ends a page at a change number and the next page reads strictly above it, so a page ending between the two kept
the Add and lost the Delete for good (found at EAS WindowSize 25 and EWS MaxChangesReturned 50 and 512).
Decided: `sync_folder_items` ends a page BEFORE a group of equal change numbers that would straddle `max_count`
(the group is the next page's first, `more_available` stays true), so a page is never longer than asked. Only a
group that starts the page and is itself longer than `max_count` is taken whole. The alternative, a second change
number for the new row, would have broken the pairing of the Moved event and the Add-versus-Change decision for
the new id. To reverse: drop the group handling in `store/sync.py` and give the row its own number in
`move_item`, re-pairing in `store/notifications.py`.

**Known limit.** That one exception makes a page longer than asked when the limit is smaller than the group: a
move within the folder (a Delete and an Add under one change number) asked for with a limit of one comes back
as two changes, in EAS (`WindowSize`) and EWS (`MaxChangesReturned`) alike, and under a Sync-level `WindowSize`
(PD-19) a collection left with one change gets the pair, so a limit of two across two collections can return
three. Both changes are kept together on purpose: splitting the group loses one of them for good. Meeting the
limit exactly needs a page cursor inside one change number (a change number and an id), which changes the
SyncKey and the EWS sync state; that is deferred until a client is seen asking for pages this small. The tests
at EAS `WindowSize` 25 and EWS 50 and 512 keep the pair from being split.

## PD-15: a folder subtree that crosses the IPM boundary is a Delete or an Add of every folder in it

A device sees the IPM subtree only (`sync_hierarchy(scope_fid=...)`, watermark and change numbers, no list of
what it holds). `move_folder` reparents the top folder and bumps only its change number, so moving a subtree
to the mailbox root and back gave the device an Update for the parent and nothing for the folders under it:
no Delete on the way out, and on the way back the parent an Update of a folder it had been told was gone and
the child nothing.

Decided: a move that changes whether the subtree is inside the IPM subtree (`store.service._cross_visible_subtree`)
gives every descendant a change number of its own (a Delete for each on the way out), and on the way in also
sets `created_cn` to it, for the top folder and each descendant (an Add for each). `created_cn` already means
"new to a device whose watermark is older". Side effects: EWS SyncFolderHierarchy decides by membership and is
unchanged except that a scope that still holds the subtree (`root`) sees one more Update for each descendant
of a folder moved across the boundary; an EWS notification reports the moved-in folders as Created, not
Modified. A device that did not sync between the move out and the move back is sent an Add for folders it
still holds. No schema change. To reverse: remove the call in `move_folder`.

## PD-14: an EAS rename moves the FileAs the old name gave, and only that one

An iPhone renames a contact by sending the first and last name and no FileAs ([MS-ASCNTC] lets the server
compute it). The EAS Change keeps a FileAs it does not carry (`keep_on_omit`), so a contact created over EWS
(which stores the FileAs it constructed) kept showing the old surname as FileAs and DisplayName to the Mac.

Decided: when the Change states no FileAs and a name part (first, middle, last, suffix, company) changes, the
stored FileAs is rebuilt from the new parts if it is exactly what the contact's own rule built from the OLD
parts: its stored `FileAsMapping` (`contactfields.compose_file_as`), else the default "Last, First" reading
(`effective_names`), the rule the EWS paths use (`contactfields.recomposed_file_as`). A FileAs somebody set to
something else, and any FileAs under the mapping `None` ("keep the string as written"), stay. If the new parts
leave nothing to build from, the row is dropped (the readers fall back to the parts). A contact with no stored
FileAs needs nothing: the EWS reads compute it from the parts. The cost is one case where a user typed exactly
the computed string and meant it to stay; the match is exact, so that is the only one. To reverse:
remove the call in `ContactsClass.update`.

## PD-13: a calendar item's reminder keeps its minutes while it is off

EWS has two fields, `ReminderIsSet` and `ReminderMinutesBeforeStart`; the store has one value, the minutes
(`eas:Calendar:Reminder`), whose presence is "set" and which is the only thing EAS serves. Both fields wrote
that one key, so the later directive of a request won: `ReminderIsSet=false` with 30 minutes came back armed
at 30 (minutes last) or with the minutes gone (flag last).

Decided: the two writes are staged apart and folded together once per request
(`fieldmaps.settle_calendar_reminder`, used by CreateItem and UpdateItem), so their order does not matter.
`ReminderIsSet=false` always wins; the minutes of an item whose reminder is off live in an EWS-only row
(`ews:calendar:ReminderMinutes`) and are what `ReminderMinutesBeforeStart` reads while it is off, as on
Exchange; a later `ReminderIsSet=true` arms the reminder with them (else 15). A write that states minutes and no
`ReminderIsSet` arms the reminder, as it always did (a client that only names a lead time means it on; we do
not know what every client sends to add an alert, and a silently dropped alert is worse); only a stated
`ReminderIsSet=false` keeps it off. A DeleteItemField of either clears the reminder and the kept minutes. EAS never
sees the extra row: an item whose reminder is off has no `Reminder`. Tasks and the other item types keep
their own, separate keys (`ReminderSet`, `ReminderTime`) and are unchanged. A reminder an EAS Change turns
off leaves any kept minutes as they were. To reverse: map both fields back onto the one key.

**Per occurrence.** An exception entry already said "alert off" as an empty `Reminder` (the empty `<Reminder/>`
EAS serves, [MS-ASCAL] 2.2.2.38), but the EWS reading treated an empty value as "inherit the series'", so
`ReminderIsSet=false` on one occurrence came back armed at the series' minutes and its own minutes were lost.
Decided: an empty `Reminder` in an entry is OFF (`fieldmaps.occurrence_reminder`, read by the EWS serializer and
by the UpdateItem settle, which therefore folds the pair for an occurrence exactly as for an item, in either
order). The minutes the occurrence keeps while off live in an EWS-only entry field, `ReminderKept`, which the EAS
Exception serializer's fixed tag list never serves. It is written only while the alert is off and the occurrence
has minutes of its own (not the series' own, which it follows); a stale one is emptied by a request that changes
the reminder (turns it on, states other minutes, deletes it), and left exactly as it is by one that does not
(a subject, a start, a location: 0.1.4, it used to be emptied by any write that did not itself turn the alert off,
so the occurrence came back on at the series' minutes); every other write stores the entry exactly as before.
A start moved by EWS keeps its entry and so its `ReminderKept`. Turning it on again restores its own minutes, else the series'. An EAS Change that
turns an occurrence's alert off or on writes `Reminder` as before. To reverse: read an empty `Reminder` as
"inherit" again in `_occurrence_values` and stop writing `ReminderKept`.

## PD-12: a finished task occurrence names the task it was filed from

Completing one occurrence of a repeating task files a finished copy (`DeadOccur`) and moves the task on.
A retried Sync Change must not file that occurrence twice, so the filing looked for an identical finished
copy in the folder: same class, subject and dates. Two different repeating tasks with the same subject and
dates ("Water the plants", two lists) therefore shared one history entry: the second completion was never
filed.

Decided: the copy stores the id of the task it was filed from (`eas:Tasks:_filed_from`, an internal row
nobody serves) and the match requires it. The retry de-duplication is unchanged for one task. Copies filed
before this change carry no such row and never match, so a retry of a completion made before the upgrade
could file a second copy; a retry comes within moments of the first completion, so this was left out
rather than guessing a source from subject and dates, which is the bug. To reverse: drop the `_filed_from`
test in `taskstate._already_filed`.

## PD-11: the web UI keeps its Inbox page warm, every minute, for users with a live session

The owner's webmail opened `/mail` in 0.1 s warm and 1.8 s (once 4.95 s) the first time after hours of quiet,
on a 1 vCPU, 927 MiB host with the server's memory partly in swap. Reproduced and measured before changing
anything, in a container built from the Dockerfile (`--cpus 1 --memory 350m --memory-swap 1500m`), one user,
8,550 messages in the Inbox, a signed-in session over HTTP; "hours idle" is the container's memory pushed to
swap through its cgroup's `memory.reclaim` plus the database's pages dropped from the page cache
(`posix_fadvise DONTNEED`); seven runs per condition. Warm: median 0.14 s, max 0.18 s. Cold: median 1.41 s,
max 1.95 s. Database pages dropped alone: 0.46 s; memory alone: 1.58 s. So the cost is mostly the process's
memory coming back from swap, not the database, and not one query: with timing wrapped round the stages a cold
`/mail` takes about 1,700 major page faults (the sidebar's query 0.4 s and the list's 0.25 s, against 12 ms and
68 ms warm; the rendering 0.13 s against 13 ms), spread over Python code, the heap and SQLite's pages. No
index or query change would remove that, and the list already reads from one covering index
(`tests/web/mail/test_list_cost.py`).

Decided: a small task in the web application (`web/core/warm.py`, with the mail app's part in
`apps/mail/warm.py`) that, once five seconds after start and then every `PYEXCHANGE_WEB_WARM_INTERVAL` seconds
(default 60; `0` turns it off; a `Config` built in code has it off), reads and renders the Inbox page exactly as
`GET /mail` does (the same `load_folder`, the same views, through `DbWork`, on the read-only engine) for the
users with a live session, at most three, most recently seen first, and throws the result away. It writes
nothing, never touches a session's `last_seen_at`, wakes no stream, logs at DEBUG only, and skips a round
while any call is in flight on the web's database threads. A session counts when it is valid and was seen in
the last seven days (a "keep me signed in" session lives for weeks; the first open after a weekend is the case
this is for, a month-old browser is not).

Measured after, same simulation, the container's memory pushed out and then one round (the cold round itself
takes about 1 s once, the next ones 0.15 s): the first `/mail` has median 0.27 s, max 0.39 s (cold without the
task: 1.41 s), under continuous mild memory pressure for four minutes with a round every minute 0.31 s against
1.10 s without. A round costs about 0.11-0.15 s of one CPU (0.2 % of a vCPU at one a minute), 0.5 MiB of heap
at its peak and keeps 14 KiB. What is left of the gap to a warm open (about 1.9x, not the 1.5x aimed at) is
what the round does not run: a request's trip through the HTTP listener, the middlewares and the response
write (a static file asked for right after a round still takes about 90 ms when everything is cold). Running
that too would mean a request to the server's own listener, which writes an access-log line (INFO) each time;
not done.

Why every minute: a round is cheap, and the point is that the pages stay in the kernel's active lists; the
kernel's own ageing on this host moves memory idle for minutes to swap. To reverse: `0` in the environment
(no code change), or lengthen it. To warm another app's landing page, add a builder to `WARMER_BUILDERS` in
`web/apps/__init__.py`.

## PD-10: a year no annual rule can say is said as its exact changes (Morocco 2026)

Every zone known by an IANA key does its arithmetic in the rules of the year of the instant (`zoneinfo`,
`content/calzone.py`), so it was always right in every year. What the wire says is another matter. The EAS
`TimeZone` blob and the 2007 `t:MeetingTimeZone` hold one annual rule (a standard and a daylight onset) and
stay as they are: for a year with more changes of the offset than that they keep the year's first two. The
EWS 2010+ `TimeZoneDefinition` and the iCalendar `VTIMEZONE` say a rule per run of years (0.1.0), which is
exact for every year that one rule holds. tzdata 2026 has two kinds of year it does not: Morocco 2026 (back
to +00 for Ramadan on 15 February, forward on 22 March, and back to +00 for good on 20 September: three
changes), and the West Bank from 2040 (two Ramadans in a year: four). Measured before the change, for
Africa/Casablanca every three hours of 2025 to 2027: the server's arithmetic had no wrong instant; the EWS
definition and the VTIMEZONE were one hour wrong from 20 September to 31 December 2026 (411 of 1460
samples of the year), the one-rule blob likewise (and further for an item of another year).

What is said now, for a year of more than two changes (`calzone.year_changes`; no other Windows zone has one
before 2040, a test pins that, so every other zone's output is byte for byte what it was):

* EWS: each constant spell of the year is a transitions group of its own holding one `t:Transition` to the
  period (the body 0.1.0 already writes for a run without DST; a period that comes again is the same group),
  and the top-level `t:Transitions` switch between them: a transition (or, after another run, an
  `AbsoluteDateTransition` at 1 January) to the spell in effect on 1 January, and an `AbsoluteDateTransition`
  to the spell each change goes to, at the wall-clock time of the change read in the offset before it (the
  convention of `t:TimeOffset`). The top level names only groups, the idiom of Exchange's own definitions and
  of 0.1.0: a client that resolves every top-level target as a group Id is not asked for more, and no
  top-level target of kind `Period` is ever written (a test pins that for every zone). No Exchange or Apple
  client was available to read it. Our own reader reads the year back as its first two changes, which is
  the year's blob.
* iCalendar: the year's observances are its onsets, those between the same two offsets sharing one
  (`DTSTART` the first, an `RDATE` each of the others), `X-PYX-YEARS` marking the year as before.

The tz data of the shipped image (`python:3.12-slim-bookworm`, pinned in the Dockerfile) is Debian's system
tzdata 2026f, which Python's `zoneinfo` prefers; it has the 20 September change. So does the `tzdata`
package of `uv.lock` (2026.3, IANA 2026c), which Python uses only when the system has no zone files. Both
pack Morocco with a negative DST (standard +01, the Ramadan spell and the new +00 as other offsets), a
development host with another packaging (Ubuntu's: standard +00, DST +01) gives the same offsets; the code
and the new tests look at offsets and never at the DST flag. A tzdata older than 2026c may not have the
change (the server is then right by its own data, which is wrong); `tzdata>=2026.3` in `pyproject.toml`
already asks for 2026c, and the image's own is newer.

Reverse: pass no `changes` (return `{}` from `year_changes`) and the year is one run with its first two
changes, as in 0.1.0; nothing else depends on it.

## PD-9: a 452 4.5.3 at RCPT starts new transactions on the same connection, within a budget

Microsoft 365 answers the RCPTs after the first of a transaction with `452 4.5.3 Too many recipients`.
RFC 5321 section 4.5.3.1.10 has the client send the message again, in a new transaction, to the
recipients that got it; the relay (`smtp/outbound.py`, `_further_rounds`) does so on the same connection,
for the smarthost and the direct-MX sender alike, while each round delivers to somebody. Judgement calls:

* Only a 452 whose enhanced code is 4.5.3 or absent starts a round. A 452 with another code (4.2.2
  mailbox full, 4.3.1 no storage) is about the recipient or the host, and a new transaction does not change
  it; it keeps the transient outcome and the queue's backoff, as every other 4xx does.
* At most 500 extra rounds (Exchange Online takes 500 recipients in a message, so even a far end that
  takes one RCPT per transaction gets a whole message in one attempt) and at most ten minutes for all the
  extra rounds of a connection (each command keeps its own 60 s timeout). What is left after either is the
  452 transient outcome. A message of many megabytes to many recipients at such a far end is sent once for
  each round: that is what the far end asks for; the cap on time bounds it.
* A round that makes no progress, a connection the far end closes, or a transaction it fails ends the
  rounds without raising: the recipients accepted before stay accepted (no duplicate, no false bounce),
  the rest stay transient.

Reverse: set `MAX_EXTRA_ROUNDS` to 0 in `smtp/outbound.py` (the previous behaviour: one recipient per queue
retry), or change `_too_many_recipients` to take other answers.

## PD-8: trusted forwarders are a per-user list, and the provider must vouch for the DMARC pass

Mail a user forwards here from an Outlook.com or Gmail account has its body rebuilt, so the original
sender's DKIM fails, and for a sender with `p=reject` DMARC fails and the message goes to Junk. The ARC
override cannot help (Outlook.com adds no seal of its own). The decision: each user lists, under
Settings -> Forwarded mail, the accounts they forward their own mail from, and a message goes to that
user's Inbox instead of Junk only when all of these hold, decided per recipient: it is in Junk for DMARC
alone (`fail` for one readable From domain, still Junk after the ARC override; never a temperror,
permerror, structural From fault, several From domains, spent time budget or an error); SPF passed for the
envelope sender; the envelope sender is an address on that recipient's list (same domain; the local part
equal, or equal followed by `+` and anything, which covers Gmail's `+caf_=` and Outlook.com's `+SRS=`); and
the envelope domain's provider (`mx.microsoft.com`, `mx.google.com`, or an operator pair from
`PYEXCHANGE_FORWARDER_PROVIDERS`) wrote `Authentication-Results` fields that all say `dmarc=pass` for the
From domain this server judged. rspamd's Junk verdict still wins.

*Why per user and not server-wide.* A server-wide "trust Outlook.com" would let anyone with an Outlook.com
address, or any sender whose mail Outlook.com relays, past DMARC for every user. A list the user keeps only
changes where that user's own copy is filed, and only for mail that really came through their own account
(SPF for its envelope sender passed, and the local part is theirs).

*Why EVERY provider field must pass.* A sender can put a forged `Authentication-Results: mx.microsoft.com;
dmarc=pass` on a message, but cannot remove the field the provider adds on arrival. If one field is not a
pass, the forgery sits beside a real fail; accepting "at least one pass" would accept it. A provider field
with no dmarc result, or with several of which one is not pass, fails the test as well. Only the exact
field name counts (not `ARC-Authentication-Results`, not `Authentication-Results-Original`), comments are
removed before the results are read, and `header.from` must be the domain DMARC judged here or its
organizational domain (Gmail writes the latter: From `lists.example.ac.uk` is `header.from=example.ac.uk`).

*What the trust rests on.* SPF for the envelope sender proves the message left the provider's own servers,
and the provider lets an account send only as itself: the consumer Outlook.com domains' SPF
(`spf2.outlook.com`) covers only Outlook.com's consumer servers, not Microsoft 365 tenants, and Gmail sends
only as the account or its verified addresses. An operator who adds a provider with
`PYEXCHANGE_FORWARDER_PROVIDERS` should know the same holds for it.

*Why no proof of ownership.* The list affects only the mailbox of the user who keeps it, so nobody else
gains anything from a wrong entry; a user who lists an address they do not control only weakens their own
Junk filtering. At most 20 addresses per user; a domain with no provider is refused, because the test above
needs a provider's word. Reverse: remove the `smtp.forwarders` evidence in `InboundHandler._deliver`; the
table `trusted_forwarder` can stay or be dropped (migration `d7a3c9e1f5b8`).

## PD-7: a read-state change is reported as t:ReadFlagChange only when the client provably holds the item

SyncFolderItems reports a change that moved only the read flag as `t:ReadFlagChange`, as Exchange does;
macOS Mail learns the read state of a calendar item filed in a mail folder only that way. Deciding that a
change is "only the read flag" rests on two things. First, the item SyncState carries a complete floor
next to the watermark (tag `i2`: epoch, watermark, folder, floor, clean bit): the watermark of the last
response that ended the range with no window, so "the client holds the content of every item as of the
floor". A continuation page keeps the floor it was given; priming starts at 0. A request with a
NumberOfDays, MaximumCount or MinimumCount window, or with a non-empty Ignore list, leaves changes
undelivered, so it never emits a ReadFlagChange and clears the clean bit, after which the floor does not
rise again for that state. Second, the marker is self-validating: `item.read_toggle_change_number` is set
to the number a read-only toggle takes, and `content_change_number` (the number of the last content
change) is trusted only while the two equal `change_number`; any other writer of `change_number` (a Core
UPDATE, a script, old code, a migration) invalidates it by construction, with no listener. A toggle counts
as read-only only when nothing else is pending in the session and no column or child row of the item was
flushed earlier in the same transaction without a number of its own. An associated (FAI) item and an item
a delegate may not see (private) are never a ReadFlagChange: a client on another SyncScope may not hold
the first, and the second would leak its IsRead. States issued before (`s1`, `i1`) decode with floor 0 and
a clean bit, and become `i2` in the response, so no client resyncs; a client that had used a window, an
Ignore list or another SyncScope on such a state may get one wrong ReadFlagChange after its next complete
sync (no Apple client does; checked against the captures). Numbers in a state must be ASCII digits up to
2**63-1, or the state is ErrorInvalidSyncStateData. Reverse: make `decode_item_sync_state` return
`floor_clean=False` for `s1`/`i1` states to treat old states as unclean (they then get a t:Update until
they re-prime), or delete the ReadFlagChange branch in `ews/operations/syncfolderitems.py` so every
change is a t:Update (Mail then loops on calendar items); the column stays harmlessly.

## PD-6: wrong second-factor codes leak from a bucket; downloads keep only listed types

Two security findings left open in the private history are fixed for the release. The web sign-in's
wrong-code count is a leaky bucket (ten wrong codes lock the code step, one is forgotten every eight
hours) instead of a fixed day that started again, which let nine guesses a day go on for ever; a few
typos a day still never lock, and no schema change was needed. The attachment download serves a stored
type as itself only when it is a listed document, archive, calendar, contact or media type, and
`application/octet-stream` otherwise, instead of refusing only the types it knew to be dangerous.
A third finding is fixed the way Exchange's default works: a Room mailbox books itself only for mail from
its own organization, and an invitation from outside on port 25 stays in its Inbox for a person.
The original choice to answer unauthenticated mail with Out-of-Office was superseded by PD-22.

## PD-5: the systemd install is a git checkout in /opt, and the ops tooling assumes that layout

Two ways to run the server ship: Docker (the recommended one) and systemd. For systemd, the code lives in
`/opt/pyexchangeserver` (a git checkout, owned by root, read-only to the server), the state in
`/var/lib/pyexchange` (the account `pyexchange`), the configuration in `/etc/pyexchangeserver`, database
copies in `/var/backups/pyexchangeserver`. The deploy and rollback tools move that checkout to a release
and back, with the database copy, migration and smoke test they already had; every path and unit name is
a setting in `/etc/pyexchangeserver/ops.env`. A front-door reverse proxy is optional and nothing in the
tooling depends on a particular one. Reverse: the tooling's defaults are in `deployment/ops/lib.sh` and
`deployment/ops/pyxops/common.py`.

## PD-4: the server's address is published in one place

The DNS records the setup wizard and the admin panel ask for put the server's IPv4 and IPv6 addresses only
at the mail host (`mail.<domain>` A / AAAA). The webmail name becomes a CNAME to the mail host, like
autodiscover already was; SPF names the mail host (`v=spf1 a:mail.<domain> -all`) instead of listing the
addresses; extra domains point at the primary's mail host by MX, CNAME and SPF. Moving the server then
changes the mail host's two records and the provider's reverse DNS, nothing else. Records in the earlier
form (A / AAAA at the webmail name, `ip4:` / `ip6:` in SPF) still pass, with a note. Reverse: restore the
address records in `adminops/dnscheck.py:expected_records`.

## PD-3: the personal-information scan keeps its real terms outside the repository

`scripts/pii_scan.py` has two parts. The generic checks (host names and e-mail domains outside the reserved
names, public IP addresses outside the documentation ranges, home-directory paths, private keys and
well-known token formats) need no secret and will become a test that guards the tree. The term check reads
a private list of the names it must never find; that list is not in the repository, because a list of
forbidden names is itself the information. Dotted quads of small numbers (`3.1.4.1`) are reported as
likely specification section numbers, not as addresses.

## PD-2: the Microsoft protocol specifications are linked, not copied

The 136 Open Specifications PDFs the code was written against are listed in `docs/protocol-specs.md`, with
the release used and Microsoft's link. Microsoft's notice lets an implementation distribute portions of
them and their schemas, not the documents; the schemas under `tests/schemas/` stay (MIT, from the Interop
test suites). Reverse: none needed; the list says which release to download.

## PD-1: a fresh history, one first commit

The public repository starts from a snapshot of the private tree (`git archive`, no history). Work happens
as local commits, which are squashed into a single first commit before the first push; the checks of the
release run on that exact commit. Author: "pyexchangeserver". Licence: MIT.
