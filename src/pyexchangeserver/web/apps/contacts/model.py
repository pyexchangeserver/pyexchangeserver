"""Contacts: the typed layer over the store.

WRITE TABLE. Every stored key a web contact write touches, its stored format, and who
else writes it. ``E`` is the EAS data class (``eas/dataclasses/contacts.py``, the generic
``FlatDataClass``: ``eas:<namespace>:<Tag>``, text); ``W`` is the EWS write map
(``ews/fieldmaps.py`` ``CONTACT_WRITE_URIS`` + the dictionaries). The parity tests
(``tests/web/crn/test_contacts_parity.py``) check each row against the EWS CreateItem/UpdateItem
result and read it back through the EAS serializer.

stored key                           format                          written by
------------------------------------ ------------------------------- ----------------------------
eas:Contacts:Title                   text (prefix, "Dr")             E (EWS has no Prefix)
eas:Contacts:FirstName               text                            E; W contacts:GivenName
eas:Contacts:MiddleName              text                            E; W contacts:MiddleName
eas:Contacts:LastName                text                            E; W contacts:Surname
eas:Contacts:Suffix                  text                            E; W contacts:Generation
eas:Contacts2:NickName               text (legacy Alias row cleared) E; W contacts:Nickname
eas:Contacts:CompanyName             text                            E; W contacts:CompanyName
eas:Contacts:JobTitle                text                            E; W contacts:JobTitle
eas:Contacts:Department              text                            E; W contacts:Department
eas:Contacts:FileAs                  text, ONLY when the user sets   E; W contacts:FileAs
                                     "file as" (MS-ASCMD R879)
ews:contact:FileAsMapping            a t:FileAsMappingType name      W contacts:FileAsMapping
eas:Contacts:Email1Address, 2, 3     text                            E; W EmailAddresses Entry
eas:Contacts2:IMAddress, 2, 3        text                            E; W ImAddresses Entry
twelve phone keys (eas:Contacts:*PhoneNumber/Fax/Pager, eas:Contacts2:CompanyMainPhone)
                                     text                            E; W PhoneNumbers Entry
seven EWS-only phone keys (ews:contact:phone:PrimaryPhone, OtherTelephone, OtherFax,
Callback, Isdn, Telex, TtyTddPhone)  text                            W PhoneNumbers Entry
eas:Contacts:{Home,Business,Other}Address{Street,City,State,Country,PostalCode}
                                     text                            E; W PhysicalAddresses Entry
eas:Contacts:WebPage                 text                            E; W contacts:BusinessHomePage
eas:Contacts:Spouse                  text                            E; W contacts:SpouseName
eas:Contacts:Birthday                ``YYYY-MM-DDT00:00:00.000Z``    E; W contacts:Birthday
eas:Contacts:Anniversary             same                            E; W WeddingAnniversary
eas:Contacts:Picture                 base64 text, at most 48 KB      E (Add/Change guard);
                                                                     W CreateAttachment
Item.body + native_body_type 1       plain text (the notes)          E Body Type 1; W t:Body
Item.subject                         "" for a person, the name       W t:Subject / DisplayName
                                     for a group
ews:dlist:Members                    JSON [{"Name","EmailAddress"}]  W CreateItem t:DistributionList

The nickname is read from ``Contacts2:NickName``, else from the legacy ``Contacts:Alias`` (as EWS
reads it), and written to ``NickName`` with the ``Alias`` row cleared (as EWS writes it). Keys the
web never touches are left exactly as they are on every edit (AssistantName, OfficeLocation,
ManagerName, the Yomi names, Children, Categories, ...), so a phone or Mac value survives a web
save. The fixed slots (3 e-mails, 3 IM addresses, 19 phone slots, 3 addresses, 1
web page, 1 spouse) are the only places a value can go; the edit form offers the free ones.

Rules shared with EAS and EWS live in :mod:`pyexchangeserver.contactfields` (the
web imports nothing from ``ews``): the effective names (:func:`effective_names`,
:func:`display_name_of`), :func:`compose_file_as`, the birthday date rule (:func:`calendar_date`),
the photo rules (:func:`normalize_picture_base64`, :func:`valid_picture_base64`) and the group
members blob. The functions here are thin wrappers (the web's own key names and signatures).
"""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from email.utils import parseaddr

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .... import contactfields
from ....content.recurrence import parse_instant
from ....content.textconv import html_to_text
from ....eas.dataclasses.contacts import NS, NS2, PT_UNICODE
from ....store import (
    Folder,
    Item,
    ItemProperty,
    SpecialFolder,
    create_item,
    current_watermark,
    delete_item,
    touch_item,
    update_item,
)
from ....store import properties as store_properties
from ....store.service import folder_by_role
from ...core.prefs import get_prefs, set_pref
from ...core.textinput import strip_xml_illegal

CONTACT_CLASS = "IPM.Contact"
GROUP_CLASS = "IPM.DistList"

#: The stored key behind a group's members, and the File As mapping's: owned by ``contactfields``.
DLIST_MEMBERS_KEY = contactfields.DLIST_MEMBERS_KEY
FILE_AS_MAPPING_KEY = contactfields.FILE_AS_MAPPING_KEY
PICTURE_MAX_BASE64 = contactfields.PICTURE_MAX_BASE64
_EWS_PHONE = "ews:contact:phone"


def _key(tag: str, namespace: str = NS) -> str:
    return f"eas:{namespace}:{tag}"


TITLE = _key("Title")
FIRST_NAME = _key("FirstName")
MIDDLE_NAME = _key("MiddleName")
LAST_NAME = _key("LastName")
SUFFIX = _key("Suffix")
NICKNAME = _key("NickName", NS2)
LEGACY_NICKNAME = _key("Alias")
COMPANY = _key("CompanyName")
JOB_TITLE = _key("JobTitle")
DEPARTMENT = _key("Department")
FILE_AS = _key("FileAs")
WEB_PAGE = _key("WebPage")
SPOUSE = _key("Spouse")
BIRTHDAY = _key("Birthday")
ANNIVERSARY = _key("Anniversary")
PICTURE = _key("Picture")

