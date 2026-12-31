"""Submitting a stored message for delivery -- the one place EWS SendItem and a sending
UpdateItem ([MS-OXWSCORE] 3.1.4.8 / 3.1.4.9, MessageDisposition) share.

A stored message is sent AS IT IS NOW. Its rows (subject, body, recipients, attachments, the
stored importance / sensitivity / receipt properties) are the truth, so the bytes that go out are
recomposed from them (:func:`pyexchangeserver.compose.compose_from_store`, carrying over the
client's own headers): an edit made over EWS -- UpdateItem, CreateAttachment, DeleteAttachment --
reaches the mail that is sent, and a deleted attachment does not. A meeting / iMIP message
(IPM.Schedule.*) is exempt from the recompose -- its method-bearing calendar bytes are authoritative
and relay verbatim (see :mod:`pyexchangeserver.meetings`) -- and so is a signed or encrypted one,
which a rewrite would break. None is exempt from the identity gate: a message goes out From a
mailbox the caller may send as, whatever its class says. And each gets the time it is sent for its
Date (:func:`~pyexchangeserver.smtp.submission.date_of_sending`): it may be days old.

The work itself is :mod:`pyexchangeserver.outgoing` (shared with the web Send):
this module keeps what is EWS's -- the identity gate that REFUSES, the Sent copy's mailbox, the
response codes. The SMTP envelope is the recipient rows unioned with the To/Cc/Bcc headers
(:func:`pyexchangeserver.outgoing.envelope_addresses`), because the rows-only contract keeps Bcc
out of the stored blob. A send with no recipient at all is ErrorMissingRecipients
([MS-OXWSCDATA] 2.2.5.24), and one that names somebody who has no address is ErrorInvalidRecipients.
``SaveItemToFolder`` files the Sent copy in ``m:SavedItemFolderId`` (the Sent role when none is
named), keeping the blind recipients as rows. Sending **consumes the draft**.

A stored message is sent in one of two forms. SendItem prepares its drafts before
its write transaction opens (:mod:`.senditem`): :func:`prepare_draft` is the whole-message half of a
send, made of a :class:`~pyexchangeserver.outgoing.DraftSnapshot` with no session at all, and
:func:`store_prepared_draft` the half that needs the database. :func:`send_stored_item` is
UpdateItem's sending dispositions, which send the draft they have just edited. It is made of the
same two halves: the draft is read as a snapshot (the stored MIME with
SQLite's blob I/O, never loaded onto the item), and the message is read once. They give the
answers, the bytes and the rows that the earlier inline send gave
(``tests/sending/test_untested_paths.py`` holds them to digests recorded from it).

It has the three phases a send has, when the request has a transport to run them
(:attr:`~.base.EwsContext.factory`): the edit is stored and committed first (the answer of an update
whose send is refused is that refusal, with the edit kept, as it always was), and then the draft is
read as it stands, the message composed with no transaction open, inside a large-message slot waited
for outside any transaction, and a second short write transaction re-checks the draft, the caller
and the saved folder and stores what was prepared (:func:`send_stored_item`). With no transport (a
handler a test calls) all of it is done in the caller's transaction, as before.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace
from xml.etree.ElementTree import Element

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from ... import outgoing
from ...content.headerguard import (
    DEFAULT_LIMITS,
    SMTP_POLICY,
    HeaderLimits,
    header_addresses,
    parse_bytes,
)
from ...content.mime import header_section
from ...delivery import file_sent_copy, prepare_delivery
from ...mailaddr import is_address
from ...scheduledsend import forget_hold
from ...slotsteps import Steps, need_slot, run_blocking
from ...smtp.submission import (
    PreparedSubmission,
    commit_submission,
    date_of_sending,
    large_message_slot,
    prepare_submission,
)
from ...store import Folder, Item, Mailbox, Recipient, RecipientType, User
from ...store.service import delete_item
from ..access import (
    AccessContext,
    EwsSendIdentity,
    Right,
    SendIdentityError,
    _mailbox_for_address,
    read_send_identity,
)
from ..folders import folder_for_reference
from ..idcodes import ITEM_NOT_FOUND
from ..sendmime import envelope_sender, gate_send_identity
from ..soap import first_child
from .base import EwsContext

logger = logging.getLogger(__name__)


class SendRefusedError(Exception):
    """The send cannot happen; ``code`` is the response code to answer with."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def resolve_saved_folder(ctx: EwsContext) -> tuple[bool, Folder | None]:
    """``(present, folder)`` for m:SavedItemFolderId.

    ``present`` distinguishes an absent element (the operation's default folder applies) from one
    that is present but unresolvable (``folder`` is None -- ErrorFolderNotFound).
    """
    return saved_folder_of(ctx.request, ctx.session, ctx.mailbox, ctx.access)


