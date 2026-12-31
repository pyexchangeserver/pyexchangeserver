"""SendItem ([MS-OXWSCORE] §3.1.4.8) — submit stored items for delivery.

Each requested message is sent AS IT IS NOW (:func:`.sending.prepare_draft`): its MIME recomposed
from the item's current subject, body, recipients, attachments and stored properties, so an EWS
edit -- UpdateItem, CreateAttachment, DeleteAttachment -- reaches the mail and a deleted attachment
does not, and queued durably through the shared submission pipeline
(:func:`pyexchangeserver.smtp.submission.commit_submission`). A meeting / iMIP draft
(IPM.Schedule.*) is exempt from the recompose: its method-bearing calendar bytes are authoritative
and relay verbatim (see :mod:`pyexchangeserver.meetings`). Its From still goes through the identity
gate, as a note's does (ErrorSendAsDenied for one the caller may not use).

``SaveItemToFolder`` files a copy of the sent message: in ``m:SavedItemFolderId`` when the request
names one, in Sent Items otherwise. A ``SavedItemFolderId`` with ``SaveItemToFolder`` false is
ErrorInvalidSendItemSaveSettings; one that names no folder is ErrorFolderNotFound
([MS-OXWSCDATA] 2.2.5.24). Sending **consumes the draft** — after a successful submit the source
item is deleted (Exchange removes it from Drafts). The SMTP envelope is derived from the stored
recipient rows unioned with the blob's To/Cc/Bcc headers
(:func:`pyexchangeserver.outgoing.envelope_addresses`), because the ratified rows-only contract
keeps Bcc out of the stored blob; a message with no recipient at all is ErrorMissingRecipients, and
one with a recipient who has no address yet is ErrorInvalidRecipients.

Batch semantics apply per id: an unknown id fails alone with ErrorItemNotFound, and an item that
cannot be sent (a PIM item) with ErrorInvalidItemForOperationSendItem.

The three phases of a send. A
draft of megabytes takes seconds to check against its rows, recompose, gate, stamp, parse and read,
and a write transaction that did it held the database's one write lock for all of them, so every
other writer gave up at its 5 s timeout. So the drafts the request names are prepared before the
transaction opens (all of them, up to :data:`PREPARED_TOGETHER_BYTES`: more would hold many times
the memory of one send):

* READ (:func:`_read_step`, short): from a read-only session that is closed before anything else
  runs, the request's own checks, which folder ``m:SavedItemFolderId`` names, who the caller is for
  the identity gate (:class:`~pyexchangeserver.ews.access.EwsSendIdentity`, impersonation
  included) and, per distinct draft, what it weighs, from its columns' lengths alone
  (:func:`~pyexchangeserver.outgoing.draft_sizes`): the draft itself is NOT read yet. Indexed
  queries and header-block parses only.
* LOAD (:func:`_load_step`): the request takes its large-message slot,
  waiting for it if it must, with no transaction open, and only then reads each draft as a
  :class:`~pyexchangeserver.outgoing.DraftSnapshot` and guesses whether a recipient is local. A
  draft whose stored MIME is relayed as it is (it still says what its rows say) is read without its
  files. A request waiting for its slot held a snapshot of each of its drafts before (about twice
  the draft in memory, and a read transaction's worth of attention); now it holds nothing.
* COMPUTE (:func:`_compute`, no session): per draft, exactly the steps the handler always took and
  the refusals they ended in, in their order (:func:`.sending.prepare_draft`): the bytes, the header
  limit, the gate, the envelope, the wire bytes
  (:func:`~pyexchangeserver.smtp.submission.prepare_submission`) and the reading of the copies. The
  slot the load step took is held until the write transaction has ended.
* COMMIT (:class:`_Sends`, the write transaction): per id, look the item up again by id and store
  what was prepared for it (:func:`.sending.store_prepared_draft`) when it still stands. An item
  that is gone is ErrorItemNotFound. A fact that changed since -- the draft (its ``change_number``
  moved), the caller's identity, the saved folder -- is read and prepared again, inside the
  transaction, which is what every draft did before this was split. So is a draft the read step
  left alone because the request names more than it prepares together
  (:data:`PREPARED_TOGETHER_BYTES`).

A draft that changes between the read step and the load step is read as it is by the load step, and
its ``change_number`` is the one the commit checks it by, as ever; one that has grown past what its
slot was sized for still sends (the slot is a bound on how many large sends run at once, not a
limit on a send); one that has gone is not prepared, and the commit answers ErrorItemNotFound.

The transport runs the first three (the :class:`~.base.Preparer` registered with the handler) and
hands the result to the handler as ``ctx.prepared``. A handler called without it (a test, or a
request the read step left to the handler) prepares each draft itself, in the caller's transaction,
when its turn comes: one code path. UpdateItem's sending dispositions have the same phases, between
the transaction of the edit and a second one (:func:`.sending.send_stored_item`):
the same steps (:func:`.sending.prepare_draft`, :func:`.sending.store_prepared_draft`,
the draft read as :func:`~pyexchangeserver.outgoing.load_draft_for_send` reads it, the guess of
:func:`_any_local_recipient`), and the same checks at the commit.
"""