#: (slot, label, stored key) -- the e-mail, IM, phone and address slots a contact has. The slot
#: names are the EWS dictionary keys (``CONTACT_*_ENTRIES``); a test compares the keys.
EMAIL_SLOTS = (
    ("EmailAddress1", "Email", _key("Email1Address")),
    ("EmailAddress2", "Email 2", _key("Email2Address")),
    ("EmailAddress3", "Email 3", _key("Email3Address")),
)
IM_SLOTS = (
    ("ImAddress1", "Messaging", _key("IMAddress", NS2)),
    ("ImAddress2", "Messaging 2", _key("IMAddress2", NS2)),
    ("ImAddress3", "Messaging 3", _key("IMAddress3", NS2)),
)
PHONE_SLOTS = (
    ("MobilePhone", "Mobile", _key("MobilePhoneNumber")),
    ("HomePhone", "Home", _key("HomePhoneNumber")),
    ("HomePhone2", "Home 2", _key("Home2PhoneNumber")),
    ("BusinessPhone", "Work", _key("BusinessPhoneNumber")),
    ("BusinessPhone2", "Work 2", _key("Business2PhoneNumber")),
    ("CompanyMainPhone", "Company Main", _key("CompanyMainPhone", NS2)),
    ("PrimaryPhone", "Main", f"{_EWS_PHONE}:PrimaryPhone"),
    ("HomeFax", "Home Fax", _key("HomeFaxNumber")),
    ("BusinessFax", "Work Fax", _key("BusinessFaxNumber")),
    ("OtherFax", "Other Fax", f"{_EWS_PHONE}:OtherFax"),
    ("Pager", "Pager", _key("PagerNumber")),
    ("CarPhone", "Car", _key("CarPhoneNumber")),
    ("RadioPhone", "Radio", _key("RadioPhoneNumber")),
    ("AssistantPhone", "Assistant", _key("AssistantPhoneNumber")),
    ("OtherTelephone", "Other", f"{_EWS_PHONE}:OtherTelephone"),
    ("Callback", "Callback", f"{_EWS_PHONE}:Callback"),
    ("Isdn", "ISDN", f"{_EWS_PHONE}:Isdn"),
    ("Telex", "Telex", f"{_EWS_PHONE}:Telex"),
    ("TtyTddPhone", "TTY/TDD", f"{_EWS_PHONE}:TtyTddPhone"),
)
#: The address slots: (slot, label, stored key prefix); the parts are :data:`ADDRESS_PARTS`.
ADDRESS_SLOTS = (
    ("Home", "Home", _key("HomeAddress")),
    ("Business", "Work", _key("BusinessAddress")),
    ("Other", "Other", _key("OtherAddress")),
)
#: (form/attribute name, key suffix, label).
ADDRESS_PARTS = (
    ("street", "Street", "Street"),
    ("city", "City", "City"),
    ("state", "State", "State"),
    ("postal", "PostalCode", "Postcode"),
    ("country", "Country", "Country"),
)

#: The "Contact Details" ⊕ menu: (attribute, label, stored key). First/last name are always shown.
DETAIL_FIELDS = (
    ("prefix", "Prefix", TITLE),
    ("middle", "Middle", MIDDLE_NAME),
    ("suffix", "Suffix", SUFFIX),
    ("nickname", "Nickname", NICKNAME),
    ("company", "Company", COMPANY),
    ("job_title", "Job Title", JOB_TITLE),
    ("department", "Department", DEPARTMENT),
)

#: What "File As" offers (the ``t:FileAsMappingType`` names with a sensible meaning).
FILE_AS_CHOICES = (
    ("LastCommaFirst", "Last, First"),
    ("FirstSpaceLast", "First Last"),
    ("LastSpaceFirst", "Last First"),
    ("Company", "Company"),
    ("LastCommaFirstCompany", "Last, First (Company)"),
    ("CompanyLastCommaFirst", "Company (Last, First)"),
)
FILE_AS_AUTO = "auto"
FILE_AS_KEEP = "keep"

_PHONE_KEYS = tuple(key for _slot, _label, key in PHONE_SLOTS)
_EMAIL_KEYS = tuple(key for _slot, _label, key in EMAIL_SLOTS)
_IM_KEYS = tuple(key for _slot, _label, key in IM_SLOTS)
_ADDRESS_KEYS = tuple(
    f"{prefix}{suffix}"
    for _slot, _label, prefix in ADDRESS_SLOTS
    for _n, suffix, _l in ADDRESS_PARTS
)
_DETAIL_KEYS = tuple(key for _attr, _label, key in DETAIL_FIELDS)

#: Everything the contact list needs of every contact (never the photo or the notes).
LIST_KEYS = (
    FIRST_NAME,
    MIDDLE_NAME,
    LAST_NAME,
    SUFFIX,
    NICKNAME,
    COMPANY,
    FILE_AS,
    *_EMAIL_KEYS,
)
#: What a search looks in: names, e-mails, company, phones.
SEARCH_KEYS = (FIRST_NAME, MIDDLE_NAME, LAST_NAME, NICKNAME, COMPANY, *_EMAIL_KEYS, *_PHONE_KEYS)
#: Every key the form reads or writes (a save replaces exactly these).
MANAGED_KEYS = frozenset(
    {
        FIRST_NAME,
        LAST_NAME,
        *_DETAIL_KEYS,
        LEGACY_NICKNAME,
        WEB_PAGE,
        SPOUSE,
        BIRTHDAY,
        ANNIVERSARY,
        *_EMAIL_KEYS,
        *_IM_KEYS,
        *_PHONE_KEYS,
        *_ADDRESS_KEYS,
    }
)

FIELD_LIMIT = 256
NOTES_LIMIT = 50_000
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")


def address_of(value: str) -> str:
    """The bare address of a stored e-mail value. A phone or a Mac may store the display-name form
    ``"Ann Lee" <ann@lee.example>`` ([MS-ASCNTC]; other server code reads it with ``parseaddr``
    too): that is ``ann@lee.example``; a plain address is itself."""
    text = value.strip()
    return parseaddr(text)[1] or text


def valid_email(value: str) -> bool:
    """Whether ``value`` is an address the form accepts: ``local@host``, or the display-name form
    around one."""
    text = value.strip()
    if _EMAIL.fullmatch(text):
        return True
    name, address = parseaddr(text)
    return bool(_EMAIL.fullmatch(address)) and (bool(name) or "<" in text)


# ---- rules shared with EAS and EWS (contactfields) ---------------------------------------------


def normalize_picture_base64(text: str) -> str:
    """Strip the ASCII whitespace base64 may carry between quartets."""
    return contactfields.normalize_picture_base64(text)


def valid_picture_base64(text: str) -> bool:
    """Whether the normalised text is well-formed base64."""
    return contactfields.valid_picture_base64(text)