def saved_folder_of(
    request: Element,
    session: Session,
    mailbox: Mailbox,
    access: AccessContext,
    *,
    create_on_demand: bool = True,
) -> tuple[bool, Folder | None]:
    """:func:`resolve_saved_folder` for a caller that has no :class:`EwsContext`: the read step of
    a send, on a session that cannot write (``create_on_demand=False``: a standard folder real
    clients make on first use is not made there, and the write phase makes it)."""
    node = first_child(request, "SavedItemFolderId")
    if node is None:
        return False, None
    target = next(iter(node), None)
    if target is None:
        return True, None
    # Saving into a folder is a WRITE -- a cross-mailbox SavedItemFolderId (a folder shared with
    # the caller) is authorized for WRITE through the folder ACL.
    return True, folder_for_reference(
        session,
        mailbox,
        target,
        access=access,
        right=Right.WRITE,
        create_on_demand=create_on_demand,
    )


def sent_copy_mailbox(ctx: EwsContext, raw: bytes) -> Mailbox:
    """Which mailbox's Sent Items holds the copy of the message sent as ``raw``: the
    mailbox the send-identity gate says it is sent from -- the acting mailbox (the caller's own,
    the impersonated owner's under impersonation) or, for a send-on-behalf, the *represented
    owner's* (Outlook default).

    The gate's answer names the mailbox, not the From header: ``raw``'s From (read as the gate
    reads it) is put to :meth:`AccessContext.send_identity`, so a copy is never filed in a mailbox
    just because a header names it. A From the gate would refuse -- one the caller neither owns nor
    holds a send-on-behalf grant on, several, one that cannot be read -- files in the acting
    mailbox, so bytes that somehow skipped the gate cannot write into anyone else's Sent Items.
    """
    from_addresses = header_addresses(parse_bytes(header_section(raw), SMTP_POLICY), "From")
    try:
        from_address, sender_address = ctx.access.send_identity(
            from_addresses[0] if len(from_addresses) == 1 else None
        )
    except SendIdentityError:
        return ctx.mailbox
    if sender_address is None:  # sent as the acting mailbox itself
        return ctx.mailbox
    # A send-on-behalf: the gate's From is the represented owner's primary address.
    owner = _mailbox_for_address(ctx.session, from_address)
    return owner if owner is not None else ctx.mailbox


#: What each :class:`outgoing.SendRefused` reason answers with.
_REFUSAL_CODES = {
    "not_sendable": "ErrorInvalidItemForOperationSendItem",
    "headers_too_long": "ErrorMessageSizeExceeded",  # the draft's header block is over the limit
    "send_as_denied": "ErrorSendAsDenied",
    "no_recipients": "ErrorMissingRecipients",
}


def names_nobody(recipients: Iterable[Recipient | outgoing.DraftRecipient]) -> bool:
    """Whether a draft with these recipients is to go to somebody who has no address yet ("Ben
    Moor"): a phone and webmail keep what was typed there in the draft. Such a draft is not sent
    ([MS-OXWSCDATA] ErrorInvalidRecipients, "the recipient collection on the message ... is
    invalid"): it went to the others, and what was typed into the queue, as if it were an
    address."""
    kinds = (RecipientType.TO, RecipientType.CC, RecipientType.BCC)
    return any(r.recipient_type in kinds and not is_address(r.email_address) for r in recipients)


