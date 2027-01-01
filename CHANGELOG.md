# Changelog

If you're upgrading, read the notes for every release since the version you're running.
Start with the **upgrade actions** and [make a backup](docs/operations.md#4-backups).
The [upgrade guide](docs/operations.md#6-upgrading-and-rolling-back) covers Docker and systemd.

We follow [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/). Before 1.0, a minor release may change behaviour.

## [Unreleased]

## [0.1.8]

Mail is now on the disk before the server confirms it, so a power cut no longer takes any back. In
webmail, what you see in a message is what goes out: every file, every address and every word, also
when a file is still uploading, the connection drops or the draft was begun on your iPhone. Replies
to people at Microsoft 365 and Outlook.com join their conversation. This release changes no database
tables, so rolling back to 0.1.7 needs only the earlier image or tag.

**Upgrade action on Docker, if you want alerts on your phone.** The server now sends alerts of its
own and needs the address you gave the monitor. The new `compose.yaml` hands it
`secrets/monitor.env`, so run `docker compose up -d` once after updating. If you maintain your own
`compose.yaml`, first add [the lines from the guide](docs/install-docker.md#alerts-on-your-phone).
Without them the server runs as before, and only the monitor's alerts arrive.

**Upgrade action on systemd: refresh the maintenance tools.** This release changes them. Install them
again from the new release before you deploy it, as
[the upgrade guide](docs/operations.md#systemd-pyx-deploy-and-pyx-rollback) says. The new monitor
alerts at once when the stored certificate is damaged. The old one says nothing then, and may advise
a restart, which would take the server down.

### Fixed

Mail, certificates and alerts:

- Mail is on the disk before the server confirms it, and so is every other change. Before, a power
  cut or a reset of the machine could take back the last half minute. The senders didn't send that
  mail again, and the iPhone and the Mac silently skipped the messages that came next.
  A full disk no longer makes the server confirm a change it couldn't store.
- Mail with a very long line now arrives. Some newsletters are written that way, and so are long
  threads from Outlook. The server refused them for good, and only the sender heard of it. A
  message that is refused for its size now leaves a line in the log.
- A renewed TLS certificate is stored only if the server can start with it. A download that broke
  off could leave a damaged certificate, and the next start failed. The running server now
  replaces certificate files that are damaged or gone, and so does `tls-order`. If it can't, the
  monitor alerts at once and warns you not to restart.
- Replies to mail from Microsoft 365, Outlook.com and services that use Amazon SES now join the
  conversation in the other person's mail program. A reply from webmail, an automatic reply or a
  rule's reply used to start a new one there, and so did forwarding from a phone.
- Mail from some versions of Outlook now stays in one conversation. If its server delivers a
  message twice, you get it once.
- Names with accents, or in Chinese or another script, now appear as names above a quoted
  message, at the top of a forward and in webmail's **From** menu. They used to read
  `=?utf-8?b?...?=`.
- A mail begun on the iPhone or the Mac and sent later from webmail, or by an EWS program, has the
  date it was sent. It used to have the date it was begun, and landed far down in the recipient's
  list.
- Nobody outside can cancel or move a meeting in a colleague's name by writing your domain in
  another way. Such a message is now filed as ordinary mail and leaves the calendar alone.
- Marking hundreds of messages as read on the Mac no longer holds up your other devices for long.
  For 500 messages they wait two to three seconds, not ten.
- When you choose another of your addresses as the sender of a draft on the iPhone, webmail and the
  Mac use it too.
- An EWS program can no longer send a draft that names somebody without an address. It gets an
  error, and the draft stays. Before, the mail went to the others only.
- A search in the server's directory from the iPhone or an EWS program finds people by first and
  last name in any order.
- On Docker your phone now hears when an admin opens **Admin** from a new address, when an account
  is created, when a role, an alias or a domain changes, when an admin resets a password and when a
  rule starts to send mail. The guide promised most of this, but only the monitor's alerts ever
  arrived. An alert that can't be sent now leaves one warning in the log, on systemd too.
- Changes made with `pyexchange-admin` are now reported like those made in **Admin**: a new role,
  new accounts, alias changes, and a password reset to the user concerned. Accounts you create
  while still setting up the server aren't reported.
- Admins now get a notice when somebody adds or turns on a rule that sends mail. It names the
  account, the rule and where the mail goes. Before, only the mailbox's owner was told, and someone
  who had taken over the account could delete that.
- The setup now shows how to turn on alerts, health checks and backups on Docker, and **Admin →
  Backups** the alerts and the backups. The setup used to say that alerts weren't available there.
- On systemd, **Admin** no longer says that the helper isn't running when a log is long or when
  the helper refuses a request. It shows the log, or the reason.

Writing mail in webmail:

- A message no longer goes out without a file it shows. If a file was still uploading, was too big
  or had failed, **Send** said "Message sent" and left it out. Now **Send**, **Send later** and
  **Save** on closing wait for uploads, and if a file isn't attached, the message stays open and
  names it. The notice about such a file stays in the list, in red, until you remove the file or
  attach it again.
- A file you remove from a message is no longer sent all the same. A forward that is too large no
  longer goes out without the files that don't fit.
- Webmail says "Message sent" only for the mail that went. A copy of a draft, or a sent mail you
  moved back to Drafts, is now sent. If the connection drops while you send and you change the
  text, webmail tells you that an earlier version has gone and keeps the new one.
- The same for **Send later**: if the connection drops, the message is scheduled once, for the time
  you chose last. If you change the text, you can cancel the version that waits right there.
  Before, both could go out.
- What you write while a file uploads is saved, and no longer lost when you close the message. It
  is also saved when you lock the phone or switch to another app. The browser asks before you leave
  while a file is uploading or a message is being sent.
- The message you're writing stays on the screen when you open a folder, even with a double click,
  when you close **Scheduled** and when you go **Back** in the browser. Before, it could vanish
  without a word, and its text was only in **Drafts**. On a phone, where it covers the page, **Back**
  closes it and asks whether to keep it.
- When a draft was changed on another device, webmail waits for your answer. Before, its next
  automatic save wrote over what you had written on the phone. It no longer asks when only its own
  last answer was lost.
- **Don't Save** no longer deletes a draft you had saved yourself, or one that was changed on
  another device in the meantime.
- After you send a draft, webmail no longer shows it beside the list as "not sent". After a save,
  it shows the new text.
- Photos in the text of a draft from the iPhone or the Mac no longer vanish when you change the
  draft. If you change nothing, they stay where they are.
- A draft that was signed on another device goes out as it was signed. If you change it, your
  changes are sent and the signature is removed. An encrypted draft can be sent from webmail but
  not changed. Before, webmail took your changes and sent the old text.
- A forward brings the photos in the text of the original along, as files you can take off. Before,
  they were lost without a word. It keeps its files when you archive, move or delete the original
  while you write. If they are gone for good, **Send** says so. The original is marked as replied
  or forwarded wherever it is by then.
- **Reply**, **Reply All** and **Forward** work on invitations and on answers to them. A forwarded
  invitation is an ordinary mail that invites nobody. Its calendar file goes along if it has one.
- **Reply** and **Reply All** on a mail you sent yourself go to the people it went to, from the
  address you sent it from, in whatever folder it is. Before, the answer came from your main
  address, and outside **Sent** it went to yourself.
- The address you type in **To** is the one that gets the mail. Before, Tab or Enter after
  `ann@example.net` could put Joann into **To**, because her address contains it. The highlighted
  suggestion is the one Enter takes, and the arrow keys still pick any other.
- Suggestions for recipients and meeting guests now find people by first and last name together, and
  names with accents in small or capital letters. People whose name begins with what you type come
  first. Contacts you deleted on the iPhone are no longer offered.
- Names keep their commas and colons. "Moor, Ben" went out as "Moor Ben", and "10:30" as "30". A
  contact filed as "Moor, Ben" is now addressed as Ben Moor.
- Addresses pasted into **To**, **Cc** or **Bcc** from several lines or from spreadsheet cells
  become one person each, with the names beside them. They used to end up as one red entry.
- A name in **To**, **Cc** or **Bcc** that isn't an address yet stays in the draft, in red. Webmail
  used to drop it without a word, also from a draft begun on the iPhone. An address with a stray
  dot, such as `ben@example..com`, is red as well.
- Webmail works better with Chinese and Japanese input. The Enter that takes over a word no longer
  adds a recipient, and the Escape that takes it back no longer closes the event editor and loses
  what you typed. A contact is found by the whole name as people write it, without a blank.
- **Bold**, **Italic**, the lists and **Quote** can be switched off again, and the buttons show what
  is on where the cursor is.
- In dark mode you write on a light sheet, as the reader shows mail, so dark letters in a quoted
  message can be read. Words copied from Calendar or Contacts no longer reach the recipient on a
  dark bar.
- Files keep names with a quotation mark or several semicolons, and web pages saved from Chrome or
  Edge (`.mhtml`) can be attached. Cells pasted from a spreadsheet no longer bring the notice that
  pasted images aren't supported.
- A webmail tab no longer keeps every message you have written in memory until you close it.

## [0.1.7]

One refusal from another mail server can no longer stop everybody's outgoing mail, and the
buttons in webmail now act on the messages you ticked. This release also fixes repeating events,
invitations to single days, dates at the ends of the calendar and large contact photos. It
changes no database tables, so rolling back to 0.1.6 needs only the earlier image or tag.

### Fixed

- Setting an end date on a repeating event in webmail or on the Mac no longer brings back days
  you deleted or undoes days you changed. Events on every second weekend stay on the same
  weekends. An event on the last day of the month now says so on the iPhone and in webmail.
- An invitation that only says "every week", as Apple's calendars write it, now tells the iPhone
  and the Mac which day it repeats on. Editing such an event on the iPhone no longer brings back
  days you deleted. An event that is already on a device is corrected when it next changes.
- An invitation to single days of someone's series now gives you an event for each day. A day
  the organizer moves is moved, and answering or cancelling one day leaves the others alone.
  If you are invited to the whole series later, those days keep your answers, and files you
  added to them move to the series. Forwarding one of these days from a phone no longer invites
  people to the whole series.
- Accepting a day you declined earlier puts it back on your calendar. If you accept a changed day
  from Junk or a folder of your own, your calendar now shows its new time.
- A message about one day of a series that arrives late no longer undoes a newer one.
- An invitation dated at the very ends of the calendar no longer stops an iPhone or a Mac from
  syncing. If the server can't read an item for any other reason, it logs the error, leaves
  that item out and delivers the rest of the folder.
- An oversized calendar file no longer holds up incoming mail. The message arrives as
  ordinary mail.
- Editing a contact on the iPhone keeps a large photo set on the Mac. A photo removed in
  webmail or on the Mac now disappears from the iPhone too.
- One refusal no longer stops all outgoing mail. When another server refused a message with text
  in an old character encoding, that message and everything queued after it stayed in the queue,
  for every user, even after a restart. The sender now gets the refusal as a report, and the
  other mail goes out.
- In webmail, the buttons over ticked messages (Archive, Trash, Flag, Junk, Mark as Read) now
  work. Before, they did nothing, or took the message you had open. A double click, or a key
  held down, counts once.
- **Select All** in webmail no longer takes a conversation you unticked. Its older messages
  stayed selected and were moved or deleted with the rest. A ticked conversation that gets a new
  message is now taken out of the selection, so you don't delete a message you haven't seen.
- Moving, deleting or flagging one search result, draft or flagged message in webmail no longer
  takes its whole conversation along, and opening it marks only that message as read. The question
  before you delete something from Trash now counts every message that will go.
- Holding down Enter in the web apps no longer answers the question it opens. Keeping the key down
  on **Delete Folder** a moment too long deleted the folder and its mail without asking. Clicking
  the button in such a question twice no longer ends on a "Not found" page.
- Pressing Enter in the subject line in webmail no longer sends the mail; it takes you to the
  message. Enter in the comment on an invitation no longer accepts it, and Enter in the event
  editor no longer sends the invitations it is asking you about.
- Incoming mail is no longer refused when the sending server adds `AUTH=` to its `MAIL FROM`
  command, as Microsoft's servers sometimes do. This affected servers that offer sign-in on
  port 25, and mail servers that send through an account here.
- A sender's DMARC policy is now followed when it is written in capitals (`p=REJECT`). Mail
  forging such a domain goes to Junk. The DNS check under **Admin** goes by the same rules for
  your own domain's record.

## [0.1.6]

Webmail has a new look on phones and computers, and **Settings** now holds your date
and time preferences. The guides were rewritten around common tasks. This release
changes no database tables, so rolling back to 0.1.5 needs only the earlier image or tag.

### Changed

- Webmail has new navigation, phone layouts and shortcuts for writing mail, adding contacts
  and creating events. It follows your light, dark and reduced-motion preferences.
- Open **Settings** to change the time zone, clock and start of the week across web apps.
  The same choices remain available in Calendar. **App settings** takes you to individual
  apps. Admins can still manage the server separately under **Admin**.
- The [first mailbox guide](docs/getting-started.md) walks through an iPhone and Mac setup
  and a meeting invitation test. Updated guides cover installation, recovery and testing.

## [0.1.5]

**If you use two-step sign-in, update every device after upgrading.** Your usual password
still works in webmail. Each phone, Mac and SMTP client needs its own app password.
Administrators should also check the ports clients use to send mail.

### Security

* **Upgrade action for two-step accounts.** Create [app passwords](docs/operations.md#app-passwords)
  in webmail for existing ActiveSync, EWS, Autodiscover and SMTP clients after upgrading.
  Password changes and two-step resets revoke all app passwords.
* The inbound SMTP listener keeps AUTH off by default. Move clients to 587 or 465.
  A bare development server binds to loopback. Check custom listener and proxy settings before upgrading.
* External Out-of-Office replies require an aligned SPF or DKIM pass for the From domain.
* The standalone capture tool filters credentials and writes private transcripts. Mail content may remain.
* Docker backup instructions keep private keys outside the checkout. Regenerate the optional Rspamd
  password if you copied the old shell expression into `.env` (see [the guide](docs/install-docker.md)).

## [0.1.4]

Changing how much mail or calendar history your phone keeps now clears older items
more reliably. A retry after a lost connection picks up edits and deletions made on
another device. Editing one meeting in a series also preserves its own reminder time.

<details>
<summary>Sync and reminder fixes, each reproduced on 0.1.3</summary>


* EAS Sync, mail and Calendar: narrowing a FilterType back mid-paging no longer leaves an older item on
  the phone. An item edited while hidden is sent as an Add by the widening's first page and may be older than
  where its backfill reached; the narrowing only looked for items from that cursor on, so it stayed (24
  SoftDeletes, and the 40-day-old message kept, where a fresh device has 1). When the server's record of what
  the device holds is exact, every held item below the new cutoff is now SoftDeleted. See `docs/decisions.md`
  (PD-20).
* EWS UpdateItem on one occurrence: an unrelated edit (subject, start, location) no longer discards the
  minutes an occurrence keeps while its alert is off. The occurrence used to report off at the series' 15
  instead of its own 30, and turning it on again armed 15. A request that changes the reminder still replaces
  them. The phone is unaffected (still the empty `<Reminder/>`). See `docs/decisions.md` (PD-13).
* EAS Sync Add: a retried Add (same SyncKey and ClientId, after a lost response) no longer hides an edit or a
  deletion made on the server in between. The retry still answers the original ServerId with Status 1 and
  creates nothing, but the key it mints stays under the change, and the next Sync sends the Change or the
  Delete (the phone kept a stale copy or a deleted item before, in Mail drafts, Calendar, Contacts, Tasks and
  Notes). A stale Notes Change under `Conflict` 1 then answers item Status 7 instead of overwriting the edit.
  An Add the server would send for an item the phone created itself (a GetChanges=0 Add) is now sent as a
  Change, not as a second Add of the same ServerId. See `docs/decisions.md` (PD-21).

</details>

## [0.1.3]

Switching a sync filter back while the phone was still catching up could leave gaps
in mail, events and tasks. This release fixes those gaps and keeps reminders for one
meeting separate from the rest of a series.

<details>
<summary>Fixes reproduced on 0.1.2 and a known limit on the number of changes in one response</summary>


* EAS Sync, mail, Calendar and Tasks: turning a FilterType back while its backfill or SoftDelete paging is
  still going no longer loses the items the first pager had already sent at its cursor (13 completed tasks
  went to 11 on the phone and the server owed nothing; for mail, and for a run of equal dates, the same).
  A reversal now reconciles against what the device holds. See `docs/decisions.md` (PD-20).
* EAS Sync, mail: a FilterType change whose response was lost no longer loses what it owed. When the
  device retried with its previous SyncKey and the new mail alone filled the page (25 arrivals at
  WindowSize 25), the key minted carried the cursor of the lost response, so the Adds (widening) or
  SoftDeletes (narrowing) the change owed were forgotten for good. The key now carries the boundary of the
  key the device presented.
* EAS Sync `Conflict`: a note, event or contact the phone Added itself (with GetChanges=0, so its key stays
  below the Add) is a version the phone holds: when the server then changes it, the phone's stale Change under
  `Conflict` 1 answers item Status 7 and the server's version comes down, instead of overwriting the
  server's edit. A `Conflict` stated only in the SyncKey 0 Sync is remembered for the Syncs after it, and kept
  over a re-prime that does not state one. See `docs/decisions.md` (PD-17).
* EWS calendar: turning the reminder off on one occurrence of a series (`ReminderIsSet` false on the
  occurrence) now takes effect: `GetItem` reported it still armed at the series' minutes, and turning it on
  again lost the occurrence's own minutes. The occurrence keeps its minutes while off, as an item does, in
  either order of `ReminderIsSet` and `ReminderMinutesBeforeStart`; the series and the other occurrences keep
  their alert, and the phone is told the same empty `Reminder` as before. See `docs/decisions.md` (PD-13).
* Documented a known limit of EAS and EWS paging (`docs/decisions.md`, PD-16 and PD-19): a move within a folder
  gives its Delete and Add one change number and they are never split across pages, so a limit smaller than
  that pair (a WindowSize or MaxChangesReturned of 1, or a Sync-level WindowSize with one change left) returns
  both. Unchanged behaviour; a cursor inside one change number is deferred.

</details>

## [0.1.2]

A failed sync now rolls back earlier changes from the same request. Recurring meetings
keep their length when moved, completed tasks stay complete, and renaming a contact
preserves a custom filing name. Phone sync also avoids repeated wake-ups for changes
outside the selected date range.

<details>
<summary>Sync, calendar, task and contact fixes, each reproduced on 0.1.1</summary>


* EAS Sync: a request that fails as a whole (a root-level Status, such as 4 for a bad FilterType in a later
  collection) no longer keeps what its earlier collections did. The collections run in one savepoint that the
  error rolls back, with the mail their commands queued; the client is told the request failed and nothing
  of it happened.
* EAS Ping: a Calendar or Tasks folder whose only changes lie outside its FilterType window (a calendar of
  past events at "2 weeks", a Tasks folder of completed tasks at "incomplete only") no longer wakes Ping for
  ever with nothing for the Sync to send; Ping counts what the Sync would send, as it already did for email.
* EAS and EWS paging: a page of changes never ends between the Delete of an item's old id and the Add of its
  new one (a move into the folder it is already in gives both one change number); the Delete is no longer
  lost, which left the old item beside its replacement. The page ends before such a pair instead, so it
  never holds more than the client asked for. See `docs/decisions.md` (PD-16).
* EAS: an item moved with MoveItems into a folder the phone had set up but not yet synced, and then deleted
  elsewhere, is deleted on the phone too (it kept a copy that no longer existed); Ping wakes for it.
* EAS Sync `Conflict`: a collection that states `Conflict` 1 now gets the server's version when the server
  changed an item after the client's key (the client's Change answers item Status 7). 0, and no `Conflict`
  at all, keep the client's edit as before: the iPhone states `Conflict` only on email, and the protocol's
  default would drop its calendar, contact and task edits whenever the server or a Mac had touched the item.
  See `docs/decisions.md` (PD-17).
* EAS sync window: widening the email window no longer skips a message that shares its exact time with the
  last one of a page; a lost response to a Sync that changed the FilterType is answered again with the same
  SoftDeletes or Adds when the phone replays it; a page full of changes says `MoreAvailable` while older
  mail is still owed. A Calendar or Tasks window page holds exactly `WindowSize` items (13 completed tasks
  came in one page of 2), and a `WindowSize` given for the whole Sync limits all its collections together,
  as [MS-ASCMD] says; one collection with its own `WindowSize` (the iPhone) is unchanged. See
  `docs/decisions.md` (PD-18, PD-19).
* EWS calendar: an occurrence moved twice by its start alone keeps its length (it could end before it
  started, and the phone and the Mac showed different times); an edit of one occurrence that would end
  before it starts is refused, as an edit of a whole event is. An edit that states both ends is stored as
  stated.
* EWS reminders: an event created or updated with `ReminderIsSet` false and a `ReminderMinutesBeforeStart`
  stays without an alert, in either order; the minutes are kept for when it is turned on again, as Exchange
  keeps them. Minutes given without `ReminderIsSet` still set the alert. See `docs/decisions.md` (PD-13).
* Tasks: deleting one finished occurrence of a repeating task deletes it (it reopened it, leaving two open
  tasks); two repeating tasks with the same subject and dates each keep their own finished copy; a
  completion date stated in the same update as Status=Completed is kept (the server's clock replaced it, and
  a task that regenerates counted from the wrong day). See `docs/decisions.md` (PD-12).
* Contacts: renaming a contact on the phone also renames its "File as" and display name on the Mac when those
  were the ones the old name gave; one typed by hand stays. See `docs/decisions.md` (PD-14).
* Folders: a folder moved out of the folders a phone sees (to the mailbox root) and back reappears on the
  phone with every folder under it; before, only the top one came back. See `docs/decisions.md` (PD-15).

</details>

## [0.1.1]

Webmail opens faster after a quiet period on a small host. You can tell the server
which accounts forward your own mail here. The update also improves mail authentication
during DNS outages, delivery to large recipient lists and time zones with unusual
clock changes.

<details>
<summary>Measurements, settings, database migration and delivery behaviour</summary>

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

</details>

## [0.1.0]

The first public release brought the five built-in Apple apps together under one Exchange
account, with webmail, an admin panel and a setup wizard for Docker or systemd.

<details>
<summary>Protocols, deployment options and features available at launch</summary>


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

</details>