from __future__ import annotations

import logging
from contextlib import ExitStack
from dataclasses import dataclass, replace

from sqlalchemy.orm import Session, sessionmaker

from ... import outgoing
from ...content.headerguard import DEFAULT_LIMITS, DEFAULT_MAX_HEADER_BYTES, HeaderLimits
from ...content.mime import defang_headers, header_section, parse_message
from ...smtp.submission import HUGE_SEND_BYTES, large_message_slot
from ...store import Folder, Item, RecipientType, user_by_address
from ..access import EwsSendIdentity, read_send_identity
from ..items import item_for_item_id
from ..soap import operation_response, response_message
from .base import EwsContext, EwsReadContext, Preparer, operation, requested_item_ids
from .deferral import defer_instead
from .sending import (
    PreparedDraft,
    SendRefusedError,
    prepare_draft,
    resolve_saved_folder,
    saved_folder_of,
    store_prepared_draft,
)

logger = logging.getLogger(__name__)

#: The recipient rows that make an envelope (the originator and Reply-To rows do not).
_ENVELOPE_TYPES = (int(RecipientType.TO), int(RecipientType.CC), int(RecipientType.BCC))

#: How many bytes of drafts one request has prepared together before its transaction opens. They
#: are held (the message made of each, with its reading) until the commit, and a request may name
#: as many drafts as the mailbox holds, each as large as the server takes: read and prepared all at
#: once they would be many times what one send costs, where before the item they were sent one
#: after the other. So from the second draft on, one is added only while the drafts together stay
#: under this; the others are prepared one at a time inside the transaction, when their turn
#: comes, as every draft was before this was split.
#:
#: One huge message's worth (``HUGE_SEND_BYTES``, 16 MiB), as it was when a huge message was sent
#: alone; kept when the slots went back to two, because a request holds
#: ONE of the two slots whatever it names, and this is not what bounds it. A batch of this size
#: peaks at 59 to 75 MiB (3.7 to 4.7 times, the harness pass of 2026-10-28), while the first
#: draft, which is always prepared however large it is, peaked at 230 MiB for 61.6 MiB (EWS
#: SendItem, measured): a request's worst is its first draft. A higher cap would take memory for
#: requests that name several drafts of middling size and take nothing off the largest; no
#: measured number asks for one.
PREPARED_TOGETHER_BYTES = HUGE_SEND_BYTES


@dataclass(frozen=True, slots=True)
class _Draft:
    """One distinct draft as the read step found it: which it is and about what it weighs
    (``size``: :meth:`~pyexchangeserver.outgoing.DraftSizes.wire` of its columns' lengths, which is
    what its slot is sized by). The load step adds ``snapshot`` -- the draft read, without its files
    when it is relayed as it is -- and ``local``, whether a copy of the wire message will probably
    be stored (the Sent copy asked for, or a recipient with a mailbox here), which tells the compute
    step to read it in advance."""

    item_id: int
    mid: int
    size: int
    snapshot: outgoing.DraftSnapshot | None = None
    local: bool = False


@dataclass(frozen=True, slots=True)
class _Facts:
    """What the read step found, for a request with drafts to prepare: all the load and compute
    steps need.

    ``saved_folder_id`` is the id of the folder ``m:SavedItemFolderId`` names (None: it names none),
    ``identity`` who the caller is for the identity gate, ``header_limits`` where the message limits
    come from, and ``drafts`` each distinct draft the request names and that fits in
    :data:`PREPARED_TOGETHER_BYTES`, in the order it first names it (naming one twice costs no more
    than naming it once). The drafts have no snapshot until the load step has read them."""

    save_copy: bool
    saved_folder_id: int | None
    identity: EwsSendIdentity
    header_limits: HeaderLimits
    drafts: tuple[_Draft, ...]