def send_stored_item(
    ctx: EwsContext,
    item: Item,
    *,
    save_copy: bool,
    saved_folder: Folder | None = None,
    recomposed: bool = False,
) -> Item | None:
    """:func:`send_stored_item_steps` run to its end in this thread, which waits in itself for the
    large-message slot a large draft needs (a caller with no event loop: a test calling the
    handler). The transport runs the steps, and waits for the slot on the event loop."""
    return run_blocking(
        send_stored_item_steps(
            ctx, item, save_copy=save_copy, saved_folder=saved_folder, recomposed=recomposed
        )
    )


def send_stored_item_steps(
    ctx: EwsContext,
    item: Item,
    *,
    save_copy: bool,
    saved_folder: Folder | None = None,
    recomposed: bool = False,
) -> Steps[Item | None]:
    """Submit one stored message; return the Sent copy when ``save_copy`` (else None).

    Raises :class:`SendRefusedError` for ErrorInvalidItemForOperationSendItem (not a sendable item),
    ErrorSendAsDenied (a From the caller may not assert), ErrorMissingRecipients (no recipient),
    ErrorInvalidRecipients (one who has no address),
    ErrorMessageSizeExceeded (the message's header block is over the limit) and, in the second
    transaction of a send that has one, ErrorItemNotFound (the draft is gone, another request
    having deleted it between the two) and ErrorFolderNotFound (so is the folder the copy is to be
    filed in). The draft is deleted once the message is submitted.

    SendItem's two halves (:func:`prepare_draft`, :func:`store_prepared_draft`) one after the
    other. The draft is read as a snapshot (the stored MIME with SQLite's blob I/O, never loaded
    onto ``item``), the message is read once. A draft whose MIME this request has just composed
    from its rows, or is to compose (``recomposed``: UpdateItem's edit of a draft) is sent as a
    draft edited since it was stored is: the message composed from the rows in one buffer with CRLF
    line ends. The stored MIME, which is that message with LF line ends, is not read
    (:func:`~pyexchangeserver.outgoing.read_recomposed_draft`).

    **Where the transactions are.** With a transport (:attr:`~.base.EwsContext.factory`) the
    caller's transaction, which holds the edit, is committed first (the write lock is let go), and
    the draft is read, and the message composed and made ready, with none open, inside a
    large-message slot that is waited for there, as steps, on the event loop
    (:func:`_send_between_transactions`); a second short transaction stores it. With none, which is
    a handler a test calls, all of it is done in the caller's transaction: nothing waits for a
    large-message slot there (it is taken if one is free at once).

    A message that is composed here is composed for the acting mailbox (the From of a draft with no
    originator row), as it always was: the draft may be in a folder another mailbox shares.
    """
    # a message with a deferred-send time in the future is held, in the Outbox, until then (lazily:
    # ``deferral`` imports this module)
    from .deferral import defer_instead

    if defer_instead(ctx, item, save_copy=save_copy, saved_folder=saved_folder):
        return None
    limits = ctx.config.header_limits if ctx.config is not None else DEFAULT_LIMITS
    identity = read_send_identity(ctx.access)
    if ctx.factory is not None:
        return (
            yield from _send_between_transactions(
                ctx,
                item,
                identity,
                limits,
                save_copy=save_copy,
                saved_folder=saved_folder,
                recomposed=recomposed,
            )
        )
    size = outgoing.draft_sizes(ctx.session, item.id).wire()
    with large_message_slot(size, wait=False):
        prepared = prepare_stored_draft(
            ctx, item, identity, limits, save_copy=save_copy, recomposed=recomposed
        )
        return store_prepared_draft(
            ctx, item, prepared, save_copy=save_copy, saved_folder=saved_folder
        )