def image_type(data: bytes) -> str | None:
    """``image/jpeg``, ``image/png`` or ``image/gif`` by the file's first bytes; None otherwise (the
    web serves a photo as an image, so anything else is refused when it is uploaded)."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return None


def effective_names(values: Mapping[str, str | None]) -> tuple[str, str]:
    """``(FileAs, DisplayName)`` computed from the name parts (read side only; nothing is stored):
    :func:`pyexchangeserver.contactfields.effective_names`."""
    return contactfields.effective_names(values)


def display_name_of(values: Mapping[str, str | None]) -> str:
    """The DisplayName an EWS client reads: the stored FileAs, else the computed display name;
    ``""`` when there is neither (:func:`pyexchangeserver.contactfields.display_name`)."""
    return contactfields.display_name(values)


def compose_file_as(mapping: str, values: Mapping[str, str | None]) -> str:
    """The FileAs string a ``t:FileAsMappingType`` constructs from the name parts, or ``""``
    (:func:`pyexchangeserver.contactfields.compose_file_as`; the form offers no ``DisplayName``
    mapping, so no display name is passed)."""
    return contactfields.compose_file_as(mapping, values)


def calendar_date(text: str | None) -> date | None:
    """The calendar date a stored birthday/anniversary stands for, or None. The text is read in
    every spelling a client stores (``content.recurrence.parse_instant``), then by
    :func:`pyexchangeserver.contactfields.calendar_date` (after noon UTC is the next day)."""
    instant = parse_instant(text)
    if instant is None:
        return None
    return contactfields.calendar_date(instant)


def stored_date(day: date) -> str:
    """A date as stored: midnight UTC of that calendar date, ``2026-07-13T00:00:00.000Z``."""
    return f"{day.isoformat()}T00:00:00.000Z"


# ---- read shapes ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Entry:
    """One filled slot: ``slot`` is the EWS dictionary key, ``label`` what the card shows."""

    slot: str
    label: str
    value: str


@dataclass(frozen=True, slots=True)
class AddressEntry:
    slot: str
    label: str
    street: str = ""
    city: str = ""
    state: str = ""
    postal: str = ""
    country: str = ""

    @property
    def lines(self) -> tuple[str, ...]:
        """The address as lines: street, "city state postcode", country."""
        regional = " ".join(part for part in (self.city, self.state, self.postal) if part)
        return tuple(line for line in (self.street, regional, self.country) if line)

    @property
    def one_line(self) -> str:
        return ", ".join(self.lines)


@dataclass(frozen=True, slots=True)
class Names:
    """The name parts of a contact (what the list and card print)."""

    prefix: str = ""
    first: str = ""
    middle: str = ""
    last: str = ""
    suffix: str = ""
    nickname: str = ""
    company: str = ""
    file_as: str = ""

    @property
    def display(self) -> str:
        """The name a person is shown under: the parts in reading order, else the company, else
        the stored FileAs; ``""`` when the contact has none of them."""
        _file_as, computed = effective_names(
            {
                FIRST_NAME: self.first,
                MIDDLE_NAME: self.middle,
                LAST_NAME: self.last,
                SUFFIX: self.suffix,
                COMPANY: self.company,
            }
        )
        return computed or self.file_as

    @property
    def sort_key(self) -> tuple[str, str, str]:
        """Last name, then first, then company (a company-only card sorts by the company)."""
        primary = self.last or self.first or self.company or self.file_as
        return (primary.casefold(), self.first.casefold(), self.company.casefold())

    @property
    def letter(self) -> str:
        """The index letter: the first letter of the sort name, ``#`` for anything else."""
        return self.letter_by(SORT_LAST)

    def sort_key_by(self, sort: str) -> tuple[str, str, str]:
        """:attr:`sort_key` for the user's Sort Order: by last name (the default) or first name
        (then last name, then company)."""
        if sort != SORT_FIRST:
            return self.sort_key
        primary = self.first or self.last or self.company or self.file_as
        return (primary.casefold(), self.last.casefold(), self.company.casefold())

    def letter_by(self, sort: str) -> str:
        """The index letter of the name the list is sorted on."""
        if sort == SORT_FIRST:
            primary = (self.first or self.last or self.company or self.file_as).strip()
        else:
            primary = (self.last or self.first or self.company or self.file_as).strip()
        first = primary[:1].upper()
        return first if first.isalpha() and first.isascii() else "#"

    def display_by(self, display: str) -> str:
        """The name as the user's Display Order writes it: ``Last, First Middle`` for last-first
        (when there is a last name and a first or middle one), else :attr:`display`."""
        given = " ".join(part for part in (self.first, self.middle) if part)
        if display == DISPLAY_LAST_FIRST and self.last and given:
            return f"{self.last}, {given}" + (f" {self.suffix}" if self.suffix else "")
        return self.display


#: The settings sheet (``/contacts/settings``): how the list is sorted and how names are written.
SORT_LAST, SORT_FIRST = "last", "first"
DISPLAY_FIRST_LAST, DISPLAY_LAST_FIRST = "first-last", "last-first"
SORT_KEY = "contacts.sort_order"
DISPLAY_KEY = "contacts.display_order"
SORT_CHOICES = ((SORT_FIRST, "First Name"), (SORT_LAST, "Last Name"))
DISPLAY_CHOICES = ((DISPLAY_FIRST_LAST, "First, Last"), (DISPLAY_LAST_FIRST, "Last, First"))


@dataclass(frozen=True, slots=True)
class ContactsPrefs:
    """The user's Contacts settings (``web_pref`` keys ``contacts.*``)."""

    sort: str = SORT_LAST
    display: str = DISPLAY_FIRST_LAST


def contacts_prefs(session: Session, user_id: int) -> ContactsPrefs:
    """The settings of ``user_id``; a missing or unknown value reads as the default."""
    stored = get_prefs(session, user_id, "contacts.")
    sort = stored.get(SORT_KEY, SORT_LAST)
    display = stored.get(DISPLAY_KEY, DISPLAY_FIRST_LAST)
    return ContactsPrefs(
        sort if sort in (SORT_LAST, SORT_FIRST) else SORT_LAST,
        display if display in (DISPLAY_FIRST_LAST, DISPLAY_LAST_FIRST) else DISPLAY_FIRST_LAST,
    )


def save_contacts_prefs(session: Session, user_id: int, sort: str, display: str) -> bool:
    """Store the settings; False (nothing stored) for a value the sheet does not offer."""
    if sort not in (SORT_LAST, SORT_FIRST) or display not in (
        DISPLAY_FIRST_LAST,
        DISPLAY_LAST_FIRST,
    ):
        return False
    set_pref(session, user_id, SORT_KEY, sort)
    set_pref(session, user_id, DISPLAY_KEY, display)
    return True


