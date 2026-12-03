"""Reading what the browser posted: the event editor and the calendar forms.

Nothing here raises for a user's mistake: a field that cannot be read becomes ``None`` (or the
field's default) and :meth:`~.model.EventInput.validate` then names it, so the form can be shown
again with the person's own input and one message per field.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, time
from email.utils import getaddresses, parseaddr

from .digits import alert_of, is_number, number_of
from .model import BUSY, EventInput, InviteeInput, notes_text, one_line
from .repeat import RepeatInput

#: A posted form: ``request.post()`` (a multidict, so ``getall`` exists) or a plain mapping.
Form = Mapping[str, object]


def text_of(form: Form, name: str) -> str:
    value = form.get(name, "")
    return value.strip() if isinstance(value, str) else ""


def date_of(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def time_of(text: str) -> time | None:
    """A wall-clock time; one that carries an offset (``09:00+05:00``) is not one."""
    try:
        found = time.fromisoformat(text)
    except ValueError:
        return None
    return found if found.tzinfo is None else None


def int_of(text: str, default: int = 0) -> int:
    return number_of(text, default)


def weekdays_of(form: Form) -> tuple[int, ...]:
    getall = getattr(form, "getall", None)
    raw = getall("rep_days", []) if callable(getall) else [form.get("rep_days", "")]
    return tuple(
        sorted(
            {int(v) for v in raw if isinstance(v, str) and is_number(v, max_len=1) and int(v) < 7}
        )
    )


def repeat_of_form(form: Form) -> RepeatInput:
    """The Repeat control: the choice, and the Custom... sub-form's fields."""
    return RepeatInput(
        kind=text_of(form, "repeat") or "never",
        every=int_of(text_of(form, "rep_every"), 1),
        unit=text_of(form, "rep_unit") or "week",
        days=weekdays_of(form),
        month_mode=text_of(form, "rep_month_mode") or "date",
        ends=text_of(form, "rep_ends") or "never",
        until=date_of(text_of(form, "rep_until")),
        count=int_of(text_of(form, "rep_count"), 1),
    )


def _all(form: Form, name: str) -> list[str]:
    getall = getattr(form, "getall", None)
    raw = getall(name, []) if callable(getall) else [form.get(name, "")]
    return [value for value in raw if isinstance(value, str)]


def invitee_of(text: str) -> InviteeInput | None:
    """``Name <a@b>`` or ``a@b`` -> the invitee; ``None`` for a blank. A text with no usable
    address is kept as it is, so :meth:`~.model.EventInput.validate` can name it."""
    cleaned = " ".join(text.split())
    if not cleaned:
        return None
    name, address = parseaddr(cleaned)
    return InviteeInput(email=address or cleaned, name=name if address else "")


def invitees_of(form: Form) -> tuple[InviteeInput, ...]:
    """The ``invitee`` fields (one per kept chip) then whatever was typed into ``invitee_add``
    (addresses separated by commas, semicolons or line breaks); the same address once."""
    people = [invitee_of(text) for text in _all(form, "invitee")]
    for typed in _all(form, "invitee_add"):
        listed = getaddresses([typed.replace(";", ",").replace("\n", ",")])
        people += [InviteeInput(email=address, name=name) for name, address in listed if address]
    found: dict[str, InviteeInput] = {}
    for person in people:
        if person is not None:
            found.setdefault(person.email.lower(), person)
    return tuple(found.values())


def event_input_of(form: Form) -> EventInput:
    """The event editor's fields. ``zone`` is the picked zone, or the typed one under "Other"."""
    zone = text_of(form, "zone")
    if zone == "other":
        zone = text_of(form, "zone_other")
    alert = text_of(form, "alert")
    all_day = text_of(form, "all_day") in {"1", "on", "true"}
    return EventInput(
        title=_plain(form, "title"),
        location=_plain(form, "location"),
        calendar_fid=int_of(text_of(form, "calendar")),
        all_day=all_day,
        start_date=date_of(text_of(form, "start_date")),
        start_time=None if all_day else time_of(text_of(form, "start_time")),
        end_date=date_of(text_of(form, "end_date")),
        end_time=None if all_day else time_of(text_of(form, "end_time")),
        zone=zone,
        repeat=repeat_of_form(form),
        alert=alert_of(alert),
        busy=int_of(text_of(form, "busy"), BUSY),
        notes=_notes(form),
        change_number=int_of(text_of(form, "change_number")),
        scope="this" if text_of(form, "scope") == "this" else "all",
        occurrence=text_of(form, "occ"),
        invitees=invitees_of(form),
        send_update=text_of(form, "send_update") == "1",
    )


def _plain(form: Form, name: str) -> str:
    """A single-line field (see :func:`~.model.one_line`)."""
    value = form.get(name, "")
    return one_line(value) if isinstance(value, str) else ""


def _notes(form: Form) -> str:
    value = form.get("notes", "")
    return notes_text(value) if isinstance(value, str) else ""