def prepare_stored_draft(
    ctx: EwsContext,
    item: Item,
    identity: EwsSendIdentity,
    limits: HeaderLimits,
    *,
    save_copy: bool,
    recomposed: bool,
) -> PreparedDraft:
    """READ and COMPUTE of one draft on the caller's own session, inside its transaction: the draft
    read as a snapshot of it as it stands, and :func:`prepare_draft` of that. What a send does with
    no transaction of its own to read in (a handler called with no transport), and when it finds
    the draft changed since it was read (:func:`_send_between_transactions`). Raises
    :class:`SendRefusedError` for what :func:`prepare_draft` refuses with.

    The caller holds the draft's large-message slot, if it needs one; nothing waits for one here.
    """
    # (the guess SendItem makes of whether a copy will be stored: the Sent copy asked for, or a
    # recipient with a mailbox here; imported where it is used, as senditem imports this module)
    from .senditem import _any_local_recipient

    if recomposed:
        snapshot = outgoing.read_recomposed_draft(ctx.session, item, limits=limits)
    else:
        snapshot = outgoing.read_draft_for_send(
            ctx.session, item, relay_meetings=True, limits=limits
        )
    # (the wire copy is read in advance when a copy of it will be stored, so that every copy is
    # made from the one reading of the message)
    read_copy = save_copy or _any_local_recipient(ctx.session, snapshot)
    prepared = prepare_draft(snapshot, identity, limits, read_copy=read_copy, mailbox=ctx.mailbox)
    del snapshot
    if prepared.refusal is not None:
        raise SendRefusedError(prepared.refusal)
    return prepared


def _acting_mailbox(address: str) -> Mailbox:
    """A TRANSIENT mailbox of the account that ``address`` is the primary address of: all that the
    composer of a draft reads of the mailbox it composes for is its owner's address (the From of a
    draft with no originator row). It belongs to no session, so a message can be composed for the
    mailbox a request acts on with no session at all, and none may ever add it to one."""
    mailbox = Mailbox()
    set_committed_value(mailbox, "owner", User(primary_address=address))
    return mailbox


def _send_between_transactions(
    ctx: EwsContext,
    item: Item,
    identity: EwsSendIdentity,
    limits: HeaderLimits,
    *,
    save_copy: bool,
    saved_folder: Folder | None,
    recomposed: bool,
) -> Steps[Item | None]:
    """:func:`send_stored_item_steps` with the three phases of a send.

    The caller's transaction ends here, committed: it holds the edit the send follows. Then, with no
    transaction open, the large-message slot of the draft is taken, **waiting for it if it must**
    (nothing may wait for a slot inside a transaction: ``yield from need_slot``, so that whoever
    runs the steps waits on the event loop, with no thread held and the session idle),
    the draft is read through short read transactions of their own
    (:func:`~pyexchangeserver.outgoing.load_draft_for_send`) and the message made ready
    (:func:`prepare_draft`) with no session at all. The second transaction begins at the first
    statement after that and re-checks what the preparation rests on, as SendItem's commit does:

    * the draft: gone is ErrorItemNotFound (another request deleted it between the two); changed
      (its ``change_number`` moved) means the message sent must be the one the draft says now, so it
      is prepared again, inside;
    * the caller: an alias or a grant that came or went changes what From the gate lets through,
      so the draft is gated again, inside;
    * the saved folder: gone is ErrorFolderNotFound, as it is at the start of the request.

    Then it stores what was prepared and commits, with the slot still held: it is the request's,
    held by whoever runs the steps until they end (a rule's forward that the local delivery fired
    is composed under it, and so is a later change of the same request that sends).

    A refusal of the preparation (:class:`SendRefusedError`) leaves the draft where it is, with the
    edit; it is raised from the second transaction, after the same checks (a refusal rests on the
    facts a message does).
    """
    from .senditem import _any_local_recipient

    item_id = item.id
    saved_folder_id = saved_folder.id if saved_folder is not None else None
    size = outgoing.draft_sizes(ctx.session, item_id).wire()
    acting = _acting_mailbox(identity.owner.primary_address)
    reader = ctx.read_factory if ctx.read_factory is not None else ctx.factory
    assert reader is not None
    ctx.session.commit()  # the edit is stored; the write lock goes
    # (what the session holds of the draft is what the transaction left: another request may have
    # changed it since, and the second transaction must read it as it is stored then. The rest of
    # what the session holds is the caller's, who is looked at again by its own queries.)
    ctx.session.expire(item)
    yield from need_slot(size)

    def guess(session: Session, snapshot: outgoing.DraftSnapshot) -> bool:
        return save_copy or _any_local_recipient(session, snapshot)

    if recomposed:
        loaded = outgoing.load_recomposed_draft(reader, item_id, probe=guess, limits=limits)
    else:
        loaded = outgoing.load_draft_for_send(
            reader, item_id, relay_meetings=True, probe=guess, limits=limits
        )
    if loaded is None:
        raise SendRefusedError(ITEM_NOT_FOUND)
    snapshot, local = loaded
    change_number = snapshot.change_number
    prepared = prepare_draft(snapshot, identity, limits, read_copy=bool(local), mailbox=acting)
    del snapshot, loaded

    # -- the second transaction ---------------------------------------------------------
    # (a refusal is checked like a message: it rests on the same facts, and a draft that was
    # refused as it was read may be sendable as it is now)
    current = ctx.session.scalar(select(Item).where(Item.id == item_id))
    if current is None:
        raise SendRefusedError(ITEM_NOT_FOUND)
    identity_now = read_send_identity(ctx.access)
    changes = []
    if current.change_number != change_number:
        changes.append("the draft")
    if identity_now != identity:
        changes.append("the caller's addresses")
    # (the folder the copy is filed in is looked at again: a folder that went is the answer a
    # folder that never was is)
    folder = None
    if saved_folder_id is not None:
        folder = ctx.session.scalar(select(Folder).where(Folder.id == saved_folder_id))
        if folder is None and save_copy:
            raise SendRefusedError("ErrorFolderNotFound")
    if changes:
        # The one case in which the heavy work still runs inside a transaction: worth a line.
        logger.info(
            "EWS UpdateItem is prepared again inside its transaction: %s changed since it was read",
            " and ".join(changes),
        )
        prepared = prepare_stored_draft(
            ctx, current, identity_now, limits, save_copy=save_copy, recomposed=recomposed
        )
    elif prepared.refusal is not None:
        raise SendRefusedError(prepared.refusal)
    copy = store_prepared_draft(ctx, current, prepared, save_copy=save_copy, saved_folder=folder)
    del prepared
    ctx.session.commit()
    return copy


