# Decisions

Judgement calls made while preparing the first public release, newest first. Each says what was decided,
why, and how to reverse it.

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
its own organization, and an invitation from outside on port 25 stays in its Inbox for a person. One
behaviour stays as decided and is documented in SECURITY.md: Out-of-Office answers the From address of a
sender that authenticated nothing, as Exchange does.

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
