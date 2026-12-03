"""Inbound delivery of Outlook mail with a winmail.dat (TNEF).

The TNEF part is replaced, as far as the item's attachment rows go, by the files inside it; the
message bytes stored on the item are never touched, and anything that cannot be unwrapped is
delivered exactly as before (the opaque part and a WARNING). Streams come from ``tnef_builder``.
"""

from __future__ import annotations

from dataclasses import dataclass
from email.message import EmailMessage

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import tnef_builder as tb
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Mailbox, SpecialFolder, create_user, session_scope

LOGGER = "pyexchangeserver.delivery"
SECRET_NAME = "board-minutes-confidential.pdf"
SECRET_TEXT = "CONFIDENTIAL-BODY-TEXT"


@dataclass
class Delivered:
    """The parts of a delivered item the tests look at, read inside the session."""

    attachments: list[tuple[str, str, bytes, int, int]]  # name, type, content, size, number
    body: str
    native_body_type: int
    preview: str
    mime_blob: bytes | None


def _mail(
    stream: bytes, *, text: str = "Plain words from Olivia.", subject: str = "Notes"
) -> bytes:
    message = EmailMessage()
    message["From"] = "olivia@remote.example"
    message["To"] = "alice@example.com"
    message["Subject"] = subject
    message["Message-ID"] = "<tnef-1@remote.example>"
    message.set_content(text)
    message.add_attachment(
        stream, maintype="application", subtype="ms-tnef", filename="winmail.dat"
    )
    return message.as_bytes()


def _deliver(
    factory: sessionmaker[Session],
    raw: bytes,
    *,
    role: SpecialFolder = SpecialFolder.INBOX,
) -> Delivered:
    with session_scope(factory) as session:
        if session.scalar(select(Mailbox)) is None:
            create_user(session, "alice@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw, folder_role=role)
        return Delivered(
            attachments=[
                (a.name, a.content_type, a.content or b"", a.size, a.attach_number)
                for a in sorted(item.attachments, key=lambda a: a.attach_number)
            ],
            body=item.body or "",
            native_body_type=item.native_body_type or 0,
            preview=item.body_preview or "",
            mime_blob=item.mime_blob,
        )


def _records(caplog: pytest.LogCaptureFixture, level: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == level and r.name == LOGGER]


def test_the_files_inside_become_attachment_rows(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    stream = tb.tnef(
        tb.file_attachment(SECRET_NAME, b"%PDF-1.7 confidential"),
        tb.file_attachment("figures.csv", b"a,b\n1,2\n"),
    )
    raw = _mail(stream)

    with caplog.at_level("INFO", logger=LOGGER):
        delivered = _deliver(factory, raw)

    assert delivered.attachments == [
        (SECRET_NAME, "application/pdf", b"%PDF-1.7 confidential", 21, 0),
        ("figures.csv", "text/csv", b"a,b\n1,2\n", 8, 1),
    ]
    assert delivered.mime_blob == raw  # the message is stored byte for byte as received
    assert _records(caplog, "WARNING") == []
    (info,) = _records(caplog, "INFO")
    assert "1 part(s), 2 attachment(s)" in info


def test_the_log_never_carries_names_or_content(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    stream = tb.tnef(
        tb.file_attachment(SECRET_NAME, b"secret file bytes"),
        message_props=[tb.prop_unicode(tb.PR_BODY, SECRET_TEXT)],
    )

    with caplog.at_level("DEBUG"):
        _deliver(factory, _mail(stream, text=""))
        _deliver(factory, _mail(b"\x78\x9f\x3e\x22junk", subject="Second"))

    everything = "\n".join(r.getMessage() for r in caplog.records)
    for secret in (SECRET_NAME, SECRET_TEXT, "secret file bytes"):
        assert secret not in everything


def test_the_text_body_is_untouched_when_there_is_one(factory: sessionmaker[Session]) -> None:
    stream = tb.tnef(
        tb.file_attachment("a.txt", b"A"),
        message_props=[
            tb.prop_binary(tb.PR_BODY_HTML, b"<p>TNEF html</p>"),
            tb.prop_unicode(tb.PR_BODY, "TNEF text"),
        ],
    )

    delivered = _deliver(factory, _mail(stream, text="The sender's own words."))

    assert delivered.body.strip() == "The sender's own words."
    assert delivered.native_body_type == 1


def test_an_empty_text_body_takes_the_tnef_html(factory: sessionmaker[Session]) -> None:
    stream = tb.tnef(
        tb.file_attachment("a.txt", b"A"),
        message_props=[
            tb.prop_binary(tb.PR_BODY_HTML, b"<p>Hello <b>rich</b> world</p>"),
            tb.prop_unicode(tb.PR_BODY, "Hello rich world"),
        ],
    )

    delivered = _deliver(factory, _mail(stream, text=""))

    assert delivered.native_body_type == 2
    assert delivered.body == "<p>Hello <b>rich</b> world</p>"
    assert delivered.preview == "Hello rich world"


def test_an_rtf_only_body_is_delivered_as_plain_text(factory: sessionmaker[Session]) -> None:
    stream = tb.tnef(
        tb.file_attachment("a.txt", b"A"),
        message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)],
    )

    delivered = _deliver(factory, _mail(stream, text=""))

    assert (delivered.native_body_type, delivered.body) == (1, "hello world")
    assert [name for name, *_ in delivered.attachments] == ["a.txt"]


def test_a_tnef_with_a_body_and_no_files_leaves_the_part_alone(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    # Nothing worth taking (the message has its own body): exactly the old behaviour.
    stream = tb.tnef(message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)])

    with caplog.at_level("WARNING", logger=LOGGER):
        delivered = _deliver(factory, _mail(stream))

    assert [(n, t) for n, t, *_ in delivered.attachments] == [
        ("winmail.dat", "application/ms-tnef")
    ]
    (warning,) = _records(caplog, "WARNING")
    # The Subject is not logged any more; the message is named by a hash of its Message-ID
    assert "TNEF" in warning and "olivia@remote.example" in warning and "Notes" not in warning
    assert "message " in warning


