"""Tell a device about what the server did to an item beyond what the device's own Change said.

A Sync that carries a client Change records the device's watermark as the mailbox's current one
(``commands.sync``: the only changes past the delta are the client's own), so the item is never
sent back to the device that changed it. That is right while the server stored exactly what the
device sent. It is wrong when the server went on to change the item itself in the same breath --
an organizer's reschedule sends every attendee back to "not responded" (AttendeeStatus 5), a plain
event that gained invitees takes on the meeting identity, completing a repeating reminder advances
it to its next date and files the finished one as its own task -- because the device then goes on
showing what it sent until something else touches the item.

A data class that did such a thing calls :func:`request_echo`; the Sync handler, once it has
recorded the device's watermark, calls :func:`restamp` for each request, giving the item a change
number past the watermark so the device's NEXT Sync receives it (a Change, or an Add for an item
the server created). The change number is the only thing touched: other devices were going to
receive the item anyway, with the server's final state.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from ..store import Item, allocate_change_number

_REQUESTS = "eas.echo"


def request_echo(session: Session, item: Item, *, new: bool = False) -> None:
    """Ask the Sync that is applying the device's command to send ``item`` back afterwards.

    ``new`` marks an item the server created during the command (the device has never seen it):
    it goes out as an Add, not a Change. Asking twice for one item keeps the stronger request.
    """
    requests: dict[int, bool] = session.info.setdefault(_REQUESTS, {})
    requests[item.id] = requests.get(item.id, False) or new


def take_echoes(session: Session) -> dict[int, bool]:
    """The pending requests (item id -> ``new``), cleared."""
    return session.info.pop(_REQUESTS, {})


def restamp(session: Session, item: Item, *, new: bool = False) -> None:
    """Give ``item`` a change number newer than every one allocated so far (see the module doc).

    ``new`` also moves the number it was added to its folder at, which is what the delta engine
    reads to tell an Add from a Change."""
    number = allocate_change_number(session, item.mailbox_id)
    item.change_number = number
    if new:
        item.added_to_folder_cn = number
    session.flush()
