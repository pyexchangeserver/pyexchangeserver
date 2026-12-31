"""Contact field rules the three front-ends share.

EAS, EWS and the web UI each read and write the same stored contact (one property bag). The rules
that decide what a contact is called, how its File As is built, which calendar day a birthday
stands for, what a photo may be and how a group's members are stored used to be written out in
each front-end. They live here once; ``eas.dataclasses.contacts``, ``ews.fieldmaps`` and
``web.apps.contacts.model`` call them (and re-export the names tests import from there).

Pure: this module imports only the standard library, never ``eas``, ``ews`` or ``web`` (a fresh-
interpreter test guards that). It owns the stored keys it needs.

What stays in the front-ends: EWS's DisplayName -> FileAs, FirstName synthesis and ``_eff_*``
injection ([MS-OXWSCONT] 3.1.4.1.2.4); EAS's replace semantics (nothing derived on EAS, MS-ASCMD
R879); the web's auto / keep / choice logic and its list name.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta

# ---- stored keys ------------------------------------------------------------------------------

_CONTACTS = "eas:Contacts"
FIRST_NAME = f"{_CONTACTS}:FirstName"
MIDDLE_NAME = f"{_CONTACTS}:MiddleName"
LAST_NAME = f"{_CONTACTS}:LastName"
SUFFIX = f"{_CONTACTS}:Suffix"
COMPANY = f"{_CONTACTS}:CompanyName"
FILE_AS = f"{_CONTACTS}:FileAs"

#: ``t:FileAsMappingType`` ([MS-OXWSCONT] 3.1.4.1.2.4), as stored beside the contact (EWS and web).
FILE_AS_MAPPING_KEY = "ews:contact:FileAsMapping"
#: A group's members: a JSON ``[{"Name", "EmailAddress"}, ...]`` row list on the ``IPM.DistList``.
DLIST_MEMBERS_KEY = "ews:dlist:Members"

# ---- photo ------------------------------------------------------------------------------------

#: Picture ceiling ([MS-ASCNTC] 2.2.2.51 / R384): 48 KB of base64 content. A device may not SEND a
#: larger one, and the server does not SERVE one over EAS.
PICTURE_MAX_BASE64 = 48 * 1024

#: The largest photo the EWS write path accepts: 1 MiB of base64 text (measured like
#: ``PICTURE_MAX_BASE64``). macOS Contacts sets photos far over EAS's 48 KB.
EWS_PHOTO_MAX_BASE64 = 1024 * 1024

#: ASCII whitespace, matching xs:base64Binary's lexical space (space, tab, CR, LF are all legal
#: between quartets); ``re.ASCII`` keeps ``\s`` from also eating Unicode whitespace.
_BASE64_WHITESPACE = re.compile(r"\s+", flags=re.ASCII)


def normalize_picture_base64(text: str) -> str:
    """Strip the ASCII whitespace a base64Binary payload may legally carry between quartets (MIME's
    76-column wrapping is the common case): the one normalization every reader and writer of the
    ``eas:Contacts:Picture`` bag applies, so a client that wraps its photo still round-trips."""
    return _BASE64_WHITESPACE.sub("", text)


def valid_picture_base64(text: str) -> bool:
    """Whether already-normalized ``text`` is well-formed base64 (RFC 4648 alphabet and padding,
    not just the right length): rejecting a malformed value is what keeps the shared picture bag
    decodable everywhere it is read."""
    try:
        base64.b64decode(text, validate=True)
    except ValueError:  # binascii.Error is a ValueError subclass
        return False
    return True


# ---- names ------------------------------------------------------------------------------------


def _part(values: Mapping[str, str | None], key: str) -> str:
    return (values.get(key) or "").strip()


def effective_names(values: Mapping[str, str | None]) -> tuple[str, str]:
    """``(FileAs, DisplayName)`` an EWS client expects of a contact that has none stored.

    An ActiveSync contact carries First/Middle/Last/Suffix/Company and no FileAs (iOS sends none,
    and [MS-ASCNTC] lets a server compute it). Exchange computes them the same way: FileAs is the
    default "Last, First" mapping (one part alone; the company when there is no person's name),
    DisplayName the parts in reading order ("First Middle Last Suffix"), else the company. A read
    helper: nothing is stored, and the EAS serializer never calls it (MS-ASCMD R879). Either is
    ``""`` for a part-less contact.
    """
    first, middle, last = (_part(values, k) for k in (FIRST_NAME, MIDDLE_NAME, LAST_NAME))
    suffix, company = _part(values, SUFFIX), _part(values, COMPANY)
    file_as = f"{last}, {first}" if first and last else (last or first or company)
    display = " ".join(name for name in (first, middle, last, suffix) if name) or company
    return file_as, display


def display_name(values: Mapping[str, str | None]) -> str:
    """The DisplayName an EWS client reads (``t:DisplayName``): the stored FileAs, else the
    effective display name; ``""`` when there is neither."""
    return values.get(FILE_AS) or effective_names(values)[1] or ""


#: Han, Kana and Hangul: in these the family name comes first, and mostly there is no blank.
_FAMILY_FIRST = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")


def person_name(values: Mapping[str, str | None]) -> str:
    """The name to write to a contact by: "First Last" when it has both, else its DisplayName. What
    a contact is filed under is often "Last, First", which is for the order of a list; whoever gets
    the mail reads this name in To. A Chinese, Japanese or Korean name keeps its own order, and the
    blank it may have in File As."""
    first, last = _part(values, FIRST_NAME), _part(values, LAST_NAME)
    if not (first and last):
        return display_name(values).strip()
    if _FAMILY_FIRST.match(first) and _FAMILY_FIRST.match(last):
        filed = " ".join(re.sub("[,\uff0c\u3001]", " ", _part(values, FILE_AS)).split())
        return filed if filed.replace(" ", "") == last + first else last + first
    return f"{first} {last}"


def without_blanks(name: str) -> str:
    """A Chinese, Japanese or Korean ``name`` as people write it, "" for any other."""
    parts = name.split()
    return "".join(parts) if parts and all(_FAMILY_FIRST.match(part) for part in parts) else ""


def compose_file_as(mapping: str, values: Mapping[str, str | None], display_name: str = "") -> str:
    """The FileAs string a mapping constructs from the contact's name parts, or ``""``.

    The wording is the spec's own: ``LastFirst`` is the last name immediately followed by the first
    (the East-Asian order, no separator), the ``...Space...`` mappings put a space between them, and
    the middle name follows the first after a space. A mapping that names the company wraps the
    person's name in parentheses behind it (or in front of it for the ``Company...`` ones); with no
    company the parentheses go too. ``None`` constructs nothing (the string is kept as written);
    ``DisplayName`` is the ``display_name`` the caller states.
    """
    first, middle, last = (_part(values, k) for k in (FIRST_NAME, MIDDLE_NAME, LAST_NAME))
    suffix, company = _part(values, SUFFIX), _part(values, COMPANY)

    def join(*pieces: str, sep: str = " ") -> str:
        return sep.join(piece for piece in pieces if piece)

    given = join(first, middle)  # "First Middle"
    comma = join(last, given, sep=", ")  # "Last, First Middle"
    run = join(f"{last}{first}", middle)  # "LastFirst Middle"
    spaced = join(last, first, middle)  # "Last First Middle"

    def after(name: str) -> str:  # "Name (Company)"
        return join(name, f"({company})" if company else "")

    def before(name: str) -> str:  # "Company (Name)"
        return join(company, f"({name})" if name else "") if company else name

    composed = {
        "LastCommaFirst": comma,
        "FirstSpaceLast": join(first, middle, last, suffix),
        "Company": company,
        "LastCommaFirstCompany": after(comma),
        "CompanyLastFirst": before(run),
        "LastFirst": run,
        "LastFirstCompany": after(run),
        "CompanyLastCommaFirst": before(comma),
        "LastFirstSuffix": join(f"{last}{first}", suffix),
        "LastSpaceFirstCompany": after(spaced),
        "CompanyLastSpaceFirst": before(spaced),
        "LastSpaceFirst": spaced,
        "DisplayName": display_name,
        "FirstName": first,
        "LastFirstMiddleSuffix": join(last, first, middle, suffix),
        "LastName": last,
        "Empty": "",
    }
    return composed.get(mapping, "")


def recomposed_file_as(
    merged: Mapping[str, str | None],
    mapping: str | None,
    *,
    triggered: bool,
    display_name: str = "",
) -> str:
    """The FileAs to write now, or ``""`` for "write nothing" ([MS-OXWSCONT] 3.1.4.1.2.4).

    ``merged`` is the contact's name state after the change; ``triggered`` is the caller's own
    "something this mapping builds from changed" (EWS UpdateItem: a name key or the mapping is in
    the change and no FileAs is; EWS CreateItem: no FileAs was stated; the web: a name part changed
    by value, or a new choice). No mapping, ``None``, or an empty composition write nothing, so a
    stored FileAs is never deleted by a recomposition.
    """
    if not triggered or not mapping or mapping == "None":
        return ""
    return compose_file_as(mapping, merged, display_name)


_NAME_KEYS = (FIRST_NAME, MIDDLE_NAME, LAST_NAME, SUFFIX, COMPANY)


def _constructed_file_as(values: Mapping[str, str | None]) -> str:
    """The FileAs the contact's own rule gives its name parts: its stored mapping, else the
    default "Last, First" reading (:func:`effective_names`)."""
    mapping = values.get(FILE_AS_MAPPING_KEY)
    if mapping:
        return compose_file_as(mapping, values, effective_names(values)[1])
    return effective_names(values)[0]


def renamed_file_as(
    before: Mapping[str, str | None], after: Mapping[str, str | None]
) -> str | None:
    """The FileAs a rename that did not state one must write, or None to leave it as it is.

    A device's rename (an iPhone sends first and last name and no FileAs, [MS-ASCNTC]) must
    reach the FileAs and DisplayName an EWS client reads, but only when the stored FileAs is the
    one the contact's rule built from its OLD name parts (:func:`_constructed_file_as`: the
    stored mapping, else "Last, First"): a FileAs somebody typed, or a mapping of ``None``
    ("keep the string as written"), stays. The answer is the FileAs built from the NEW parts
    (``""`` when they leave nothing to build it from: the caller drops the row). ``before`` /
    ``after`` are the contact's bag around the change.
    """
    stored = before.get(FILE_AS) or ""
    if not stored or before.get(FILE_AS_MAPPING_KEY) == "None":
        return None
    if all((before.get(key) or "") == (after.get(key) or "") for key in _NAME_KEYS):
        return None
    if stored != _constructed_file_as(before):
        return None
    return _constructed_file_as(after)


# ---- dates ------------------------------------------------------------------------------------


def calendar_date(instant: datetime) -> date:
    """The calendar date a stored birthday/anniversary instant stands for.

    iOS and Macs send midnight UTC (``1990-05-17T00:00:00.000Z``) or local midnight written in UTC
    (a UTC+1 phone: ``1990-05-16T23:00:00.000Z``). Read as an instant in UTC the second form is a
    day EARLY, which is how a birthday drifts a day every time it crosses protocols. Local midnight
    of any zone east of UTC lands after 12:00 UTC of the previous day, of any zone west of it at or
    before 12:00 UTC of the same day, so: after noon UTC means the next day. Midnight UTC, a
    noon-UTC "floating date" and every western zone keep their UTC date. The last day of the
    calendar has no next day and stays itself.
    """
    day = instant.date()
    if day == date.max:
        return day
    return day + timedelta(days=1) if instant.time() > time(12, 0) else day


# ---- group members ----------------------------------------------------------------------------


def read_members(raw: str | None) -> list[tuple[str, str]] | None:
    """A group's stored members as ``[(name, email), ...]`` in stored order, or None if corrupt.

    Empty or absent is ``[]``. A blob that is not JSON, or not a list, is None: the caller says what
    it does about that (EWS logs and drops it). A row counts when it is an object with a non-empty
    ``EmailAddress``; its values are read as text.
    """
    if not raw:
        return []
    try:
        rows = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    return [
        (str(row.get("Name", "")), str(row["EmailAddress"]))
        for row in rows
        if isinstance(row, dict) and row.get("EmailAddress")
    ]


def members_json(rows: Iterable[tuple[str, str]]) -> str | None:
    """``[(name, email), ...]`` as the stored members blob, or None for no rows (the caller then
    stores no key at all: the members-less byte-identity rule)."""
    stored = [{"Name": name, "EmailAddress": email} for name, email in rows]
    return json.dumps(stored) if stored else None
