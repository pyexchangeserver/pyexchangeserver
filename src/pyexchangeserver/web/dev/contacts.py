"""Dev-instance seed data for Contacts (owned by its lane): about fifteen people and cards with
photos, three groups (``IPM.DistList``), a company card, instant-message addresses, birthdays and
anniversaries. Written through the Contacts model, i.e. ``store.service`` (what the phone and the
Mac would see)."""

from __future__ import annotations

import base64
import struct
import zlib

from sqlalchemy.orm import Session

from ...store import Mailbox
from ..apps.contacts import model

#: (first, last, company, job title, e-mail, mobile, birthday, notes, photo colour or None)
PEOPLE = (
    (
        "Grace",
        "Hopper",
        "US Navy",
        "Rear Admiral",
        "grace.hopper@navy.example",
        "+1 555 0101",
        "1906-12-09",
        'Wrote the first compiler.\nCoined "debugging".',
        (0x1F, 0x6F, 0xB2),
    ),
    (
        "Alan",
        "Turing",
        "Bletchley Park",
        "Mathematician",
        "alan@bletchley.example",
        "+44 7700 900101",
        "1912-06-23",
        "",
        (0x8A, 0x4F, 0xB5),
    ),
    (
        "Ada",
        "Lovelace",
        "",
        "Analyst",
        "ada@analytical.example",
        "",
        "1815-12-10",
        "",
        (0xC0, 0x4B, 0x5F),
    ),
    (
        "Katherine",
        "Johnson",
        "NASA",
        "Mathematician",
        "katherine.johnson@nasa.example",
        "+1 555 0104",
        "1918-08-26",
        "",
        (0x2E, 0x8B, 0x57),
    ),
    (
        "Margaret",
        "Hamilton",
        "MIT",
        "Director",
        "margaret@mit.example",
        "+1 555 0105",
        "1936-08-17",
        "",
        None,
    ),
    (
        "Dennis",
        "Ritchie",
        "Bell Labs",
        "",
        "dmr@bell-labs.example",
        "",
        "",
        "Made C and Unix.",
        None,
    ),
    (
        "Hedy",
        "Lamarr",
        "",
        "Inventor",
        "hedy@inventors.example",
        "+1 555 0107",
        "1914-11-09",
        "Frequency hopping.",
        (0xD9, 0x8B, 0x2B),
    ),
    ("Tim", "Berners-Lee", "W3C", "Director", "timbl@w3.example", "", "1955-06-08", "", None),
    (
        "Barbara",
        "Liskov",
        "MIT",
        "Professor",
        "liskov@mit.example",
        "+1 555 0109",
        "1939-11-07",
        "",
        None,
    ),
    (
        "Mary",
        "Jackson",
        "NASA",
        "Engineer",
        "mary.jackson@nasa.example",
        "",
        "",
        "",
        (0x3B, 0x7D, 0xA8),
    ),
    ("Zed", "", "", "", "zed@example.invalid", "", "", "", None),
    ("Émile", "Zola", "", "Writer", "emile@lettres.example", "", "1840-04-02", "", None),
)


def _png(size: int, colour: tuple[int, int, int]) -> str:
    """A small square PNG (a diagonal gradient of ``colour``), base64: far below the 48 KB limit."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            shade = 0.55 + 0.45 * (x + y) / (2 * size)
            rows += bytes(int(channel * shade) for channel in colour)
    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + chunk(b"IEND", b"")
    )
    return base64.b64encode(png).decode("ascii")


def seed(session: Session, mailbox: Mailbox, *, address: str, peer: str) -> None:
    """Add the Contacts fixtures to one user's mailbox through the model (``store.service``)."""
    created: dict[str, int] = {}
    for first, last, company, job, email, mobile, birthday, notes, colour in PEOPLE:
        data = model.ContactInput(
            first=first,
            last=last,
            company=company,
            job_title=job,
            emails=[("EmailAddress1", email)],
            phones=[("MobilePhone", mobile)] if mobile else [],
            birthday=birthday,
            notes=notes,
        )
        if colour is not None:
            data.photo_action, data.photo = "replace", _png(64, colour)
        result = model.create_contact(session, mailbox.id, data)
        assert result.contact is not None, result.errors
        created[last or first] = result.contact.mid

    # Richer cards: more phones and addresses, a messaging address, an anniversary, a nickname.
    katherine = model.get_contact(session, mailbox.id, created["Johnson"])
    assert katherine is not None
    form = model.input_of(katherine)
    form.phones += [("BusinessPhone", "+1 555 0140"), ("HomePhone", "+1 555 0141")]
    form.emails.append(("EmailAddress2", "k.johnson@home.example"))
    form.messaging = [("ImAddress1", "katherine.j@chat.example")]
    form.anniversary = "1959-02-21"
    form.nickname = "Kat"
    form.addresses = [
        model.AddressInput("Business", "1 Langley Blvd", "Hampton", "VA", "23666", "USA"),
        model.AddressInput("Home", "12 Elm Street", "Hampton", "VA", "23669", "USA"),
    ]
    form.web_page = "https://nasa.example/johnson"
    form.spouse = "James"
    result = model.update_contact(session, mailbox.id, katherine.mid, katherine.change_number, form)
    assert result.contact is not None

    # A company card, and the other user as a contact (so the mail lane has a real recipient).
    model.create_contact(
        session,
        mailbox.id,
        model.ContactInput(
            company="Acme Ltd",
            phones=[("CompanyMainPhone", "+44 20 7946 0000"), ("BusinessFax", "+44 20 7946 0001")],
            emails=[("EmailAddress1", "hello@acme.example")],
            addresses=[
                model.AddressInput("Business", "1 High Street", "London", "", "EC1A 1AA", "UK")
            ],
            web_page="https://acme.example",
            file_as="Company",
        ),
    )
    model.create_contact(
        session,
        mailbox.id,
        model.ContactInput(
            company="9 Lives Cat Rescue", phones=[("BusinessPhone", "+44 20 7946 0099")]
        ),
    )
    model.create_contact(
        session,
        mailbox.id,
        model.ContactInput(
            first=peer.split("@", 1)[0].title(),
            last="Example",
            emails=[("EmailAddress1", peer)],
            job_title="Colleague",
        ),
    )

    # Groups: they exist on the Mac and the web, not the iPhone.
    for name, members in (
        ("Work", ("Hopper", "Johnson", "Hamilton", "Liskov")),
        ("Pioneers", ("Turing", "Lovelace", "Lamarr", "Ritchie", "Berners-Lee")),
        ("Family", ("Zola",)),
    ):
        group = model.create_group(session, mailbox.id, name)
        assert group is not None
        for member in members:
            model.add_to_group(session, mailbox.id, group.mid, created[member])