@dataclass(frozen=True, slots=True)
class _Ready:
    """A draft made ready to send, with the ``change_number`` the draft had when it was read: the
    commit prepares it again if the draft has another now."""

    change_number: int
    draft: PreparedDraft


@dataclass(frozen=True, slots=True)
class _Prepared:
    """What the compute step made of :class:`_Facts`: what the commit checks the request by
    (``save_copy``, ``saved_folder_id``, ``identity``) and a :class:`_Ready` per draft, by ``mid``.
    The snapshots are not kept: they are as big as the messages."""

    save_copy: bool
    saved_folder_id: int | None
    identity: EwsSendIdentity
    ready: dict[int, _Ready]


def _any_local_recipient(session: Session, snapshot: outgoing.DraftSnapshot) -> bool:
    """Whether a recipient of the draft may have a mailbox here: any address of its To, Cc and Bcc
    rows, or that the header block of its stored MIME names.

    Only a guess, made from the rows and the header block alone (a whole-message parse is for the
    compute step) and True when in doubt: a block over the default limit, or neither ASCII nor
    UTF-8 (read alone it can give other addresses than the whole message), or that cannot be read.
    The compute step uses it to read the wire copy in advance when a copy of it will be stored; the
    commit does not depend on it (it works out who is local itself, and reads the message then if
    the guess was wrong).
    """
    addresses = [
        r.email_address for r in snapshot.recipients if r.recipient_type in _ENVELOPE_TYPES
    ]
    if snapshot.mime_blob is not None:
        block = header_section(snapshot.mime_blob)
        if len(block) > DEFAULT_MAX_HEADER_BYTES:
            return True
        if not block.isascii():
            try:
                block.decode("utf-8")
            except UnicodeDecodeError:
                return True
        try:
            parsed = parse_message(defang_headers(block))
        except Exception:  # noqa: BLE001 - a guess: the compute step meets a message it cannot read
            return True
        addresses.extend(a.address for a in (*parsed.to, *parsed.cc, *parsed.bcc))
    seen: set[str] = set()
    for address in addresses:
        key = address.casefold()
        if address and key not in seen:
            seen.add(key)
            if user_by_address(session, address) is not None:
                return True
    return False


def _read_step(rc: EwsReadContext) -> _Facts | None:
    """The transport's READ: the facts of a SendItem with drafts to prepare. Reads only (indexed
    queries and the lengths of columns), so ``rc.session`` may be read-only.

    A request the handler answers by itself has nothing prepared (None): a ``SavedItemFolderId``
    with ``SaveItemToFolder`` false, a saved folder that does not resolve (a standard folder real
    clients make on first use is made by the write phase, which resolves it again), and a request
    none of whose ids names an item. The handler gives the same answer it always did.

    Each distinct draft is found once, however often the request names it, and the drafts of a
    request are taken only up to :data:`PREPARED_TOGETHER_BYTES`: the first is always taken, a later
    one only if it fits. The others are left for the write phase to prepare, one at a time. A draft
    is weighed here, not read: no large column is read before the request has its slot.
    """
    request = rc.request
    save_copy = request.get("SaveItemToFolder", "false") == "true"
    present, folder = saved_folder_of(
        request, rc.session, rc.mailbox, rc.access, create_on_demand=False
    )
    if present and (not save_copy or folder is None):
        return None
    drafts: dict[int, _Draft] = {}
    asked: set[int] = set()
    together = 0
    for value in requested_item_ids(request):
        item = item_for_item_id(rc.session, rc.mailbox, value)
        if item is None or item.mid in asked:
            continue
        asked.add(item.mid)
        size = outgoing.draft_sizes(rc.session, item.id).wire()
        if drafts and together + size > PREPARED_TOGETHER_BYTES:
            continue
        together += size
        drafts[item.mid] = _Draft(item.id, item.mid, size)
    if not drafts:
        return None
    return _Facts(
        save_copy=save_copy,
        saved_folder_id=folder.id if folder is not None else None,
        identity=read_send_identity(rc.access),
        header_limits=rc.config.header_limits if rc.config is not None else DEFAULT_LIMITS,
        drafts=tuple(drafts.values()),
    )