@pytest.mark.parametrize(
    "stream",
    [
        b"\x78\x9f\x3e\x22tnef-blob",
        b"definitely not tnef",
        tb.tnef(tb.file_attachment("a.txt", b"A" * 100))[:-40],
    ],
)
def test_undecodable_tnef_is_delivered_exactly_as_before(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture, stream: bytes
) -> None:
    raw = _mail(stream)

    with caplog.at_level("INFO", logger=LOGGER):
        delivered = _deliver(factory, raw)

    assert delivered.attachments == [("winmail.dat", "application/ms-tnef", stream, len(stream), 0)]
    assert delivered.mime_blob == raw
    (warning,) = _records(caplog, "WARNING")
    assert warning.startswith("TNEF (winmail.dat) attachment stored unparsed from olivia@")
    assert _records(caplog, "INFO") == []


def test_a_corrupt_tnef_next_to_other_attachments_changes_nothing(
    factory: sessionmaker[Session],
) -> None:
    message = EmailMessage()
    message["From"] = "olivia@remote.example"
    message["To"] = "alice@example.com"
    message["Subject"] = "Mixed"
    message.set_content("hi")
    message.add_attachment(b"%PDF", maintype="application", subtype="pdf", filename="a.pdf")
    message.add_attachment(
        b"junk", maintype="application", subtype="ms-tnef", filename="winmail.dat"
    )

    delivered = _deliver(factory, message.as_bytes())

    assert [name for name, *_ in delivered.attachments] == ["a.pdf", "winmail.dat"]


def test_an_embedded_message_keeps_the_original_part_too(factory: sessionmaker[Session]) -> None:
    embedded = tb.raw_attachment(
        tb.prop_long(tb.PR_ATTACH_METHOD, 5), tb.prop_object(tb.PR_ATTACH_DATA, b"nested")
    )
    stream = tb.tnef(tb.file_attachment("a.txt", b"A"), embedded)

    delivered = _deliver(factory, _mail(stream))

    assert [name for name, *_ in delivered.attachments] == ["winmail.dat", "a.txt"]
    assert delivered.attachments[0][2] == stream


@pytest.mark.parametrize("role", [SpecialFolder.SENT, SpecialFolder.DRAFTS])
def test_an_authored_copy_keeps_its_winmail_dat(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture, role: SpecialFolder
) -> None:
    # A Sent copy or draft is not received mail. EWS SendItem appends every attachment row past
    # the MIME's own parts, so unwrapping here would send the files twice.
    stream = tb.tnef(tb.file_attachment("a.txt", b"A"))

    with caplog.at_level("WARNING", logger=LOGGER):
        kept = _deliver(factory, _mail(stream), role=role)

    assert [name for name, *_ in kept.attachments] == ["winmail.dat"]
    (warning,) = _records(caplog, "WARNING")
    assert "not a received note" in warning


def test_mail_routed_to_junk_is_still_unwrapped(factory: sessionmaker[Session]) -> None:
    # A DMARC-fail verdict files inbound mail in Junk; it is received mail all the same.
    stream = tb.tnef(tb.file_attachment("a.txt", b"A"))

    junk = _deliver(factory, _mail(stream), role=SpecialFolder.JUNK)

    assert [name for name, *_ in junk.attachments] == ["a.txt"]
