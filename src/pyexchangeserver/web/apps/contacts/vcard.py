"""vCard 3.0 export of contacts (read only): one contact, a group, or all of them.

The text is what Apple Contacts reads: ``N``/``FN``, ``ORG`` (company; department), ``TITLE``,
``TEL``/``EMAIL``/``ADR`` with ``TYPE``, ``BDAY``, ``URL``, ``NOTE``, ``PHOTO`` (base64), and
Apple's ``X-ABDATE`` / ``X-ABRELATEDNAMES`` for the anniversary and the spouse. Lines end CRLF and
are folded at 75 octets (RFC 2426); ``\\``, ``;``, ``,`` and newlines are escaped.
"""

from __future__ import annotations

from .model import ExportedContact, Group, Member, address_of

#: Phone slot -> vCard TYPE parameters.
_PHONE_TYPES = {
    "MobilePhone": "CELL",
    "HomePhone": "HOME,VOICE",
    "HomePhone2": "HOME,VOICE",
    "BusinessPhone": "WORK,VOICE",
    "BusinessPhone2": "WORK,VOICE",
    "CompanyMainPhone": "WORK,PREF",
    "PrimaryPhone": "PREF",
    "HomeFax": "HOME,FAX",
    "BusinessFax": "WORK,FAX",
    "OtherFax": "FAX",
    "Pager": "PAGER",
    "CarPhone": "CAR",
    "AssistantPhone": "VOICE",
    "OtherTelephone": "VOICE",
}
_ADDRESS_TYPES = {"Home": "HOME", "Business": "WORK", "Other": "OTHER"}


def _escape(text: str) -> str:
    """A text value: ``\\``, ``;``, ``,`` escaped; CRLF, CR and LF are all one ``\\n`` (a lone CR
    left in a content line would end it for a reader)."""
    return (
        text.replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _fold(line: str) -> str:
    """Fold a content line at 75 octets without splitting a character."""
    raw = line.encode("utf-8")
    if len(raw) <= 75:
        return line
    parts: list[str] = []
    current = ""
    limit = 75
    for char in line:
        if len((current + char).encode("utf-8")) > limit:
            parts.append(current)
            current, limit = char, 74
        else:
            current += char
    parts.append(current)
    return "\r\n ".join(parts)


def vcard_of(exported: ExportedContact) -> str:
    """One contact as a ``BEGIN:VCARD`` ... ``END:VCARD`` block (CRLF lines, folded)."""
    c = exported.contact
    n = c.names
    lines = [
        "BEGIN:VCARD",
        "VERSION:3.0",
        "N:" + ";".join(_escape(p) for p in (n.last, n.first, n.middle, n.prefix, n.suffix)),
        "FN:" + _escape(n.display or (address_of(c.emails[0].value) if c.emails else "No Name")),
    ]
    if n.nickname:
        lines.append("NICKNAME:" + _escape(n.nickname))
    if n.company or c.department:
        lines.append(
            "ORG:" + _escape(n.company) + (";" + _escape(c.department) if c.department else "")
        )
    if c.job_title:
        lines.append("TITLE:" + _escape(c.job_title))
    for phone in c.phones:
        kind = _PHONE_TYPES.get(phone.slot, "VOICE")
        lines.append(f"TEL;TYPE={kind}:" + _escape(phone.value))
    for email in c.emails:
        lines.append("EMAIL;TYPE=INTERNET:" + _escape(address_of(email.value)))
    for im in c.messaging:
        lines.append("IMPP:im:" + _escape(im.value))
    for address in c.addresses:
        kind = _ADDRESS_TYPES.get(address.slot, "OTHER")
        parts = (address.street, address.city, address.state, address.postal, address.country)
        lines.append(f"ADR;TYPE={kind}:;;" + ";".join(_escape(p) for p in parts))
    if c.web_page:
        lines.append("URL:" + _escape(c.web_page))
    if c.birthday:
        lines.append("BDAY:" + c.birthday.isoformat())
    if c.anniversary:
        lines += [
            f"item1.X-ABDATE;type=pref:{c.anniversary.isoformat()}",
            "item1.X-ABLabel:_$!<Anniversary>!$_",
        ]
    if c.spouse:
        lines += [
            "item2.X-ABRELATEDNAMES;type=pref:" + _escape(c.spouse),
            "item2.X-ABLabel:_$!<Spouse>!$_",
        ]
    if c.notes:
        lines.append("NOTE:" + _escape(c.notes))
    if exported.photo:
        kind = exported.photo_type.removeprefix("image/").upper()
        lines.append(f"PHOTO;ENCODING=b;TYPE={kind}:{exported.photo}")
    lines.append("END:VCARD")
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def vcard_of_member(member: Member) -> str:
    """A group member that is not a contact: a card with the name and the address."""
    name = member.name or member.email
    lines = ["BEGIN:VCARD", "VERSION:3.0", f"N:{_escape(name)};;;;", f"FN:{_escape(name)}"]
    lines += [f"EMAIL;TYPE=INTERNET:{_escape(address_of(member.email))}", "END:VCARD"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def vcards_of_group(group: Group, contacts: list[ExportedContact]) -> str:
    """The members of ``group`` as vCards: the contacts that have a member's address, then the
    members that are no contact of the user's."""
    known: set[str] = set()
    cards = []
    for exported in contacts:
        mine = {address_of(e.value).casefold() for e in exported.contact.emails}
        if mine & group.addresses:
            cards.append(vcard_of(exported))
            known |= mine
    cards += [
        vcard_of_member(m) for m in group.members if address_of(m.email).casefold() not in known
    ]
    return "".join(cards)