@dataclass(frozen=True, slots=True)
class ContactRow:
    """A contact as the list shows it."""

    mid: int
    change_number: int
    names: Names
    emails: tuple[str, ...]
    has_photo: bool


@dataclass(frozen=True, slots=True)
class Contact:
    """A whole contact as the card and the edit form show it."""

    mid: int
    change_number: int
    names: Names
    job_title: str
    department: str
    phones: tuple[Entry, ...]
    emails: tuple[Entry, ...]
    messaging: tuple[Entry, ...]
    addresses: tuple[AddressEntry, ...]
    web_page: str
    spouse: str
    birthday: date | None
    anniversary: date | None
    notes: str
    has_photo: bool
    file_as_mapping: str

    @property
    def is_company_only(self) -> bool:
        return not (self.names.first or self.names.last) and bool(self.names.company)


@dataclass(frozen=True, slots=True)
class Member:
    name: str
    email: str


@dataclass(frozen=True, slots=True)
class Group:
    """A contact group (``IPM.DistList``): the Mac and the web have them, the iPhone does not."""

    mid: int
    change_number: int
    name: str
    members: tuple[Member, ...]

    @property
    def addresses(self) -> frozenset[str]:
        return frozenset(address_of(member.email).casefold() for member in self.members)


@dataclass(frozen=True, slots=True)
class ContactsPage:
    """Everything the Contacts page reads, in one snapshot."""

    rows: tuple[ContactRow, ...]
    groups: tuple[Group, ...]
    total: int
    watermark: int
    prefs: ContactsPrefs = ContactsPrefs()


# ---- reading ------------------------------------------------------------------------------------


def contacts_folder(session: Session, mailbox_id: int) -> Folder | None:
    return folder_by_role(session, mailbox_id, SpecialFolder.CONTACTS)


def _names(values: Mapping[str, str | None]) -> Names:
    def get(key: str) -> str:
        return (values.get(key) or "").strip()

    return Names(
        prefix=get(TITLE),
        first=get(FIRST_NAME),
        middle=get(MIDDLE_NAME),
        last=get(LAST_NAME),
        suffix=get(SUFFIX),
        nickname=get(NICKNAME) or get(LEGACY_NICKNAME),
        company=get(COMPANY),
        file_as=get(FILE_AS),
    )


def _entries(values: Mapping[str, str | None], slots: tuple[tuple[str, str, str], ...]) -> tuple:
    return tuple(
        Entry(slot, label, value)
        for slot, label, key in slots
        if (value := (values.get(key) or "").strip())
    )


def _values_of(session: Session, item: Item, keys: tuple[str, ...] | None = None) -> dict:
    query = select(ItemProperty.prop_key, ItemProperty.value_text).where(
        ItemProperty.item_id == item.id
    )
    if keys is not None:
        query = query.where(ItemProperty.prop_key.in_(keys))
    return dict(session.execute(query).tuples().all())


def _notes_of(item: Item) -> str:
    body = item.body or ""
    if item.native_body_type == 2:
        return html_to_text(body).strip()
    return body.replace("\r\n", "\n").strip("\n")


def contact_of(item: Item, values: Mapping[str, str | None]) -> Contact:
    addresses = []
    for slot, label, prefix in ADDRESS_SLOTS:
        parts = {
            attr: (values.get(f"{prefix}{suffix}") or "").strip()
            for attr, suffix, _l in ADDRESS_PARTS
        }
        if any(parts.values()):
            addresses.append(AddressEntry(slot, label, **parts))
    picture = values.get(PICTURE) or ""
    return Contact(
        mid=item.mid,
        change_number=item.change_number,
        names=_names(values),
        job_title=(values.get(JOB_TITLE) or "").strip(),
        department=(values.get(DEPARTMENT) or "").strip(),
        phones=_entries(values, PHONE_SLOTS),
        emails=_entries(values, EMAIL_SLOTS),
        messaging=_entries(values, IM_SLOTS),
        addresses=tuple(addresses),
        web_page=(values.get(WEB_PAGE) or "").strip(),
        spouse=(values.get(SPOUSE) or "").strip(),
        birthday=calendar_date(values.get(BIRTHDAY)),
        anniversary=calendar_date(values.get(ANNIVERSARY)),
        notes=_notes_of(item),
        has_photo=bool(picture.strip()),
        file_as_mapping=(values.get(FILE_AS_MAPPING_KEY) or "").strip(),
    )


def _contact_item(session: Session, mailbox_id: int, mid: int, message_class: str) -> Item | None:
    """The item of this mailbox's Contacts folder with this ``mid`` and class; None otherwise (also
    for another mailbox's id: the lookup is scoped to the session's mailbox)."""
    folder = contacts_folder(session, mailbox_id)
    if folder is None:
        return None
    return session.scalar(
        select(Item).where(
            Item.mailbox_id == mailbox_id,
            Item.folder_id == folder.id,
            Item.mid == mid,
            Item.message_class == message_class,
        )
    )


def get_contact(session: Session, mailbox_id: int, mid: int) -> Contact | None:
    item = _contact_item(session, mailbox_id, mid, CONTACT_CLASS)
    return None if item is None else contact_of(item, _values_of(session, item))


def contact_photo(session: Session, mailbox_id: int, mid: int) -> tuple[bytes, str] | None:
    """The photo's bytes and image type, or None (no photo, or one that is not an image)."""
    item = _contact_item(session, mailbox_id, mid, CONTACT_CLASS)
    if item is None:
        return None
    text = normalize_picture_base64(_values_of(session, item, (PICTURE,)).get(PICTURE) or "")
    if not text:
        return None
    try:
        data = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        return None
    kind = image_type(data)
    return None if kind is None else (data, kind)