def _slot_size(facts: _Facts) -> int:
    """The size the request's large-message slot is taken by: all its drafts together, weighed from
    their columns' lengths by the read step (they are prepared, and held, together). What the
    transport waits for the slot by, on the event loop, before the load step (``weigh``)."""
    return sum(d.size for d in facts.drafts)


def _load_step(
    facts: _Facts, reader: sessionmaker[Session], held: ExitStack, *, wait: bool = True
) -> _Facts:
    """LOAD: the request takes its large-message slot, then reads its drafts.

    A request of 1 MiB or more (all its drafts together: they are prepared, and held, together)
    takes its slot before it reads any of them, entered on ``held`` so that it is let go only when
    the write transaction is over (:func:`_slot_size`). The transport has waited for it already,
    with no transaction open, on the event loop: the read step's is closed, and the reads below are
    short ones of their own, each closed before the draft is parsed
    (:func:`~pyexchangeserver.outgoing.load_draft_for_send`). A draft that has gone since the read
    step is left out: the write phase answers ErrorItemNotFound for it.
    """
    held.enter_context(large_message_slot(_slot_size(facts), wait=wait))
    drafts = []
    for draft in facts.drafts:
        loaded = outgoing.load_draft_for_send(
            reader,
            draft.item_id,
            relay_meetings=True,
            probe=lambda session, snapshot: (
                facts.save_copy or _any_local_recipient(session, snapshot)
            ),
            limits=facts.header_limits,
        )
        if loaded is not None:
            snapshot, local = loaded
            drafts.append(replace(draft, snapshot=snapshot, local=bool(local)))
    return replace(facts, drafts=tuple(drafts))


def _compute(facts: _Facts, held: ExitStack) -> _Prepared:
    """COMPUTE: everything that took the write lock for seconds, with no session at all, for the
    drafts the load step read. The request's large-message slot is held on ``held`` by then
    (:func:`_load_step`, or :meth:`_Sends._prepare_here` inside the transaction)."""
    ready = {}
    for draft in facts.drafts:
        snapshot = draft.snapshot
        assert snapshot is not None, "the load step reads the drafts"
        ready[draft.mid] = _Ready(
            snapshot.change_number,
            prepare_draft(snapshot, facts.identity, facts.header_limits, read_copy=draft.local),
        )
    return _Prepared(facts.save_copy, facts.saved_folder_id, facts.identity, ready)


def _load_step_in_transport(
    facts: _Facts, reader: sessionmaker[Session], held: ExitStack
) -> _Facts:
    """The transport's LOAD: before the write transaction opens. The transport has waited for the
    slot already (``weigh``), on the event loop, so the ask for it here passes under it."""
    return _load_step(facts, reader, held, wait=True)


def _compute_step(facts: _Facts, held: ExitStack) -> _Prepared:
    """The transport's COMPUTE: the drafts are read and the slot is held."""
    return _compute(facts, held)


