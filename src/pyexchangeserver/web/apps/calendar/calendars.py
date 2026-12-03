"""Creating, renaming, colouring, hiding and deleting calendars.

A calendar is a folder of class ``IPF.Appointment`` under the mailbox root: created like EAS
FolderCreate (type 13) and EWS CreateFolder do (``create_folder``; a name another folder of the
same parent has, ignoring case, is refused, ``child_folder_named``), renamed with
``update_folder``, deleted with ``delete_folder`` (the default calendar refuses: it is
distinguished). Exchange stores no colour or visibility, so those are web preferences
(``calendar.colour.<fid>``, ``calendar.visible.<fid>``) and go away with the calendar.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .... import folderactions
from ....store import (
    Item,
    SpecialFolder,
    child_folder_named,
    create_folder,
    delete_folder,
    update_folder,
)
from ....store.service import folder_by_role
from ...core.prefs import delete_pref, set_pref
from .model import (
    CALENDAR_CLASS,
    CALENDAR_NAME_LIMIT,
    COLOUR_PREFIX,
    PALETTE,
    VISIBLE_PREFIX,
    calendar_folder,
)


@dataclass(frozen=True, slots=True)
class CalendarResult:
    """``ok`` with the calendar's ``fid``, or ``error`` in words for the form."""

    fid: int | None = None
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


def _clean_name(name: str) -> tuple[str, str]:
    """The name as stored and what is wrong with it (``""`` when nothing is)."""
    cleaned = " ".join(name.split())
    if not cleaned:
        return cleaned, "Enter a name for the calendar."
    if len(cleaned) > CALENDAR_NAME_LIMIT:
        return cleaned, f"A calendar name is at most {CALENDAR_NAME_LIMIT} characters."
    return cleaned, ""


def create_calendar(
    session: Session, mailbox_id: int, user_id: int, name: str, colour: str
) -> CalendarResult:
    cleaned, problem = _clean_name(name)
    if problem:
        return CalendarResult(error=problem)
    if colour not in PALETTE:
        return CalendarResult(error="Choose one of the seven colours.")
    root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
    if root is None:
        return CalendarResult(error="This mailbox has no folder tree yet.")
    if child_folder_named(session, mailbox_id, root.fid, cleaned) is not None:
        return CalendarResult(error="A calendar or folder with that name already exists.")
    folder = create_folder(
        session,
        mailbox_id=mailbox_id,
        parent_fid=root.fid,
        display_name=cleaned,
        folder_class=CALENDAR_CLASS,
    )
    set_pref(session, user_id, f"{COLOUR_PREFIX}{folder.fid}", colour)
    return CalendarResult(fid=folder.fid)


def rename_calendar(session: Session, mailbox_id: int, fid: int, name: str) -> CalendarResult:
    folder = calendar_folder(session, mailbox_id, fid)
    if folder is None:
        return CalendarResult(error="That calendar no longer exists.")
    cleaned, problem = _clean_name(name)
    if problem:
        return CalendarResult(fid=fid, error=problem)
    if (
        folder.parent_fid is not None
        and child_folder_named(
            session, mailbox_id, folder.parent_fid, cleaned, exclude_fid=folder.fid
        )
        is not None
    ):
        return CalendarResult(fid=fid, error="A calendar or folder with that name already exists.")
    if cleaned != folder.display_name:
        update_folder(session, folder, display_name=cleaned)
    return CalendarResult(fid=fid)


def set_colour(
    session: Session, mailbox_id: int, user_id: int, fid: int, colour: str
) -> CalendarResult:
    if calendar_folder(session, mailbox_id, fid) is None:
        return CalendarResult(error="That calendar no longer exists.")
    if colour not in PALETTE:
        return CalendarResult(fid=fid, error="Choose one of the seven colours.")
    set_pref(session, user_id, f"{COLOUR_PREFIX}{fid}", colour)
    return CalendarResult(fid=fid)


def set_visible(
    session: Session, mailbox_id: int, user_id: int, fid: int, visible: bool
) -> CalendarResult:
    if calendar_folder(session, mailbox_id, fid) is None:
        return CalendarResult(error="That calendar no longer exists.")
    set_pref(session, user_id, f"{VISIBLE_PREFIX}{fid}", "1" if visible else "0")
    return CalendarResult(fid=fid)


def event_count(session: Session, mailbox_id: int, fid: int) -> int:
    """How many items a calendar holds (for the delete confirmation)."""
    folder = calendar_folder(session, mailbox_id, fid)
    if folder is None:
        return 0
    return (
        session.scalar(select(func.count()).select_from(Item).where(Item.folder_id == folder.id))
        or 0
    )


def delete_calendar(session: Session, mailbox_id: int, user_id: int, fid: int) -> CalendarResult:
    """Delete a calendar and its events. The default calendar (a distinguished folder) refuses."""
    folder = calendar_folder(session, mailbox_id, fid)
    if folder is None:
        return CalendarResult(error="That calendar no longer exists.")
    refusal = folderactions.deletion_refusal(session, folder)
    if refusal is folderactions.Refusal.DISTINGUISHED:
        return CalendarResult(fid=fid, error="The default calendar cannot be deleted.")
    if refusal is folderactions.Refusal.DISTINGUISHED_BELOW:
        # A built-in folder inside it (left there by an earlier build) would go with it.
        return CalendarResult(fid=fid, error="This folder holds a folder that cannot be deleted.")
    delete_folder(session, folder)
    delete_pref(session, user_id, f"{COLOUR_PREFIX}{fid}")
    delete_pref(session, user_id, f"{VISIBLE_PREFIX}{fid}")
    return CalendarResult()