@dataclass(frozen=True, slots=True)
class PreparedDraft:
    """A stored message made ready to send by :func:`prepare_draft`: plain data.

    ``refusal`` is the response code reached without a send (the draft stays where it is). Else
    ``submission`` is the message made ready -- the wire bytes, the envelope, and the reading of the
    wire copy that every copy stored is made from -- ``head`` the header block of the bytes the
    identity gate passed (all that :func:`sent_copy_mailbox` reads) and ``blind`` the
    ``(address, display name)`` of each BCC row of the draft, which its Sent copy keeps.
    """

    refusal: str | None = None
    submission: PreparedSubmission | None = None
    head: bytes = b""
    blind: tuple[tuple[str, str], ...] = ()


def prepare_draft(
    snapshot: outgoing.DraftSnapshot,
    identity: EwsSendIdentity,
    header_limits: HeaderLimits,
    *,
    read_copy: bool,
    mailbox: Mailbox | None = None,
) -> PreparedDraft:
    """The first half of :func:`send_stored_item`, made of a snapshot of the draft and the request's
    send identity, with no session: the bytes that go out, the header limits, the identity gate
    (:func:`~pyexchangeserver.ews.sendmime.gate_send_identity`, which REFUSES a From the caller may
    not use), the envelope, and the whole message made ready to send (the wire bytes, the Bcc
    stripped, the Date made the time of sending, a Message-ID stamped). A refusal comes out in the
    same order and with the same code as before.

    ``read_copy``: read the wire copy now, because a copy of it is going to be stored (the Sent
    copy asked for, or a recipient with a mailbox here); the commit reads it, once, if one is stored
    after all.

    ``mailbox`` is the mailbox a message composed from the rows is composed for (the From of a draft
    with no originator row, :func:`~pyexchangeserver.compose.compose_from_store`): the owner of the
    draft's own mailbox, which the snapshot names, unless the caller says another (UpdateItem
    composes for the acting mailbox, though the draft may be in a folder that another mailbox
    shares).
    """

    def identity_gate(raw: bytes) -> bytes:
        try:
            return gate_send_identity(identity, raw)
        except SendIdentityError as exc:
            raise outgoing.SendRefused("send_as_denied") from exc

    item = outgoing.draft_from_snapshot(snapshot)
    date = date_of_sending()  # (the draft may have been begun days ago)
    try:
        prepared = outgoing.prepare_send(
            mailbox if mailbox is not None else item.folder.mailbox,
            item,
            header_limits=header_limits,
            identity_gate=identity_gate,
            relay_meetings=True,
            header_only=False,
            # a draft read without its files relays its stored MIME (the load step decided it)
            files_read=snapshot.files_read,
            decision=snapshot.decision,
            date=date,
            # (the snapshot is held by the request's facts until the send is prepared: its files
            # are let go of as soon as they are in the message composed from them)
            spend=lambda: outgoing.let_go_of_bodies(snapshot, item),
        )
    except outgoing.SendRefused as refused:
        return PreparedDraft(refusal=_REFUSAL_CODES[refused.reason])
    if names_nobody(snapshot.recipients) or not all(map(is_address, prepared.recipients)):
        return PreparedDraft(refusal="ErrorInvalidRecipients")
    raw = prepared.take_raw()
    sender = envelope_sender(identity, raw)
    head = header_section(raw)
    blind = tuple(
        (r.email_address, r.display_name)
        for r in snapshot.recipients
        if r.recipient_type == RecipientType.BCC
    )

    def let_go() -> None:
        """The wire message exists and nothing reads the stored MIME again: the snapshot (which the
        request's facts hold until the send is stored) and the item made of it let go of it. A draft
        stored with LF line ends is relayed as it is stored and its wire copy is CRLF, a message of
        its own: the stored MIME was 1.0 x the message alive beside the wire copy and the reading
        of the wire copy (a CRLF draft's wire copy is the stored MIME itself, which the wire
        message then holds alone)."""
        outgoing.let_go_of_message(snapshot, item)

    # The message and its reading are HANDED over: nothing here keeps a reference of its own, so
    # that the preparation holds the only one there is and can free them where they are of no use
    # (the reading of a message whose wire copy cannot share it, before the copy is read in full).
    held = [raw]
    del raw
    ready = prepare_submission(
        held.pop(),
        sender=sender,
        # A relayed meeting passes no envelope: its recipients are read from its own headers.
        recipients=None if prepared.meeting else prepared.recipients,
        read_wire_copy=read_copy,
        reading=prepared.take_reading(),
        date=date,
        spend=let_go,
    )
    return PreparedDraft(submission=ready, head=head, blind=blind)


