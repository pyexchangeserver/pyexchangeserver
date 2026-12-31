"""A deferred send over EWS: ``PidTagDeferredSendTime`` (0x3FEF), held until its time.

A client that wants a message to go out later (Outlook's "Delay Delivery", an EWS client that sets
the property) puts ``PidTagDeferredSendTime`` ([MS-OXOMSG] 2.2.1.51, ``PtypTime``) on the message
and submits it. Exchange keeps such a message in the **Outbox** until the time and sends it then;
the server does the same, with the one queue of :mod:`pyexchangeserver.scheduledsend` (also what the
web's "Send later" uses). The property is read where a message is sent over EWS: SendItem,
UpdateItem with a sending MessageDisposition (the stored message carries it), and CreateItem with
one (the request's message carries it, as a ``t:ExtendedProperty``).

What is decided here, and what is left:

* a time in the future is held; one that is not (at or before now) sends at once, as Exchange does;
  one beyond the window (a year) is refused with ``ErrorInvalidRequest``, as are the limits
  (``ErrorMessageSizeExceeded`` for the count and the bytes of a user's scheduled messages,
  ``ErrorInvalidRecipients`` for too many recipients, or one who has no address);
* only the owner of the mailbox (or the account impersonating them) may defer a send: a delegate who
  sends from somebody else's mailbox is refused (``ErrorSendAsDenied``), because a scheduled send is
  checked again at its time as the *owner*, and a delegate's right to send on their behalf is not a
  thing the queue remembers;
* the held message is the item in the Outbox, with the property; sending it again with a later time
  changes its time, and with the time cleared (or past) sends it at once (its hold is dropped);
  deleting it cancels it;
* ``SaveItemToFolder`` / ``SendAndSaveCopy`` decide whether a Sent copy is filed when it goes, and
  in which folder, as for an immediate send;
* what is not modelled (``PidTagDeferredSendNumber`` / ``Units``, the relative form, a time in a
  recalled message) is in ``docs/protocol-coverage.md``.
"""

from __future__ import annotations

from datetime import datetime
from xml.etree.ElementTree import Element

from ... import scheduledsend
from ...store import Folder, Item
from ..extended_property import names_tag, parse_field_uri, read_value
from ..soap import first_child, local_name
from .base import EwsContext
from .sending import SendRefusedError, names_nobody

#: What each refusal of the queue answers with.
_CODES = {
    "past": "ErrorInvalidRequest",
    "too_far": "ErrorInvalidRequest",
    "not_sendable": "ErrorInvalidItemForOperationSendItem",
    "no_recipients": "ErrorMissingRecipients",
    "too_many_recipients": "ErrorInvalidRecipients",
    "too_many": "ErrorMessageSizeExceeded",
    "too_big": "ErrorMessageSizeExceeded",
    "not_yours": "ErrorSendAsDenied",
}


def deferred_time_in_request(message: Element) -> datetime | None:
    """The deferred-send time a ``t:Message`` of a CreateItem request carries as a
    ``t:ExtendedProperty`` of ``PidTagDeferredSendTime`` (tag 0x3FEF, type ``SystemTime``, in any
    spelling of the tag), as UTC; ``None`` when it has none or one that cannot be read."""
    for child in message:
        if local_name(child.tag) != "ExtendedProperty":
            continue
        field_uri = first_child(child, "ExtendedFieldURI")
        uri = parse_field_uri(field_uri) if field_uri is not None else None
        if uri is not None and names_tag(uri, scheduledsend.DEFERRED_TAG, "SystemTime"):
            return scheduledsend.parse_deferred(read_value(child))
    return None


def in_the_future(due: datetime | None) -> bool:
    return due is not None and due > scheduledsend.now_utc()


def defer_instead(
    ctx: EwsContext, item: Item, *, save_copy: bool, saved_folder: Folder | None
) -> bool:
    """Hold ``item`` for its deferred-send time instead of sending it, in the caller's transaction:
    True when it was held (nothing is to be sent), False when it carries no time in the future (it
    is sent now). Raises :class:`~.sending.SendRefusedError` with the response code of a refusal."""
    due = scheduledsend.deferred_time_of(item)
    if not in_the_future(due):
        return False
    assert due is not None
    if item.mailbox_id != ctx.mailbox.id:
        raise SendRefusedError(_CODES["not_yours"])
    if names_nobody(item.recipients):  # (as when it is sent now)
        raise SendRefusedError("ErrorInvalidRecipients")
    try:
        scheduledsend.hold(
            ctx.session,
            ctx.mailbox,
            item,
            due=due,
            config=ctx.config,
            copy=save_copy,
            copy_folder=saved_folder,
        )
    except scheduledsend.ScheduleRefusedError as refused:
        raise SendRefusedError(_CODES.get(refused.code, "ErrorInvalidRequest")) from refused
    return True


def refusal_code(refused: scheduledsend.ScheduleRefusedError) -> str:
    return _CODES.get(refused.code, "ErrorInvalidRequest")