class _Sends:
    """The ids of one SendItem request, in its write transaction: finds what was prepared for each
    draft, checks that it still stands, prepares the draft here when it does not (or when nothing
    was prepared), and stores it.

    Three things may have changed since the facts were read, and each is looked at again with the
    same cheap reads:

    * the draft: gone is ErrorItemNotFound; changed (its ``change_number`` moved: its subject, body,
      recipients, files or properties edited, or moved to another folder) means the message sent
      must be the one the draft says now, so it is prepared again from the draft as it is;
    * the caller's identity, once per request: an alias or a grant that came or went changes what
      From the gate lets through, and so what a draft was refused or allowed as;
    * the saved folder, once per request (a folder that is gone is answered ErrorFolderNotFound at
      the top of the handler, before any id, as it always was).

    A draft prepared again inside the transaction is what every draft did before this was split, and
    nothing can change under it again: nothing else writes while the transaction holds the lock.
    """

    def __init__(
        self, ctx: EwsContext, save_copy: bool, saved_folder: Folder | None, held: ExitStack
    ) -> None:
        self._ctx = ctx
        self._save_copy = save_copy
        self._saved_folder = saved_folder
        self._held = held
        self._prepared = ctx.prepared if isinstance(ctx.prepared, _Prepared) else None
        self._identity: EwsSendIdentity | None = None
        self._changes: list[str] | None = None

    def _identity_now(self) -> EwsSendIdentity:
        if self._identity is None:
            self._identity = read_send_identity(self._ctx.access)
        return self._identity

    def _saved_folder_id(self) -> int | None:
        return self._saved_folder.id if self._saved_folder is not None else None

    def _request_changes(self, prepared: _Prepared) -> list[str]:
        """What has changed about the request since the facts were read (read once)."""
        if self._changes is None:
            changes = []
            if self._identity_now() != prepared.identity:
                changes.append("the caller's addresses")
            if self._saved_folder_id() != prepared.saved_folder_id:
                changes.append("the saved folder")
            self._changes = changes
        return self._changes

    def _prepare_here(self, item: Item) -> PreparedDraft:
        """READ and COMPUTE for one draft on the handler's own session, inside its transaction.

        The draft is weighed, a large-message slot taken if one is free at once (nothing waits for
        a slot inside a write transaction: the lock is held), and then the draft is read as it is
        now, in this transaction, without its files when it is relayed as it is."""
        ctx = self._ctx
        size = outgoing.draft_sizes(ctx.session, item.id).wire()
        self._held.enter_context(large_message_slot(size, wait=False))
        limits = ctx.config.header_limits if ctx.config is not None else DEFAULT_LIMITS
        snapshot = outgoing.read_draft_for_send(
            ctx.session, item, relay_meetings=True, limits=limits
        )
        facts = _Facts(
            save_copy=self._save_copy,
            saved_folder_id=self._saved_folder_id(),
            identity=self._identity_now(),
            header_limits=limits,
            # (the commit reads the wire copy when it finds a recipient here, which is exactly when
            # it is needed)
            drafts=(_Draft(item.id, item.mid, size, snapshot, self._save_copy),),
        )
        return _compute(facts, self._held).ready[snapshot.mid].draft

    def answer(self, value: str) -> str:
        """The m:SendItemResponseMessage of one requested id."""
        ctx = self._ctx
        item = item_for_item_id(ctx.session, ctx.mailbox, value)
        if item is None:
            return response_message("SendItem", "Error", "ErrorItemNotFound")
        try:
            # a message with a deferred-send time in the future is held, in the Outbox, until then
            if defer_instead(ctx, item, save_copy=self._save_copy, saved_folder=self._saved_folder):
                return response_message("SendItem", "Success", "NoError")
        except SendRefusedError as refused:
            return response_message("SendItem", "Error", refused.code)
        draft: PreparedDraft | None = None
        found = self._prepared.ready.get(item.mid) if self._prepared is not None else None
        if self._prepared is not None and found is not None:
            changes = list(self._request_changes(self._prepared))
            if found.change_number != item.change_number:
                changes.append("the draft")
            if not changes:
                draft = found.draft
            else:
                # The one case in which the heavy work still runs inside the transaction, for a
                # draft that was prepared: worth a line.
                logger.info(
                    "EWS SendItem is prepared again inside its transaction: %s changed since it "
                    "was read",
                    " and ".join(changes),
                )
        if draft is None:
            draft = self._prepare_here(item)
        if draft.refusal is not None:
            return response_message("SendItem", "Error", draft.refusal)
        store_prepared_draft(
            ctx, item, draft, save_copy=self._save_copy, saved_folder=self._saved_folder
        )
        return response_message("SendItem", "Success", "NoError")


@operation(
    "SendItem",
    preparer=Preparer(
        read=_read_step, compute=_compute_step, load=_load_step_in_transport, weigh=_slot_size
    ),
)
def handle_send_item(ctx: EwsContext) -> str:
    save_to_sent = ctx.request.get("SaveItemToFolder", "false") == "true"
    present, folder = resolve_saved_folder(ctx)
    ids = requested_item_ids(ctx.request)
    if present and not save_to_sent:
        code = "ErrorInvalidSendItemSaveSettings"
    elif present and folder is None:
        code = "ErrorFolderNotFound"
    else:
        code = None
    if code is not None:
        return operation_response(
            "SendItem", [response_message("SendItem", "Error", code) for _ in ids or [None]]
        )
    with ExitStack() as held:  # the slot of a draft prepared here is let go with the request
        sending = _Sends(ctx, save_to_sent, folder, held)
        messages = [sending.answer(value) for value in ids]
    return operation_response("SendItem", messages)