def _like_pattern(token: str) -> str:
    escaped = token.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def list_contacts(
    session: Session, mailbox_id: int, *, query: str = "", sort: str = SORT_LAST
) -> tuple[ContactRow, ...]:
    """The contacts, sorted by last name (or first name, ``sort``); ``query`` keeps those where
    EVERY word of it is in a name, an e-mail address, the company or a phone number (SQL)."""
    folder = contacts_folder(session, mailbox_id)
    if folder is None:
        return ()
    wanted = select(Item.id).where(Item.folder_id == folder.id, Item.message_class == CONTACT_CLASS)
    for token in query.split()[:6]:
        wanted = wanted.where(
            Item.id.in_(
                select(ItemProperty.item_id).where(
                    ItemProperty.prop_key.in_(SEARCH_KEYS),
                    func.lower(ItemProperty.value_text).like(_like_pattern(token), escape="\\"),
                )
            )
        )
    heads = session.execute(
        select(Item.id, Item.mid, Item.change_number).where(Item.id.in_(wanted))
    ).all()
    values_of: dict[int, dict[str, str | None]] = {head.id: {} for head in heads}
    for item_id, key, value in session.execute(
        select(ItemProperty.item_id, ItemProperty.prop_key, ItemProperty.value_text).where(
            ItemProperty.item_id.in_(wanted), ItemProperty.prop_key.in_(LIST_KEYS)
        )
    ):
        values_of[item_id][key] = value
    photos = set(
        session.scalars(
            select(ItemProperty.item_id).where(
                ItemProperty.item_id.in_(wanted),
                ItemProperty.prop_key == PICTURE,
                func.length(ItemProperty.value_text) > 0,
            )
        )
    )
    found = []
    for head in heads:
        values = values_of[head.id]
        emails = tuple(
            (values.get(key) or "").strip()
            for key in _EMAIL_KEYS
            if (values.get(key) or "").strip()
        )
        found.append(
            ContactRow(head.mid, head.change_number, _names(values), emails, head.id in photos)
        )
    return tuple(sorted(found, key=lambda row: (row.names.sort_key_by(sort), row.mid)))


def _members_of(raw: str | None) -> tuple[Member, ...]:
    """A group's stored members (a corrupt blob has none): ``contactfields.read_members``."""
    return tuple(Member(name, email) for name, email in contactfields.read_members(raw) or ())


def list_groups(session: Session, mailbox_id: int) -> tuple[Group, ...]:
    folder = contacts_folder(session, mailbox_id)
    if folder is None:
        return ()
    items = session.execute(
        select(Item.id, Item.mid, Item.change_number, Item.subject).where(
            Item.folder_id == folder.id, Item.message_class == GROUP_CLASS
        )
    ).all()
    members = dict(
        session.execute(
            select(ItemProperty.item_id, ItemProperty.value_text).where(
                ItemProperty.item_id.in_([row.id for row in items]),
                ItemProperty.prop_key == DLIST_MEMBERS_KEY,
            )
        )
        .tuples()
        .all()
    )
    groups = [
        Group(row.mid, row.change_number, row.subject, _members_of(members.get(row.id)))
        for row in items
    ]
    return tuple(sorted(groups, key=lambda group: (group.name.casefold(), group.mid)))


def get_group(session: Session, mailbox_id: int, mid: int) -> Group | None:
    return next((g for g in list_groups(session, mailbox_id) if g.mid == mid), None)


def contacts_page(
    session: Session, mailbox_id: int, *, query: str = "", user_id: int | None = None
) -> ContactsPage:
    """The page's data in one read; a group filter is the caller's (it knows the members). With
    ``user_id`` the list follows that user's Sort Order."""
    prefs = contacts_prefs(session, user_id) if user_id is not None else ContactsPrefs()
    rows = list_contacts(session, mailbox_id, query=query, sort=prefs.sort)
    groups = list_groups(session, mailbox_id)
    folder = contacts_folder(session, mailbox_id)
    total = (
        session.scalar(
            select(func.count(Item.id)).where(
                Item.folder_id == folder.id, Item.message_class == CONTACT_CLASS
            )
        )
        or 0
        if folder is not None
        else 0
    )
    return ContactsPage(rows, groups, total, current_watermark(session, mailbox_id), prefs)


def grouped_by_letter(
    rows: tuple[ContactRow, ...], sort: str = SORT_LAST
) -> list[tuple[str, list[ContactRow]]]:
    """The rows (already sorted) in sections by index letter, ``#`` (names that start with
    something else) last, as iCloud lists them."""
    sections: dict[str, list[ContactRow]] = {}
    for row in rows:
        sections.setdefault(row.names.letter_by(sort), []).append(row)
    letters = sorted(sections, key=lambda letter: (letter == "#", letter))
    return [(letter, sections[letter]) for letter in letters]


def in_group(row: ContactRow, group: Group) -> bool:
    """Whether a contact is a member: one of its e-mail addresses is among the members'."""
    return any(address_of(email).casefold() in group.addresses for email in row.emails)


def groups_of(row_emails: tuple[str, ...], groups: tuple[Group, ...]) -> tuple[Group, ...]:
    lowered = {address_of(email).casefold() for email in row_emails}
    return tuple(group for group in groups if lowered & group.addresses)


# ---- write inputs -----------------------------------------------------------------------------


@dataclass(slots=True)
class AddressInput:
    slot: str
    street: str = ""
    city: str = ""
    state: str = ""
    postal: str = ""
    country: str = ""

    @property
    def filled(self) -> bool:
        return any(
            part.strip() for part in (self.street, self.city, self.state, self.postal, self.country)
        )


@dataclass(slots=True)
class ContactInput:
    """What the edit form sends. ``phones``/``emails``/``messaging`` are ``(slot, value)`` in the
    order of the form; ``birthday``/``anniversary`` are ISO dates (``""`` for none)."""

    prefix: str = ""
    first: str = ""
    middle: str = ""
    last: str = ""
    suffix: str = ""
    nickname: str = ""
    company: str = ""
    job_title: str = ""
    department: str = ""
    phones: list[tuple[str, str]] = field(default_factory=list)
    emails: list[tuple[str, str]] = field(default_factory=list)
    messaging: list[tuple[str, str]] = field(default_factory=list)
    addresses: list[AddressInput] = field(default_factory=list)
    web_page: str = ""
    spouse: str = ""
    birthday: str = ""
    anniversary: str = ""
    notes: str = ""
    file_as: str = FILE_AS_AUTO
    #: ``keep`` | ``replace`` | ``remove``; ``photo`` is the base64 of a replacement.
    photo_action: str = "keep"
    photo: str = ""


