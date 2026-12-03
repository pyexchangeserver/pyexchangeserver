"""ResolveRecipients ([MS-ASCMD] 2.2.1.15) — resolve names, with free/busy.

A client sends up to 100 ``To`` strings (an ANR search: each up to 256 characters) and gets one
``Response`` per ``To``, in order:

* **Status 1** -- the string names exactly one recipient: a literal SMTP address of a local user
  (primary address or alias) or of one of the requester's Contacts, or a name that matches a
  single person. A ``Recipient`` follows: ``Type`` 1 for a GAL entry (the provisioned users),
  2 for a Contacts entry, the display name and the SMTP address.
* **Status 2 / 3** -- ambiguous: several recipients match. They are returned as suggestions, at
  most ``MaxAmbiguousRecipients`` of them (status 3, ``RecipientCount`` = how many there are,
  when that cut some off). No availability, certificates or pictures for a suggestion.
* **Status 4** -- nothing matches.

``Options`` (all optional):

* ``Availability`` (``StartTime`` required, ``EndTime`` defaults to 7 days on) -- for a
  recipient resolved to ONE local user, ``MergedFreeBusy``: one digit per 30 minutes from
  ``StartTime`` (0 free, 1 tentative, 2 busy, 3 out of office), from the same engine as EWS
  GetUserAvailability, so a recurring meeting blocks every occurrence
  (:mod:`pyexchangeserver.freebusy`). Availability status 163 where no data can be had (a
  contact outside this server, or a calendar the Default principal may not see). A window of less
  than 30 minutes or more than 42 days, or a time that does not parse, is a protocol error
  (root Status 5, as are more than 100 ``To`` or one longer than 256 characters).
* ``CertificateRetrieval`` 2 / 3 -- this server holds no S/MIME certificates (S/MIME is out of
  scope), so each resolved recipient answers ``Certificates`` Status 7 ("no valid certificate").
* ``Picture`` -- there are no GAL photos: each resolved recipient answers ``Picture``
  Status 173 ("the user does not have a contact photo").
* ``MaxCertificates`` / ``MaxAmbiguousRecipients`` -- 0..9999, anything else is a protocol error.

The server speaks protocol 16.x only, where every option above is supported. Distribution groups
are not directory objects here, so none resolve (and Availability 161 is never answered).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parseaddr

from sqlalchemy import select
from sqlalchemy.orm import Session

from ...content.recurrence import parse_instant
from ...freebusy import calendar_events, merged_bitmap
from ...store import Item, Mailbox, SpecialFolder, User, user_by_address
from ...store.service import folder_by_role
from ..wbxml import Element
from .base import EasContext, command, mailbox_for

RR = "ResolveRecipients"

#: [MS-ASCMD] 2.2.3.183: 1..100 ``To`` elements, each an ANR string of up to 256 characters.
MAX_TO = 100
MAX_TO_LENGTH = 256

#: [MS-ASCMD] 2.2.3.61.1: the span of an Availability request is 30 minutes .. 42 days (the
#: limit Exchange 2010+ uses); with no EndTime it is 7 days.
MIN_SPAN = timedelta(minutes=30)
MAX_SPAN = timedelta(days=42)
DEFAULT_SPAN = timedelta(days=7)
#: MergedFreeBusy resolution: one digit per 30 minutes ([MS-ASCMD] 2.2.3.107).
SLOT_MINUTES = 30

#: MaxCertificates / MaxAmbiguousRecipients bounds ([MS-ASCMD] 2.2.3.100 / 2.2.3.101), and the
#: suggestions returned when the request names no limit.
MAX_OPTION_VALUE = 9999
DEFAULT_MAX_AMBIGUOUS = 100

#: Recipient Type ([MS-ASCMD] 2.2.3.186.5).
TYPE_GAL = 1
TYPE_CONTACT = 2

#: Response Status ([MS-ASCMD] 2.2.3.177.12).
RESOLVED, AMBIGUOUS, AMBIGUOUS_PARTIAL, UNRESOLVED = 1, 2, 3, 4
#: Availability Status: success, and "no free/busy data can be had; do not reissue".
AVAILABILITY_OK, AVAILABILITY_DENIED = 1, 163
#: Certificates / Picture Status: no valid certificate, no photo.
NO_CERTIFICATE, NO_PHOTO = 7, 173
#: The common root Status for a request that breaks a limit or carries an invalid value.
PROTOCOL_ERROR = 5


class _InvalidRequestError(Exception):
    """The request breaks a limit or carries an unusable value: root Status 5."""


@dataclass(frozen=True, slots=True)
class _Recipient:
    kind: int  # TYPE_GAL / TYPE_CONTACT
    name: str
    address: str


@dataclass(frozen=True, slots=True)
class _Options:
    certificates: int = 1
    max_ambiguous: int = DEFAULT_MAX_AMBIGUOUS
    #: (start, end) of the requested free/busy span, None when Availability was not asked for.
    availability: tuple[datetime, datetime] | None = None
    picture: bool = False


def _integer(parent: Element, tag: str, low: int, high: int) -> int | None:
    child = parent.find(tag)
    if child is None:
        return None
    try:
        value = int((child.text or "").strip())
    except ValueError:
        raise _InvalidRequestError from None
    if not low <= value <= high:
        raise _InvalidRequestError
    return value


def _parse_options(request: Element) -> _Options:
    options = request.find("Options")
    if options is None:
        return _Options()
    certificates = _integer(options, "CertificateRetrieval", 1, 3)
    _integer(options, "MaxCertificates", 0, MAX_OPTION_VALUE)  # validated; there is nothing to cap
    max_ambiguous = _integer(options, "MaxAmbiguousRecipients", 0, MAX_OPTION_VALUE)
    availability = options.find("Availability")
    window = _span(availability) if availability is not None else None
    return _Options(
        certificates=certificates or 1,
        max_ambiguous=DEFAULT_MAX_AMBIGUOUS if max_ambiguous is None else max_ambiguous,
        availability=window,
        picture=options.find("Picture") is not None,
    )


def _span(availability: Element) -> tuple[datetime, datetime]:
    start_el, end_el = availability.find("StartTime"), availability.find("EndTime")
    start = parse_instant(start_el.text) if start_el is not None else None
    if start is None:  # missing (it is required) or not a dateTime
        raise _InvalidRequestError
    if end_el is None:
        return start, start + DEFAULT_SPAN
    end = parse_instant(end_el.text)
    if end is None or end < start + MIN_SPAN or end - start > MAX_SPAN:
        raise _InvalidRequestError
    return start, end


# --------------------------------------------------------------------------- #
# Finding recipients: the GAL (provisioned users) and the requester's Contacts
# --------------------------------------------------------------------------- #

_CONTACT_EMAIL_KEYS = tuple(f"eas:Contacts:Email{n}Address" for n in (1, 2, 3))
_CONTACT_NAME_KEYS = (
    "eas:Contacts:FileAs",
    "eas:Contacts:FirstName",
    "eas:Contacts:LastName",
    "eas:Contacts:CompanyName",
)


def _gal_entry(user: User) -> _Recipient:
    return _Recipient(TYPE_GAL, user.display_name or user.primary_address, user.primary_address)


def _gal_by_address(session: Session, text: str) -> User | None:
    """The active local user whose primary address or alias is exactly ``text``."""
    if "@" not in text:
        return None
    user = user_by_address(session, text)
    return user if user is not None and user.is_active else None


def _gal_matching(session: Session, needle: str) -> list[_Recipient]:
    """Active users any of whose name parts, nickname or addresses contain ``needle``."""
    found: list[_Recipient] = []
    for user in session.scalars(select(User).where(User.is_active.is_(True)).order_by(User.id)):
        parts = [
            user.display_name,
            user.given_name,
            user.surname,
            user.alias,
            user.primary_address,
            *(alias.address for alias in user.addresses),
        ]
        if any(needle in part.casefold() for part in parts if part):
            found.append(_gal_entry(user))
    return found


def _contacts(session: Session, mailbox: Mailbox) -> list[tuple[_Recipient, str]]:
    """The requester's Contacts that have an address: ``(recipient, search text)`` per address.

    The search text is everything a name match runs over (the name parts and the address).
    """
    folder = folder_by_role(session, mailbox.id, SpecialFolder.CONTACTS)
    if folder is None:  # pragma: no cover - default folders always exist
        return []
    entries: list[tuple[_Recipient, str]] = []
    items = session.scalars(
        select(Item)
        .where(Item.folder_id == folder.id, Item.is_associated.is_(False))
        .order_by(Item.mid)
    )
    for item in items:
        values = {p.prop_key: p.value_text for p in item.properties}
        names = [value for key in _CONTACT_NAME_KEYS if (value := values.get(key))]
        label = values.get("eas:Contacts:FileAs") or " ".join(
            filter(
                None, (values.get("eas:Contacts:FirstName"), values.get("eas:Contacts:LastName"))
            )
        )
        for key in _CONTACT_EMAIL_KEYS:
            address = parseaddr(values.get(key) or "")[1]
            if address:
                text = " ".join([*names, address]).casefold()
                entries.append(
                    (_Recipient(TYPE_CONTACT, label or item.subject or address, address), text)
                )
    return entries


def _find(session: Session, contacts: list[tuple[_Recipient, str]], text: str) -> list[_Recipient]:
    """Everything ``text`` could mean, best reading first.

    An exact SMTP address of a local user (or of a contact) is the one recipient it names. Else
    every GAL user and contact the string is found in -- GAL first, one entry per address -- and
    when several, one whose display name or nickname IS the string wins outright.
    """
    needle = text.strip().casefold()
    if not needle:
        return []
    user = _gal_by_address(session, needle)
    if user is not None:
        return [_gal_entry(user)]
    for recipient, _search in contacts:
        if recipient.address.casefold() == needle:
            return [recipient]
    matches: list[_Recipient] = []
    seen: set[str] = set()
    for recipient in [
        *_gal_matching(session, needle),
        *(r for r, search in contacts if needle in search),
    ]:
        if recipient.address.casefold() not in seen:
            seen.add(recipient.address.casefold())
            matches.append(recipient)
    if len(matches) > 1:
        named = [r for r in matches if r.name.casefold() == needle]
        if len(named) == 1:
            return named
    return matches


# --------------------------------------------------------------------------- #
# Building the response
# --------------------------------------------------------------------------- #


def _text(tag: str, value: str | int) -> Element:
    return Element(RR, tag, text=str(value))


def _availability(
    session: Session, recipient: _Recipient, window: tuple[datetime, datetime]
) -> Element:
    """Availability for ONE resolved recipient: MergedFreeBusy for a local user's calendar;
    163 where there is none to read (a contact of another server, or a calendar withheld)."""
    start, end = window
    element = Element(RR, "Availability")
    events = (
        calendar_events(session, recipient.address, start, end)
        if recipient.kind == TYPE_GAL
        else None
    )
    if events is None:
        element.add(_text("Status", AVAILABILITY_DENIED))
        return element
    element.add(_text("Status", AVAILABILITY_OK))
    digits = merged_bitmap(events, start, end, SLOT_MINUTES)
    if digits:
        element.add(_text("MergedFreeBusy", digits))
    return element


def _recipient_element(
    session: Session, recipient: _Recipient, options: _Options, *, exact: bool
) -> Element:
    """One ``Recipient``: Type, DisplayName, EmailAddress, then -- only for the one exact match
    of a ``To`` -- Availability, Certificates and Picture, in that schema order."""
    element = Element(RR, "Recipient")
    element.add(_text("Type", recipient.kind))
    element.add(_text("DisplayName", recipient.name))
    element.add(_text("EmailAddress", recipient.address))
    if not exact:
        return element
    if options.availability is not None:
        element.add(_availability(session, recipient, options.availability))
    if options.certificates in (2, 3):
        certificates = element.add(Element(RR, "Certificates"))
        certificates.add(_text("Status", NO_CERTIFICATE))
    if options.picture:
        element.add(Element(RR, "Picture")).add(_text("Status", NO_PHOTO))
    return element


def _response(
    session: Session,
    contacts: list[tuple[_Recipient, str]],
    to: str,
    options: _Options,
) -> Element:
    response = Element(RR, "Response")
    response.add(_text("To", to))
    matches = _find(session, contacts, to)
    if not matches:
        response.add(_text("Status", UNRESOLVED))
        return response
    if len(matches) == 1:
        response.add(_text("Status", RESOLVED))
        response.add(_text("RecipientCount", 1))
        response.add(_recipient_element(session, matches[0], options, exact=True))
        return response
    shown = matches[: options.max_ambiguous]
    partial = len(shown) < len(matches)
    response.add(_text("Status", AMBIGUOUS_PARTIAL if partial else AMBIGUOUS))
    response.add(_text("RecipientCount", len(matches)))
    for recipient in shown:
        response.add(_recipient_element(session, recipient, options, exact=False))
    return response


@command("ResolveRecipients")
def handle_resolve_recipients(ctx: EasContext) -> Element:
    root = Element(RR, "ResolveRecipients")
    request = ctx.request
    try:
        if request is None:
            raise _InvalidRequestError
        to = [child.text or "" for child in request.children if child.tag == "To"]
        if not 1 <= len(to) <= MAX_TO or any(len(text) > MAX_TO_LENGTH for text in to):
            raise _InvalidRequestError
        options = _parse_options(request)
    except _InvalidRequestError:
        root.add(_text("Status", PROTOCOL_ERROR))
        return root
    root.add(_text("Status", 1))
    contacts = _contacts(ctx.session, mailbox_for(ctx.session, ctx.user))
    for text in to:
        root.add(_response(ctx.session, contacts, text, options))
    return root