def store_prepared_draft(
    ctx: EwsContext,
    item: Item,
    prepared: PreparedDraft,
    *,
    save_copy: bool,
    saved_folder: Folder | None,
) -> Item | None:
    """The second half of :func:`send_stored_item`, in the write transaction: store what
    :func:`prepare_draft` made of ``item`` (the draft as it is now), file the Sent copy when
    ``save_copy`` and consume the draft. Returns the Sent copy (None when none was asked for).

    Nothing is read, serialized or decoded here: the send is stored from its wire bytes
    (:func:`~pyexchangeserver.smtp.submission.commit_submission`), the Sent copy from the reading of
    the same bytes, with the draft's blind recipients kept on it as rows exactly as they were. (A
    reading that could not be made in advance is made now, once, for the copy and for any local
    recipient: whole-message work in the transaction, as it always was.)
    """
    ready = prepared.submission
    assert ready is not None
    # The Sent copy goes to the mailbox the gate sends from (send-on-behalf: the represented
    # owner's), looked up only when a copy is filed, before the send is stored.
    copy_mailbox = sent_copy_mailbox(ctx, prepared.head) if save_copy else None
    if save_copy and ready.wire_reading is None:
        ready = replace(ready, wire_reading=prepare_delivery(ready.wire_mime, mime=ready.wire))
    commit_submission(ctx.session, ctx.mailbox, ready, save_to_sent=False)
    copy = None
    if copy_mailbox is not None:
        copy = file_sent_copy(
            ctx.session,
            copy_mailbox,
            ready.wire_mime,
            blind=prepared.blind,
            folder=saved_folder,
            config=ctx.config,
            prepared=ready.wire_reading,
        )
    forget_hold(ctx.session, item)  # (a message held for later, sent now: its hold goes)
    delete_item(ctx.session, item)  # sending consumes the draft
    return copy