def input_of(contact: Contact) -> ContactInput:
    """The form's starting values for an existing contact."""
    n = contact.names
    if n.file_as and not contact.file_as_mapping:
        file_as = FILE_AS_KEEP
    else:
        file_as = (
            contact.file_as_mapping if contact.file_as_mapping in _CHOICE_NAMES else FILE_AS_AUTO
        )
        if contact.file_as_mapping and file_as == FILE_AS_AUTO and n.file_as:
            file_as = FILE_AS_KEEP
    return ContactInput(
        prefix=n.prefix,
        first=n.first,
        middle=n.middle,
        last=n.last,
        suffix=n.suffix,
        nickname=n.nickname,
        company=n.company,
        job_title=contact.job_title,
        department=contact.department,
        phones=[(e.slot, e.value) for e in contact.phones],
        emails=[(e.slot, e.value) for e in contact.emails],
        messaging=[(e.slot, e.value) for e in contact.messaging],
        addresses=[
            AddressInput(a.slot, a.street, a.city, a.state, a.postal, a.country)
            for a in contact.addresses
        ],
        web_page=contact.web_page,
        spouse=contact.spouse,
        birthday=contact.birthday.isoformat() if contact.birthday else "",
        anniversary=contact.anniversary.isoformat() if contact.anniversary else "",
        notes=contact.notes,
        file_as=file_as,
    )


_CHOICE_NAMES = frozenset(name for name, _label in FILE_AS_CHOICES)
_PHONE_BY_SLOT = {slot: key for slot, _label, key in PHONE_SLOTS}
_EMAIL_BY_SLOT = {slot: key for slot, _label, key in EMAIL_SLOTS}
_IM_BY_SLOT = {slot: key for slot, _label, key in IM_SLOTS}
_ADDRESS_BY_SLOT = {slot: prefix for slot, _label, prefix in ADDRESS_SLOTS}


def free_slots(
    slots: tuple[tuple[str, str, str], ...], used: list[tuple[str, str]], keep: str = ""
) -> list[tuple[str, str]]:
    """``(slot, label)`` of the slots still free, plus ``keep`` (the slot of the row asking)."""
    taken = {slot for slot, _value in used}
    return [(slot, label) for slot, label, _key in slots if slot not in taken or slot == keep]


def parse_iso_date(text: str) -> date | None:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


#: The ``str`` fields of a :class:`ContactInput`.
_TEXT_FIELDS = (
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
    "file_as",
    "photo_action",
    "photo",
)


