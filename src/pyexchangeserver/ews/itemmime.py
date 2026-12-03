"""``t:MimeContent`` of an item that is not mail ([MS-OXWSCORE] 2.2.4.24, R23091).

A message keeps its raw MIME; a contact, task, distribution list, appointment or post does not,
yet Exchange answers ``IncludeMimeContent`` for all of them. :func:`export_mime` produces that
stream from the stored item -- a vCard, a VTODO, an iCalendar, or the plain message of a post --
using :mod:`pyexchangeserver.content.exportmime` and the iCalendar writer the invitations use. It is
only called when a request asks for MimeContent of an item with no stored MIME, so every response
that does not ask is unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from .. import contactfields
from ..content.exportmime import build_vcard, build_vcard_group, build_vtodo, wrap_message
from ..content.imip import Party
from ..content.recurrence import to_rrule
from ..eas.dataclasses.tasks import served_recurrence
from ..meetings import description_text, export_vcalendar
from ..store import Item
from . import fieldmaps

#: PIM class prefix -> the kind of export it gets.
_KINDS = (
    ("IPM.Appointment", "calendar"),
    ("IPM.Contact", "contact"),
    ("IPM.DistList", "list"),
    ("IPM.Task", "task"),
    ("IPM.Post", "post"),
)

_PHONE_TYPES = {
    "AssistantPhone": "X-ASSISTANT",
    "BusinessFax": "WORK,FAX",
    "BusinessPhone": "WORK,VOICE",
    "BusinessPhone2": "WORK,VOICE",
    "Callback": "X-CALLBACK",
    "CarPhone": "CAR",
    "CompanyMainPhone": "WORK,PREF",
    "HomeFax": "HOME,FAX",
    "HomePhone": "HOME,VOICE",
    "HomePhone2": "HOME,VOICE",
    "Isdn": "ISDN",
    "MobilePhone": "CELL",
    "OtherFax": "FAX",
    "OtherTelephone": "VOICE",
    "Pager": "PAGER",
    "PrimaryPhone": "PREF",
    "RadioPhone": "X-RADIO",
    "Telex": "X-TELEX",
    "TtyTddPhone": "X-TTY-TDD",
}
_ADDRESS_TYPES = {"Business": "WORK", "Home": "HOME", "Other": "OTHER"}
_PRIORITY = {"0": 9, "1": 5, "2": 1}


def export_kind(item: Item) -> str | None:
    """Which export ``item`` gets (``calendar``, ``contact``, ``list``, ``task``, ``post``), or
    None for the classes that carry their own MIME (mail) or have no interchange form (notes)."""
    for prefix, kind in _KINDS:
        if item.message_class == prefix or item.message_class.startswith(prefix + "."):
            return kind
    return None


def _values(item: Item) -> dict[str, str | None]:
    return {p.prop_key: p.value_text for p in item.properties}


def _raw(values: Mapping[str, str | None], table: Sequence[fieldmaps.FieldMap], name: str) -> str:
    """The stored (untransformed) value behind the EWS child ``name`` of ``table``, or ``""``."""
    for field_map in table:
        if field_map.field == name:
            return next((value for key in field_map.keys if (value := values.get(key))), "")
    return ""


def _compact(value: str) -> str:
    """A stored EAS dateTime as the compact UTC instant iCalendar writes, or ``""``."""
    iso = fieldmaps.ews_datetime(value) if value else None
    return iso.replace("-", "").replace(":", "") if iso else ""


def _contact(item: Item, uid: str) -> str:
    values = _values(item)
    table = (*fieldmaps.CONTACT_FIELDS_HEAD, *fieldmaps.CONTACT_FIELDS_TAIL)

    def raw(name: str) -> str:
        return _raw(values, table, name)

    def date_of(name: str) -> str:
        shown = next(
            (
                fm.transform(v)
                for fm in table
                if fm.field == name and fm.transform
                for v in [raw(name)]
                if v
            ),
            None,
        )
        return (shown or "")[:10]

    return build_vcard(
        uid=uid,
        display_name=fieldmaps.contact_display_name(values) or item.subject,
        family=raw("Surname"),
        given=raw("GivenName"),
        middle=raw("MiddleName"),
        suffix=raw("Generation"),
        nickname=raw("Nickname"),
        organization=raw("CompanyName"),
        department=raw("Department"),
        title=raw("JobTitle"),
        emails=[v for _name, key in fieldmaps.CONTACT_EMAIL_ENTRIES if (v := values.get(key))],
        phones=[
            (_PHONE_TYPES.get(name, "VOICE"), v)
            for name, key in fieldmaps.CONTACT_PHONE_ENTRIES
            if (v := values.get(key))
        ],
        addresses=[
            (
                _ADDRESS_TYPES[kind],
                [
                    values.get(prefix + suffix) or ""
                    for _tag, suffix in fieldmaps.CONTACT_ADDRESS_PARTS
                ],
            )
            for kind, prefix in fieldmaps.CONTACT_ADDRESS_ENTRIES
            if any(values.get(prefix + suffix) for _tag, suffix in fieldmaps.CONTACT_ADDRESS_PARTS)
        ],
        url=raw("BusinessHomePage"),
        birthday=date_of("Birthday"),
        anniversary=date_of("WeddingAnniversary"),
        note=description_text(item),
        impp=[v for _name, key in fieldmaps.CONTACT_IM_ENTRIES if (v := values.get(key))],
    )


def _list_members(item: Item) -> list[tuple[str, str]]:
    return contactfields.read_members(_values(item).get(fieldmaps.DLIST_MEMBERS_KEY)) or []


def _task(item: Item, uid: str, stamp: str) -> str:
    values = _values(item)
    values = {**values, **fieldmaps.effective_task_completion(values)}
    complete = (values.get(fieldmaps.TASK_COMPLETE_KEY) or "").strip() == "1"
    percent = 100 if complete else int(values.get(fieldmaps.TASK_PERCENT_KEY) or 0)
    status = "COMPLETED" if complete else "IN-PROCESS" if percent > 0 else "NEEDS-ACTION"
    served = served_recurrence(item)
    table = fieldmaps.TASK_FIELDS
    return build_vtodo(
        uid=uid,
        dtstamp=stamp,
        summary=item.subject,
        description=description_text(item),
        start=_compact(_raw(values, table, "StartDate")),
        due=_compact(_raw(values, table, "DueDate")),
        completed=_compact(_raw(values, table, "CompleteDate")),
        percent=percent,
        status=status,
        priority=_PRIORITY.get(_raw(values, table, "Importance"), 0),
        rrule=to_rrule(served[0]) if served is not None else "",
    )


def export_mime(item: Item, owner: tuple[str, str], organizer: tuple[str, str]) -> bytes | None:
    """The MIME stream of a non-mail ``item`` (None when its class has no interchange form).

    ``owner`` is ``(display name, address)`` of the mailbox the item sits in, ``organizer`` the
    organizer of an appointment (the owner for a personal one). The bytes depend only on the stored
    item, so a repeated request returns the same stream.
    """
    kind = export_kind(item)
    if kind is None:
        return None
    when = item.created_at or datetime.now(UTC)
    stamp = when.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    uid = f"{item.mailbox_id}-{item.mid}@pyexchange"

    def wrap(text: str, alternative: tuple[str, str, dict[str, str]] | None = None) -> bytes:
        return wrap_message(
            sender=owner,
            subject=item.subject,
            when=when,
            message_id=f"<{item.mailbox_id}.{item.mid}@pyexchange>",
            text=text,
            alternative=alternative,
        )

    text = description_text(item)
    if kind == "calendar":
        calendar = export_vcalendar(item, Party(email=organizer[1], name=organizer[0]))
        method = "REQUEST" if "METHOD:REQUEST" in calendar else "PUBLISH"
        return wrap(text or item.subject, ("calendar", calendar, {"method": method}))
    if kind == "contact":
        return wrap(text or item.subject, ("vcard", _contact(item, uid), {"charset": "utf-8"}))
    if kind == "list":
        members = _list_members(item)
        listing = "\n".join(f"{name} <{address}>" if name else address for name, address in members)
        group = build_vcard_group(uid=uid, name=item.subject, members=members)
        return wrap(listing or item.subject, ("vcard", group, {"charset": "utf-8"}))
    if kind == "task":
        return wrap(
            text or item.subject, ("calendar", _task(item, uid, stamp), {"component": "VTODO"})
        )
    return wrap(text)  # a post
