"""The contact edit form as a conversation with the server.

The form's ⊕ and ⊖ do not run script: each posts the whole form with an ``op`` (``add:phone``,
``remove:phone:1``, ``add:detail:company``, ...); :func:`apply_op` changes the in-progress input and
the form is drawn again, so the label menus always offer exactly the Exchange slots that are still
free. :func:`parse_form` reads what a browser (or a test) posts into a :class:`FormState`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from multidict import MultiMapping

from ...core.textinput import parse_uint
from .model import (
    ADDRESS_SLOTS,
    DETAIL_FIELDS,
    EMAIL_SLOTS,
    FILE_AS_AUTO,
    IM_SLOTS,
    PHONE_SLOTS,
    AddressInput,
    Contact,
    ContactInput,
    free_slots,
    input_of,
)

#: The ⊕-menu details (attribute names of :class:`ContactInput`) and the other optional rows.
DETAIL_ATTRIBUTES = tuple(attr for attr, _label, _key in DETAIL_FIELDS)
SINGLETONS = ("web_page", "spouse", "birthday", "anniversary", "file_as")
#: Section name -> (the slot table, the input list attribute).
LISTS: Mapping[str, tuple[tuple[tuple[str, str, str], ...], str]] = {
    "phone": (PHONE_SLOTS, "phones"),
    "email": (EMAIL_SLOTS, "emails"),
    "im": (IM_SLOTS, "messaging"),
}
SCALARS = (
    "prefix",
    "first",
    "middle",
    "last",
    "suffix",
    "nickname",
    "company",
    "job_title",
    "department",
    "web_page",
    "spouse",
    "birthday",
    "anniversary",
    "notes",
)


@dataclass(slots=True)
class FormState:
    """The edit form as posted: the input, and which optional rows are open."""

    data: ContactInput
    show: set[str] = field(default_factory=set)
    #: ``cn`` the form was made from (0 for a new contact).
    change_number: int = 0
    op: str = ""


def state_of(contact: Contact | None) -> FormState:
    """Start a new card with mobile and email ready to fill. Existing cards use stored rows."""
    data = (
        input_of(contact)
        if contact is not None
        else ContactInput(phones=[(PHONE_SLOTS[0][0], "")], emails=[(EMAIL_SLOTS[0][0], "")])
    )
    show = {attr for attr in (*DETAIL_ATTRIBUTES, "web_page", "spouse") if getattr(data, attr)}
    show |= {name for name in ("birthday", "anniversary") if getattr(data, name)}
    if data.file_as != FILE_AS_AUTO:
        show.add("file_as")
    return FormState(data, show, contact.change_number if contact is not None else 0)


def _int(text: str) -> int:
    return parse_uint(text) or 0


def parse_form(post: MultiMapping[str | bytes | object]) -> FormState:
    """What the browser posted, as a :class:`FormState` (never raises on junk)."""

    def one(name: str) -> str:
        value = post.get(name, "")
        return value if isinstance(value, str) else ""

    def many(name: str) -> list[str]:
        return [v for v in post.getall(name, []) if isinstance(v, str)]

    data = ContactInput()
    for name in SCALARS:
        setattr(data, name, one(name))
    for section, (_slots, attr) in LISTS.items():
        slots, values = many(f"{section}_slot"), many(f"{section}_value")
        setattr(data, attr, list(zip(slots, values, strict=False)))
    columns = [
        many(f"address_{name}") for name in ("slot", "street", "city", "state", "postal", "country")
    ]
    for slot, street, city, state, postal, country in zip(*columns, strict=False):
        data.addresses.append(AddressInput(slot, street, city, state, postal, country))
    data.file_as = one("file_as") or FILE_AS_AUTO
    data.photo_action = one("photo_action") or "keep"
    data.photo = one("photo")
    return FormState(data, set(many("show")), _int(one("cn")), one("op"))


def _first_free(slots: tuple[tuple[str, str, str], ...], used: list[tuple[str, str]]) -> str | None:
    free = free_slots(slots, used)
    return free[0][0] if free else None


def apply_op(state: FormState) -> FormState:
    """Carry out the ⊕/⊖ named by ``state.op`` on the input; an unknown or impossible op does
    nothing (a full slot table has no free slot to add)."""
    parts = state.op.split(":")
    data = state.data
    if parts[0] == "add" and len(parts) >= 2:
        if parts[1] in LISTS:
            slots, attr = LISTS[parts[1]]
            rows: list[tuple[str, str]] = getattr(data, attr)
            slot = _first_free(slots, rows)
            if slot is not None:
                rows.append((slot, ""))
        elif parts[1] == "address":
            used = [(a.slot, "") for a in data.addresses]
            slot = _first_free(ADDRESS_SLOTS, used)
            if slot is not None:
                data.addresses.append(AddressInput(slot))
        elif parts[1] == "detail" and len(parts) == 3 and parts[2] in DETAIL_ATTRIBUTES:
            state.show.add(parts[2])
        elif parts[1] in SINGLETONS:
            state.show.add(parts[1])
    elif parts[0] == "remove" and len(parts) >= 2:
        index = _int(parts[2]) if len(parts) == 3 else -1
        if parts[1] in LISTS and index >= 0:
            rows = getattr(data, LISTS[parts[1]][1])
            if index < len(rows):
                del rows[index]
        elif parts[1] == "address" and 0 <= index < len(data.addresses):
            del data.addresses[index]
        elif parts[1] in (*DETAIL_ATTRIBUTES, *SINGLETONS):
            state.show.discard(parts[1])
            setattr(data, parts[1], FILE_AS_AUTO if parts[1] == "file_as" else "")
    state.op = ""
    return state