def clean_input(data: ContactInput) -> ContactInput:
    """The input without the characters XML 1.0 cannot carry (see ``core.textinput``): what a Mac
    reads over EWS must stay well-formed XML whatever was typed or pasted. A copy; TAB, LF and CR
    (the notes' lines) stay."""

    def rows(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return [(strip_xml_illegal(slot), strip_xml_illegal(value)) for slot, value in pairs]

    return replace(
        data,
        **{name: strip_xml_illegal(getattr(data, name)) for name in _TEXT_FIELDS},
        phones=rows(data.phones),
        emails=rows(data.emails),
        messaging=rows(data.messaging),
        addresses=[
            AddressInput(
                strip_xml_illegal(address.slot),
                strip_xml_illegal(address.street),
                strip_xml_illegal(address.city),
                strip_xml_illegal(address.state),
                strip_xml_illegal(address.postal),
                strip_xml_illegal(address.country),
            )
            for address in data.addresses
        ],
    )


def validate(data: ContactInput, stored_emails: frozenset[str] = frozenset()) -> dict[str, str]:
    """Field errors for the form, keyed by field; ``{}`` when it can be saved. Never raises.

    ``stored_emails`` are the addresses the contact already has: a value the user did not change is
    not judged again (a phone or a Mac may have stored the display-name form, and that must not
    block every other edit of the card)."""
    errors: dict[str, str] = {}
    texts = {
        "prefix": data.prefix,
        "first": data.first,
        "middle": data.middle,
        "last": data.last,
        "suffix": data.suffix,
        "nickname": data.nickname,
        "company": data.company,
        "job_title": data.job_title,
        "department": data.department,
        "web_page": data.web_page,
        "spouse": data.spouse,
    }
    for name, text in texts.items():
        if len(text) > FIELD_LIMIT:
            errors[name] = f"At most {FIELD_LIMIT} characters."
    if len(data.notes) > NOTES_LIMIT:
        errors["notes"] = f"At most {NOTES_LIMIT} characters."
    for name, rows, table, limit in (
        ("phones", data.phones, _PHONE_BY_SLOT, len(PHONE_SLOTS)),
        ("emails", data.emails, _EMAIL_BY_SLOT, len(EMAIL_SLOTS)),
        ("messaging", data.messaging, _IM_BY_SLOT, len(IM_SLOTS)),
    ):
        slots = [slot for slot, value in rows if value.strip()]
        if any(slot not in table for slot in slots) or len(slots) > limit:
            errors[name] = "Pick one of the labels offered."
        elif len(set(slots)) != len(slots):
            errors[name] = "Each label can be used once (Exchange has one slot for it)."
        elif any(len(value) > FIELD_LIMIT for _slot, value in rows):
            errors[name] = f"At most {FIELD_LIMIT} characters."
    for _slot, value in data.emails:
        text = value.strip()
        if text and text not in stored_emails and not valid_email(text):
            errors["emails"] = f"{text!r} is not an e-mail address."
    slots = [address.slot for address in data.addresses if address.filled]
    if any(slot not in _ADDRESS_BY_SLOT for slot in slots) or len(set(slots)) != len(slots):
        errors["addresses"] = "Each address label (Home, Work, Other) can be used once."
    for address in data.addresses:
        if any(
            len(part) > FIELD_LIMIT
            for part in (
                address.street,
                address.city,
                address.state,
                address.postal,
                address.country,
            )
        ):
            errors["addresses"] = f"At most {FIELD_LIMIT} characters per line."
    for name, text in (("birthday", data.birthday), ("anniversary", data.anniversary)):
        if text.strip() and parse_iso_date(text) is None:
            errors[name] = "Enter a date."
    if data.file_as not in {FILE_AS_AUTO, FILE_AS_KEEP, *_CHOICE_NAMES}:
        errors["file_as"] = "Pick one of the choices offered."
    if data.photo_action not in {"keep", "replace", "remove"}:
        errors["photo"] = "Unknown photo action."
    elif data.photo_action == "replace":
        problem = photo_problem(data.photo)
        if problem:
            errors["photo"] = problem
    if not errors and not _has_identity(data):
        errors["first"] = "Enter a name, a company or an e-mail address."
    return errors


def _has_identity(data: ContactInput) -> bool:
    return any(
        text.strip()
        for text in (data.first, data.last, data.company, *(v for _s, v in data.emails))
    )


def photo_problem(text: str) -> str:
    """Why a replacement photo is refused, else ``""``: over 48 KB of base64, not base64, or not an
    image (the EAS Add/Change guard's two rules, plus the image check)."""
    normalized = normalize_picture_base64(text)
    if not normalized:
        return "Choose a photo."
    if len(normalized) > PICTURE_MAX_BASE64:
        return "That photo is too large (the phone allows 48 KB); it was not shrunk."
    if not valid_picture_base64(normalized):
        return "That is not a usable photo."
    if image_type(base64.b64decode(normalized)) is None:
        return "Photos must be JPEG, PNG or GIF."
    return ""


# ---- writing ----------------------------------------------------------------------------------


def stored_changes(data: ContactInput, before: Mapping[str, str | None]) -> dict[str, str | None]:
    """The stored-key changes of a save (a ``None`` value deletes the key), for the managed keys
    only. ``before`` is the contact's bag as it is now (``{}`` for a new contact); it matters for
    the FileAs rule: FileAs is stored only when the user chose a "file as", never invented."""
    changes: dict[str, str | None] = dict.fromkeys(MANAGED_KEYS)

    def put(key: str, text: str) -> None:
        text = text.strip()
        changes[key] = text or None

    put(FIRST_NAME, data.first)
    put(LAST_NAME, data.last)
    put(TITLE, data.prefix)
    put(MIDDLE_NAME, data.middle)
    put(SUFFIX, data.suffix)
    put(NICKNAME, data.nickname)
    put(COMPANY, data.company)
    put(JOB_TITLE, data.job_title)
    put(DEPARTMENT, data.department)
    put(WEB_PAGE, data.web_page)
    put(SPOUSE, data.spouse)
    for rows, table in (
        (data.phones, _PHONE_BY_SLOT),
        (data.emails, _EMAIL_BY_SLOT),
        (data.messaging, _IM_BY_SLOT),
    ):
        for slot, value in rows:
            # an empty row is no value: it must not wipe the filled one a row before it put on
            # the same label (validate() ignores empty rows when it counts the labels)
            if slot in table and value.strip():
                put(table[slot], value)
    for address in data.addresses:
        prefix = _ADDRESS_BY_SLOT.get(address.slot)
        if prefix is None or not address.filled:
            continue
        for attr, suffix, _label in ADDRESS_PARTS:
            put(f"{prefix}{suffix}", getattr(address, attr))
    for key, text in ((BIRTHDAY, data.birthday), (ANNIVERSARY, data.anniversary)):
        day = parse_iso_date(text) if text.strip() else None
        changes[key] = stored_date(day) if day else None
    if data.photo_action == "replace":
        changes[PICTURE] = normalize_picture_base64(data.photo)
    elif data.photo_action == "remove" and PICTURE in before:
        # Kept as an empty value, as when a phone clears it: every reader takes that for no photo,
        # and it is how the next Sync tells the phones (a Picture that is not there is "unchanged").
        changes[PICTURE] = ""
    merged = {k: v for k, v in before.items() if k not in MANAGED_KEYS}
    merged.update({k: v for k, v in changes.items() if v is not None})
    if data.file_as == FILE_AS_AUTO:
        stored = before.get(FILE_AS_MAPPING_KEY)
        if (
            stored
            and stored != "None"
            and stored not in _CHOICE_NAMES
            and not (before.get(FILE_AS) or "").strip()
        ):
            # A mapping the form does not offer (Empty, DisplayName ...) with
            # no FileAs stored is shown as "automatic" by the form itself (input_of), so "auto" here
            # means "unchanged" and the mapping stays. With a FileAs stored the form shows "keep",
            # and choosing automatic (or removing the row) is the user's own clear.
            return changes
        changes[FILE_AS] = None
        changes[FILE_AS_MAPPING_KEY] = None
        return changes
    # Otherwise FileAs is written only when the user changed what it is built from: the "file as"
    # choice, or a name part of an existing mapping; anything else leaves the stored FileAs (and a
    # mapping the form does not offer, DisplayName or Empty, or a Mac's own string) exactly as it
    # is. An empty composition is never written (EWS: ``if composed:``).
    stored_mapping = before.get(FILE_AS_MAPPING_KEY)
    chosen = data.file_as != FILE_AS_KEEP and data.file_as != stored_mapping
    mapping = stored_mapping if data.file_as == FILE_AS_KEEP else data.file_as
    if not mapping or mapping == "None":
        return changes
    if chosen:
        changes[FILE_AS_MAPPING_KEY] = mapping
    composed = contactfields.recomposed_file_as(
        merged, mapping, triggered=chosen or _names_changed(before, merged)
    )
    if composed:
        changes[FILE_AS] = composed
    return changes


#: What ``contactfields.compose_file_as`` builds a FileAs from.
_FILE_AS_PARTS = (FIRST_NAME, MIDDLE_NAME, LAST_NAME, SUFFIX, COMPANY)


def _names_changed(before: Mapping[str, str | None], after: Mapping[str, str | None]) -> bool:
    """Whether a name part (or the company) differs between the stored bag and the saved one."""
    return any(
        (before.get(key) or "").strip() != (after.get(key) or "").strip() for key in _FILE_AS_PARTS
    )


def _apply(item: Item, changes: Mapping[str, str | None]) -> None:
    """Write stored-key changes onto the item's property bag (None removes)."""
    store_properties.apply_property_changes(item, changes)


@dataclass(frozen=True, slots=True)
class Saved:
    """The outcome of a write: ``contact`` when it was written, else ``problem``
    (``errors`` | ``conflict`` | ``missing``)."""

    contact: Contact | None = None
    problem: str = ""
    errors: dict[str, str] = field(default_factory=dict)


def create_contact(session: Session, mailbox_id: int, data: ContactInput) -> Saved:
    data = clean_input(data)
    errors = validate(data)
    if errors:
        return Saved(problem="errors", errors=errors)
    folder = contacts_folder(session, mailbox_id)
    if folder is None:
        return Saved(problem="missing")
    changes = stored_changes(data, {})
    item = create_item(
        session,
        folder=folder,
        message_class=CONTACT_CLASS,
        subject="",
        native_body_type=1 if data.notes.strip() else None,
        body=data.notes.strip("\n") if data.notes.strip() else None,
        properties=[
            ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
            for key, value in changes.items()
            if value is not None
        ],
    )
    return Saved(contact=contact_of(item, _values_of(session, item)))


def update_contact(
    session: Session, mailbox_id: int, mid: int, change_number: int, data: ContactInput
) -> Saved:
    """Save the form onto a contact, unless it changed elsewhere since the form was made."""
    item = _contact_item(session, mailbox_id, mid, CONTACT_CLASS)
    if item is None:
        return Saved(problem="missing")
    if item.change_number != change_number:
        return Saved(problem="conflict")
    data = clean_input(data)
    before = _values_of(session, item)
    stored_emails = frozenset((before.get(key) or "").strip() for key in _EMAIL_KEYS)
    errors = validate(data, stored_emails)
    if errors:
        return Saved(problem="errors", errors=errors)
    current_notes = _notes_of(item)
    _apply(item, stored_changes(data, before))
    if data.notes.strip("\n") != current_notes:
        item.body = data.notes.strip("\n") or None
        item.native_body_type = 1 if data.notes.strip() else None
    update_item(session, item)
    return Saved(contact=contact_of(item, _values_of(session, item)))


def existing_contact_mids(session: Session, mailbox_id: int, mids: list[int]) -> list[int]:
    """The ``mids`` that are contacts of this mailbox, in the order given (the ones a delete would
    really remove: what its confirmation counts)."""
    folder = contacts_folder(session, mailbox_id)
    if folder is None or not mids:
        return []
    found = set(
        session.scalars(
            select(Item.mid).where(
                Item.folder_id == folder.id,
                Item.message_class == CONTACT_CLASS,
                Item.mid.in_(mids),
            )
        )
    )
    return [mid for mid in mids if mid in found]


def delete_contact(session: Session, mailbox_id: int, mid: int) -> bool:
    """Delete the contact for good (a tombstone for the phone and the Mac); False when it is not
    there. Its place in the groups goes with it: members are addresses, not links."""
    item = _contact_item(session, mailbox_id, mid, CONTACT_CLASS)
    if item is None:
        return False
    delete_item(session, item)
    return True


# ---- groups -------------------------------------------------------------------------------------


def clean_group_name(name: str) -> str:
    return " ".join(strip_xml_illegal(name).split())[:FIELD_LIMIT]


def create_group(session: Session, mailbox_id: int, name: str) -> Group | None:
    """A new, empty group named ``name``; None for a blank name or one already in use."""
    name = clean_group_name(name)
    folder = contacts_folder(session, mailbox_id)
    if not name or folder is None:
        return None
    if any(group.name.casefold() == name.casefold() for group in list_groups(session, mailbox_id)):
        return None
    item = create_item(session, folder=folder, message_class=GROUP_CLASS, subject=name)
    return Group(item.mid, item.change_number, name, ())


def rename_group(session: Session, mailbox_id: int, mid: int, name: str) -> Group | None:
    name = clean_group_name(name)
    item = _contact_item(session, mailbox_id, mid, GROUP_CLASS)
    if item is None or not name:
        return None
    others = (g for g in list_groups(session, mailbox_id) if g.mid != mid)
    if any(group.name.casefold() == name.casefold() for group in others):
        return None
    update_item(session, item, subject=name)
    return get_group(session, mailbox_id, mid)


def delete_group(session: Session, mailbox_id: int, mid: int) -> bool:
    item = _contact_item(session, mailbox_id, mid, GROUP_CLASS)
    if item is None:
        return False
    delete_item(session, item)
    return True


def _store_members(item: Item, members: tuple[Member, ...]) -> None:
    _apply(
        item, {DLIST_MEMBERS_KEY: contactfields.members_json((m.name, m.email) for m in members)}
    )


def add_to_group(session: Session, mailbox_id: int, group_mid: int, contact_mid: int) -> str:
    """Add a contact to a group by its first e-mail address (a member is a name and an address).
    ``""`` when done, else why not: ``missing`` | ``no-email``."""
    item = _contact_item(session, mailbox_id, group_mid, GROUP_CLASS)
    contact = get_contact(session, mailbox_id, contact_mid)
    if item is None or contact is None:
        return "missing"
    if not contact.emails:
        return "no-email"
    current = _members_of(_values_of(session, item, (DLIST_MEMBERS_KEY,)).get(DLIST_MEMBERS_KEY))
    address = address_of(contact.emails[0].value)
    name = contact.names.display
    if any(address_of(m.email).casefold() == address.casefold() for m in current):
        return ""
    _store_members(item, (*current, Member(name, address)))
    touch_item(session, item)
    return ""


def remove_from_group(session: Session, mailbox_id: int, group_mid: int, address: str) -> bool:
    """Remove the member with this address (any case); False when the group is not there."""
    item = _contact_item(session, mailbox_id, group_mid, GROUP_CLASS)
    if item is None:
        return False
    current = _members_of(_values_of(session, item, (DLIST_MEMBERS_KEY,)).get(DLIST_MEMBERS_KEY))
    wanted = address_of(address).casefold()
    kept = tuple(m for m in current if address_of(m.email).casefold() != wanted)
    if len(kept) != len(current):
        _store_members(item, kept)
        touch_item(session, item)
    return True


def remove_contact_from_group(
    session: Session, mailbox_id: int, group_mid: int, contact_mid: int
) -> bool:
    """Remove every member whose address is one of the contact's."""
    contact = get_contact(session, mailbox_id, contact_mid)
    if contact is None or _contact_item(session, mailbox_id, group_mid, GROUP_CLASS) is None:
        return False
    for email in contact.emails:
        remove_from_group(session, mailbox_id, group_mid, email.value)
    return True


# ---- export -----------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ExportedContact:
    """A contact with its photo (base64, ``""`` for none), for a vCard."""

    contact: Contact
    photo: str
    photo_type: str


def contacts_for_export(
    session: Session, mailbox_id: int, mids: tuple[int, ...] | None = None
) -> list[ExportedContact]:
    """Whole contacts (all of them, or those with these ``mid``), in list order, for export."""
    folder = contacts_folder(session, mailbox_id)
    if folder is None:
        return []
    query = select(Item).where(Item.folder_id == folder.id, Item.message_class == CONTACT_CLASS)
    if mids is not None:
        query = query.where(Item.mid.in_(mids))
    exported = []
    for item in session.scalars(query):
        values = _values_of(session, item)
        text = normalize_picture_base64(values.get(PICTURE) or "")
        kind = ""
        if text:
            try:
                kind = image_type(base64.b64decode(text, validate=True)) or ""
            except (ValueError, binascii.Error):
                kind = ""
        exported.append(ExportedContact(contact_of(item, values), text if kind else "", kind))
    return sorted(exported, key=lambda e: (e.contact.names.sort_key, e.contact.mid))
