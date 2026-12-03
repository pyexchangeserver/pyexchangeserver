"""The phases of an edit of a draft's files over EWS -- what CreateAttachment and DeleteAttachment
share.

A draft's MIME is its rows composed (:func:`pyexchangeserver.compose.refresh_mime`): every file
read and base64-encoded again. CreateAttachment and DeleteAttachment did that inside the request's
write transaction, once for each file they added or took off, so the database's one write lock was
held for as long as a draft of megabytes takes to compose (0.6 s at 10 MiB of files on a quiet box,
2.5 to 2.8 s in a test pass, with every other writer waiting for it). Each now
runs in the three phases of the other sends, as the
web's upload and removal of a file do (``web/apps/mail/drafts.py``):

* READ (the operation's read step, a read-only session, short): which drafts the request edits and
  what each will weigh, from the columns' lengths and the header block of the stored MIME alone
  (:func:`plannable`, :func:`weigh`). Nothing large is read.
* LOAD: the request takes its large-message slot, waiting for it if it must, with no transaction
  open, and only then reads each draft as a :class:`~pyexchangeserver.outgoing.DraftSnapshot`
  (:func:`read_snapshot`): the rows, the files (those a removal takes off are not read), and the
  header block of the stored MIME, which is all a composition reads of the MIME it replaces.
* COMPUTE (no session at all): the draft's new MIME, composed from the snapshot with the files
  added and taken off (:func:`plan_adding`, :func:`plan_removing`). Everything the operation does
  that is whole-message work happens here, once, however many files the request names.
* COMMIT (the handler, a short write transaction): the draft is found again and :func:`stands`
  says whether it is the draft the plan was made for. If so the MIME is stored as it is, with the
  rows and the change numbers, by one write of the item
  (:class:`~pyexchangeserver.compose.PlannedEdit`). If not, the request does what it always did,
  in the transaction: it composes the MIME from the rows as they are, and says so in one INFO
  line.

**What a plan is for, and when it does not stand.** The plan is for the draft as it was read: its
change number (every change to a draft, its rows and its files included, stamps a new one, and so
does a move out of Drafts) and the primary address of the mailbox's owner (the From of a draft with
no originator row). Another request that edited, sent, moved or deleted the draft in between is
met as it would have been had it come first: a draft that is gone is ErrorItemNotFound; one that
changed is composed again from the rows as they are. EWS never compared the ChangeKey a request
names (CreateAttachment's ParentItemId and DeleteAttachment's AttachmentIds carry none that is
read), so there is no stale-ChangeKey answer to give, and none is added: a request is answered as
the code before answered it at that point.

**Rights.** Neither operation asks for more than the mailbox it acts on, which the transport
resolves in both phases (the principal's own, or the target of an authorized
ExchangeImpersonation); a plan is for an item of that mailbox, found by the ids of the request.
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field, replace

from sqlalchemy.orm import Session, sessionmaker

from ... import outgoing
from ...compose import can_recompose, is_unsent_note, refresh_mime
from ...outgoing import DraftAttachment, DraftSnapshot
from ...smtp.submission import HUGE_SEND_BYTES
from ...store import Item, Mailbox
from ...store.blobstore import Mime

logger = logging.getLogger(__name__)

#: How many bytes of drafts one request has planned together before its transaction opens. A plan
#: holds the draft's new MIME until the commit, and a DeleteAttachment may name files of as many
#: drafts as the mailbox holds, each as large as the server takes: planned all at once they would be
#: many times what one edit costs. So from the second draft on, one is planned only while the drafts
#: together stay under this (:mod:`.senditem`'s ``PREPARED_TOGETHER_BYTES`` is the same rule and the
#: same number); the others are composed one at a time inside the transaction, when their turn
#: comes, as every draft was before.
PLANNED_TOGETHER_BYTES = HUGE_SEND_BYTES


@dataclass(frozen=True, slots=True)
class DraftPlan:
    """What the compute step made of an edit of a draft: its new MIME.

    ``change_number`` is the draft's when it was read and ``owner_address`` the primary address of
    the mailbox's owner then; the plan is for that draft and no other state of it
    (:func:`stands`). ``mime`` is the draft's MIME composed from the files the edit leaves, and
    ``cut`` the same bytes cut at their blank line with the body hashed: made here with no session,
    so that the flush that writes the row under the lock hashes
    nothing."""

    change_number: int
    owner_address: str
    mime: bytes
    cut: Mime | None = field(default=None, compare=False, repr=False)


def plannable(item: Item) -> bool:
    """Whether adding a file to ``item`` or taking one off it rewrites its MIME from its rows: an
    unsent note (a mail message in Drafts or the Outbox) whose stored message is not signed or
    encrypted. The condition :func:`pyexchangeserver.compose.attach_to_draft` and
    ``detach_from_draft`` (``touch="if_refreshed"``) rewrite under; the header block of a large
    MIME is read a piece at a time, never the message."""
    return is_unsent_note(item) and can_recompose(item)


def weigh(session: Session, item: Item, *, extra_files: int = 0) -> int:
    """About how large the message will be once ``extra_files`` more bytes of files are in the
    draft: :meth:`~pyexchangeserver.outgoing.DraftSizes.wire` of its columns' lengths, which is what
    its large-message slot is sized by. No blob is read."""
    return outgoing.draft_sizes(session, item.id).wire(extra_files=extra_files)


def read_snapshot(
    reader: sessionmaker[Session], item_id: int, *, without: Collection[int] = ()
) -> DraftSnapshot | None:
    """The draft with this ``id`` as plain data, read through a read-only session of its own that is
    closed before anything is composed: its rows, its files and the header block of its stored
    MIME (``head_only``: all that a composition reads of the message it replaces, so that a MIME of
    megabytes is not loaded). The files with the ordinals in ``without`` (those a removal takes
    off) are not read and not in it: it is the draft as it will be. ``None`` if the draft has gone
    since it was weighed: the commit answers for it."""
    with reader() as session:
        item = session.get(Item, item_id)
        if item is None:
            return None
        return outgoing.read_draft_snapshot(session, item, head_only=True, without=without)


def next_ordinal(snapshot: DraftSnapshot) -> int:
    """The ordinal the next file of the draft is given: one more than the highest there is (no row
    left: the first). A removed ordinal is not given again while a higher one is held, as
    ``store.insert_attachment`` has always allocated it."""
    return max((a.attach_number for a in snapshot.attachments), default=-1) + 1


def _composed(snapshot: DraftSnapshot, files: tuple[DraftAttachment, ...]) -> DraftPlan | None:
    """The plan for ``snapshot``'s draft with these files, composed as ``_rewrite_draft`` composes a
    draft it has changed the files of: ``None`` if that would not rewrite its MIME at all."""
    draft = outgoing.draft_from_snapshot(replace(snapshot, attachments=files))
    if not (is_unsent_note(draft) and refresh_mime(draft.folder.mailbox, draft)):
        return None
    mime = draft.mime_blob
    assert mime is not None
    return DraftPlan(snapshot.change_number, snapshot.owner_address, mime, Mime(mime))


def plan_adding(snapshot: DraftSnapshot, added: Sequence[DraftAttachment]) -> DraftPlan | None:
    """The plan for the draft with ``added`` among its files (their ordinals are theirs to carry:
    :func:`next_ordinal` and one more for each)."""
    return _composed(snapshot, (*snapshot.attachments, *added))


def plan_removing(snapshot: DraftSnapshot, numbers: Collection[int]) -> DraftPlan | None:
    """The plan for the draft without the files with these ordinals."""
    kept = tuple(a for a in snapshot.attachments if a.attach_number not in numbers)
    return _composed(snapshot, kept)


def stands(plan: DraftPlan, item: Item, mailbox: Mailbox, operation: str) -> bool:
    """Whether ``plan`` is the plan for ``item`` as it is now: the draft has the change number the
    plan was made for, and its mailbox the same owner address. If not (another request edited,
    moved or sent it in between) the operation composes the draft again from its rows, in its
    transaction, and this says so in the log, with no address, name or number in the line."""
    changed = []
    if plan.change_number != item.change_number:
        changed.append("the draft")
    if plan.owner_address != mailbox.owner.primary_address:
        changed.append("the mailbox owner's address")
    if not changed:
        return True
    logger.info(
        "an EWS %s is composed again inside its transaction: %s changed since it was read",
        operation,
        " and ".join(changed),
    )
    return False
