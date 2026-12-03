"""What EAS and EWS clients are served for a message whose winmail.dat was unwrapped.

``compose.served_mime`` hands out the stored bytes unless the message carries the expansion record
delivery leaves; then it hands out the TNEF-expanded copy, derived from the stored bytes and the
attachment rows. The relay and DKIM keep using the stored bytes.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

import tnef_builder as tb
from pyexchangeserver import compose
from pyexchangeserver.compose import TNEF_MARKER, served_mime, served_size
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import (
    Attachment,
    Item,
    Mailbox,
    SpecialFolder,
    create_user,
    session_scope,
)
from pyexchangeserver.store.service import copy_item, folder_by_role

PDF = b"%PDF-1.4 pretend " + bytes(range(256))
SHEET = b"PK\x03\x04 sheet " + b"\x00" * 9


@dataclass
class Seen:
    """A delivered item, read inside its session."""

    raw: bytes
    stored: bytes
    served: bytes | None
    served_size: int
    item_size: int
    marker: dict | None


def _outlook(stream: bytes, *, text: str = "", extra_header: str | None = None) -> bytes:
    message = EmailMessage()
    message["Received"] = "from relay.example by mx.example; Tue, 21 Jul 2026 09:30:00 +0000"
    message["From"] = "Olivia Outlook <olivia@remote.example>"
    message["To"] = "alice@example.com"
    message["Subject"] = "Q3 numbers"
    message["Message-ID"] = "<q3@remote.example>"
    if extra_header:
        message["X-Mailer"] = extra_header
    message.set_content(text)
    message.add_attachment(
        stream, maintype="application", subtype="ms-tnef", filename="winmail.dat"
    )
    return message.as_bytes()


def _files(*names_and_data: tuple[str, bytes]) -> bytes:
    return tb.tnef(*(tb.file_attachment(name, data) for name, data in names_and_data))


def _deliver(
    factory: sessionmaker[Session], raw: bytes, *, role: SpecialFolder = SpecialFolder.INBOX
) -> Seen:
    with session_scope(factory) as session:
        if session.scalar(select(Mailbox)) is None:
            create_user(session, "alice@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        return _seen(deliver(session, mailbox, raw, folder_role=role), raw)


def _seen(item: Item, raw: bytes) -> Seen:
    text = next((p.value_text for p in item.properties if p.prop_key == TNEF_MARKER), None)
    assert item.mime_blob is not None
    return Seen(
        raw=raw,
        stored=bytes(item.mime_blob),
        served=served_mime(item),
        served_size=served_size(item),
        item_size=item.size,
        marker=json.loads(text) if text else None,
    )


def _leaves(raw: bytes) -> list[tuple[str, str | None, bytes]]:
    message = message_from_bytes(raw, policy=default_policy)
    leaves = []
    for part in message.walk():
        if not part.is_multipart():
            payload = part.get_payload(decode=True)
            assert isinstance(payload, bytes)
            leaves.append((part.get_content_type(), part.get_filename(), payload))
    return leaves


def test_an_unwrapped_message_is_served_expanded_and_stored_as_received(
    factory: sessionmaker[Session],
) -> None:
    raw = _outlook(_files(("Quarterly report.pdf", PDF), ("Sheet.xlsx", SHEET)), text="Hi there.")

    seen = _deliver(factory, raw)

    assert seen.stored == raw  # DKIM/ARC and the relay keep the original bytes
    assert seen.served is not None and seen.served != raw
    leaves = _leaves(seen.served)
    assert [name for _, name, _ in leaves] == [None, "Quarterly report.pdf", "Sheet.xlsx"]
    assert leaves[1][0] == "application/pdf" and leaves[0][0] == "text/plain"
    assert [data for _, _, data in leaves[1:]] == [PDF, SHEET]
    assert leaves[0][2].strip() == b"Hi there."
    assert b"winmail.dat" not in seen.served
    # The header block is the original's, byte for byte (the DKIM-bearing, Received-carrying part).
    cut = raw.index(b"Content-Type: multipart/mixed")
    assert seen.served.startswith(raw[:cut])


def test_sizes_agree_with_the_bytes_served(factory: sessionmaker[Session]) -> None:
    raw = _outlook(_files(("a.pdf", PDF)), text="x")

    seen = _deliver(factory, raw)

    assert seen.served is not None
    assert seen.served_size == len(seen.served) != len(raw)
    assert seen.item_size == len(raw)  # the stored item still measures the original
    assert seen.marker is not None and seen.marker["size"] == len(seen.served)


def test_the_record_names_the_parts_rows_and_body(factory: sessionmaker[Session]) -> None:
    seen = _deliver(factory, _outlook(_files(("a.pdf", PDF), ("b.pdf", PDF)), text="x"))

    assert seen.marker is not None
    assert seen.marker["v"] == 1 and seen.marker["body"] is False
    (part,) = seen.marker["parts"]
    assert part["n"] == 0 and part["rows"] == [0, 1] and part["kept"] is False and not part["top"]


def test_a_body_only_in_the_tnef_is_served_as_the_text_part(factory: sessionmaker[Session]) -> None:
    stream = tb.tnef(
        tb.file_attachment("a.pdf", PDF),
        message_props=[tb.prop_binary(tb.PR_RTF_COMPRESSED, tb.HELLO_RTF_LZFU)],
    )

    seen = _deliver(factory, _outlook(stream, text=""))

    assert seen.marker is not None and seen.marker["body"] is True
    assert seen.served is not None
    leaves = _leaves(seen.served)
    assert [(kind, name) for kind, name, _ in leaves] == [
        ("text/plain", None),
        ("application/pdf", "a.pdf"),
    ]
    assert leaves[0][2].decode().strip() == "hello world"


def test_a_message_without_a_winmail_dat_is_served_byte_for_byte(
    factory: sessionmaker[Session],
) -> None:
    plain = EmailMessage()
    plain["From"] = "bob@remote.example"
    plain["To"] = "alice@example.com"
    plain["Subject"] = "no tnef"
    plain.set_content("hello")
    plain.add_attachment(PDF, maintype="application", subtype="pdf", filename="a.pdf")
    raw = plain.as_bytes()

    seen = _deliver(factory, raw)

    assert seen.marker is None
    assert seen.served == raw == seen.stored
    assert seen.served_size == seen.item_size == len(raw)


def test_an_unreadable_winmail_dat_is_served_as_stored(factory: sessionmaker[Session]) -> None:
    raw = _outlook(b"\x78\x9f\x3e\x22junk")

    seen = _deliver(factory, raw)

    assert seen.marker is None and seen.served == raw and seen.served_size == len(raw)


def test_an_authored_copy_is_served_as_stored(factory: sessionmaker[Session]) -> None:
    raw = _outlook(_files(("a.pdf", PDF)))

    seen = _deliver(factory, raw, role=SpecialFolder.SENT)

    assert seen.marker is None and seen.served == raw


def test_a_kept_original_part_is_served_beside_the_files(factory: sessionmaker[Session]) -> None:
    embedded = tb.raw_attachment(
        tb.prop_long(tb.PR_ATTACH_METHOD, 5), tb.prop_object(tb.PR_ATTACH_DATA, b"nested")
    )
    stream = tb.tnef(tb.file_attachment("a.pdf", PDF), embedded)

    seen = _deliver(factory, _outlook(stream, text="hi"))

    assert seen.marker is not None and seen.marker["parts"][0]["kept"] is True
    assert seen.served is not None
    assert [(k, n) for k, n, _ in _leaves(seen.served)] == [
        ("text/plain", None),
        ("application/ms-tnef", "winmail.dat"),
        ("application/pdf", "a.pdf"),
    ]


def test_a_single_part_tnef_message_is_unwrapped_and_served_multipart(
    factory: sessionmaker[Session],
) -> None:
    stream = _files(("a.pdf", PDF))

    raw = (
        b"Received: from relay.example by mx.example\r\n"
        b"From: Olivia <olivia@remote.example>\r\nTo: alice@example.com\r\n"
        b"Subject: bare tnef\r\nMessage-ID: <bare@remote.example>\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: application/ms-tnef; name="winmail.dat"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n"
        + base64.encodebytes(stream).replace(b"\n", b"\r\n")
    )

    seen = _deliver(factory, raw)

    assert seen.stored == raw
    assert seen.marker is not None and seen.marker["parts"][0]["top"] is True
    assert seen.served is not None
    assert seen.served.startswith(b"Received: from relay.example by mx.example\r\nFrom: Olivia")
    assert [(k, n) for k, n, _ in _leaves(seen.served)] == [("application/pdf", "a.pdf")]


def test_an_opaque_single_part_tnef_has_its_row(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    """Item 2-23b: it kept no row ("exactly the rows it had before"), which a multipart's opaque
    TNEF never did; a client must be able to see the file that came."""
    raw = (
        b"From: Olivia <olivia@remote.example>\r\nTo: alice@example.com\r\nSubject: junk\r\n"
        b"MIME-Version: 1.0\r\nContent-Type: application/ms-tnef\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\neJ+eInRuZWYtYmxvYg==\r\n"
    )
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        with caplog.at_level("WARNING", logger="pyexchangeserver.delivery"):
            item = deliver(session, mailbox, raw)
        assert [(a.name, a.content_type, a.size) for a in item.attachments] == [
            ("attachment", "application/ms-tnef", len(base64.b64decode("eJ+eInRuZWYtYmxvYg==")))
        ]
        assert served_mime(item) == raw
    assert any("TNEF" in r.getMessage() for r in caplog.records)


def test_deleting_an_extracted_file_drops_it_from_the_expansion(
    factory: sessionmaker[Session],
) -> None:
    raw = _outlook(_files(("a.pdf", PDF), ("b.pdf", SHEET)), text="x")
    _deliver(factory, raw)
    with session_scope(factory) as session:
        item = session.scalar(select(Item))
        assert item is not None
        session.execute(
            delete(Attachment).where(Attachment.item_id == item.id, Attachment.name == "b.pdf")
        )
        session.expire(item)
        served = served_mime(item)
        assert served is not None
        assert [n for _, n, _ in _leaves(served)] == [None, "a.pdf"]
        assert served_size(item) == len(served)  # re-measured: the recorded size no longer holds


def test_a_copy_keeps_the_expansion(factory: sessionmaker[Session]) -> None:
    _deliver(factory, _outlook(_files(("a.pdf", PDF)), text="x"))
    with session_scope(factory) as session:
        item = session.scalar(select(Item))
        mailbox = session.scalar(select(Mailbox))
        assert item is not None and mailbox is not None
        archive = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
        assert archive is not None
        copy = copy_item(session, item, archive)
        assert served_mime(copy) == served_mime(item) != item.mime_blob


@pytest.mark.parametrize("record", ["not json", "{}", '{"v":1,"parts":[]}', '{"v":2,"parts":[{}]}'])
def test_a_damaged_record_serves_the_stored_bytes(
    factory: sessionmaker[Session], record: str
) -> None:
    raw = _outlook(_files(("a.pdf", PDF)), text="x")
    _deliver(factory, raw)
    with session_scope(factory) as session:
        item = session.scalar(select(Item))
        assert item is not None
        marker = next(p for p in item.properties if p.prop_key == TNEF_MARKER)
        marker.value_text = record
        assert served_mime(item) == raw and served_size(item) == len(raw)


def test_stored_bytes_that_no_longer_match_the_record_are_served_as_stored(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    _deliver(factory, _outlook(_files(("a.pdf", PDF)), text="x"))
    with session_scope(factory) as session:
        item = session.scalar(select(Item))
        assert item is not None
        # A different winmail.dat (other size) than the one the record was made for.
        item.mime_blob = _outlook(tb.tnef(tb.file_attachment("z.txt", b"zz")), text="x")
        with caplog.at_level("WARNING"):
            assert served_mime(item) == item.mime_blob
    assert any("TNEF expansion not applied" in r.getMessage() for r in caplog.records)
    assert not any("zz" in r.getMessage() for r in caplog.records)


def test_a_failed_expansion_at_delivery_leaves_no_record_but_keeps_the_files(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def boom(raw: bytes, parts: object, body: object) -> int:
        raise RuntimeError("secret message content")

    # (The delivery finds the length of the expansion it records by adding it up,
    # ``expanded_size``, and no longer by building the expansion with ``expand_mime`` to count it:
    # the failure is injected where the delivery now asks for that length)
    monkeypatch.setattr(compose, "expanded_size", boom)
    raw = _outlook(_files(("a.pdf", PDF)), text="x")

    with caplog.at_level("WARNING"):
        seen = _deliver(factory, raw)

    assert seen.marker is None and seen.served == raw  # the stored MIME is what is served
    with session_scope(factory) as session:
        item = session.scalar(select(Item))
        assert item is not None and [a.name for a in item.attachments] == ["a.pdf"]  # rows kept
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "TNEF expansion not recorded" in text and "RuntimeError" in text
    assert "secret message content" not in text
