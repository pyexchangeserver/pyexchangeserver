"""MS-ASEMAIL address lists: ``email:ReplyTo`` and the To/Cc/Bcc/DisplayTo separators.

* [MS-ASEMAIL] 2.2.2.79 / 2.2.2.18: the To and Cc lists are "separated by commas" (Bcc, 2.2.2.9,
  names no separator and is the same kind of list); DisplayTo (2.2.2.29) and ReplyTo (2.2.2.66)
  are the two the spec separates with semi-colons. (The Microsoft conformance case
  MSASEMAIL_S01_TC15 asserts exactly this split.)
* ``email:ReplyTo`` (2.2.2.66) is where a reply is addressed by default -- the mailing-list case.
  Delivery keeps the RFC 5322 ``Reply-To`` header as REPLY_TO recipient rows.
"""

from __future__ import annotations

from collections.abc import Iterator
from email.message import EmailMessage
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.dataclasses.email import serialize_email
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Item,
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import create_item, folder_by_role


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'lists.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    yield factory


def _mime(**headers: str) -> bytes:
    message = EmailMessage()
    message["From"] = "Bob <bob@remote.example>"
    message["To"] = "alice@example.com"
    message["Subject"] = "Lists"
    message["Date"] = "Tue, 21 Jul 2026 09:30:00 +0000"
    message["Message-ID"] = "<lists@remote.example>"
    for name, value in headers.items():
        header = name.replace("_", "-")
        del message[header]  # replaces the default of the same name
        message[header] = value
    message.set_content("hello")
    return message.as_bytes()


def _delivered(factory: sessionmaker[Session], raw: bytes) -> Element:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, raw)
        item = session.scalar(select(Item))
        assert item is not None
        return serialize_email(item, [])


def test_reply_to_header_is_served_as_email_replyto(factory: sessionmaker[Session]) -> None:
    app = _delivered(factory, _mime(Reply_To="Dev List <dev@lists.example>"))

    reply_to = app.find("ReplyTo")
    assert reply_to is not None
    assert reply_to.ns == "Email"
    assert reply_to.text == "Dev List <dev@lists.example>"


def test_reply_to_is_kept_as_reply_to_recipient_rows(factory: sessionmaker[Session]) -> None:
    _delivered(factory, _mime(Reply_To="Dev List <dev@lists.example>, ops@lists.example"))

    with session_scope(factory) as session:
        rows = session.scalars(
            select(Recipient).where(Recipient.recipient_type == RecipientType.REPLY_TO)
        ).all()
        assert [(r.display_name, r.email_address) for r in rows] == [
            ("Dev List", "dev@lists.example"),
            ("", "ops@lists.example"),
        ]


def test_several_reply_to_addresses_are_separated_by_semicolons(
    factory: sessionmaker[Session],
) -> None:
    """[MS-ASEMAIL] 2.2.2.66 (and conformance case S01_TC15, R711)."""
    app = _delivered(factory, _mime(Reply_To="Dev List <dev@lists.example>, ops@lists.example"))

    reply_to = app.find("ReplyTo")
    assert reply_to is not None
    assert reply_to.text == "Dev List <dev@lists.example>; ops@lists.example"


def test_a_message_without_reply_to_has_no_replyto_element(
    factory: sessionmaker[Session],
) -> None:
    assert _delivered(factory, _mime()).find("ReplyTo") is None


def test_to_and_cc_lists_are_separated_by_commas(factory: sessionmaker[Session]) -> None:
    """[MS-ASEMAIL] 2.2.2.79 / 2.2.2.18; DisplayTo stays semi-colon separated (2.2.2.29)."""
    app = _delivered(
        factory,
        _mime(
            To="Alice <alice@example.com>, carol@remote.example",
            Cc="Dave <dave@remote.example>, erin@remote.example",
        ),
    )

    to, cc, display_to = app.find("To"), app.find("Cc"), app.find("DisplayTo")
    assert to is not None and cc is not None and display_to is not None
    assert to.text == "Alice <alice@example.com>, carol@remote.example"
    assert cc.text == "Dave <dave@remote.example>, erin@remote.example"
    assert display_to.text == "Alice; carol@remote.example"


def test_a_display_name_with_a_comma_is_quoted_so_the_list_still_splits(
    factory: sessionmaker[Session],
) -> None:
    app = _delivered(factory, _mime(To='"Doe, John" <john@remote.example>, jane@remote.example'))

    to = app.find("To")
    assert to is not None
    assert to.text == '"Doe, John" <john@remote.example>, jane@remote.example'


def test_bcc_on_the_senders_copy_is_comma_separated(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        sent = folder_by_role(session, mailbox.id, SpecialFolder.SENT)
        assert sent is not None
        create_item(
            session,
            folder=sent,
            subject="Blind",
            recipients=[
                Recipient(recipient_type=RecipientType.BCC, email_address="a@x.example"),
                Recipient(
                    recipient_type=RecipientType.BCC,
                    email_address="b@x.example",
                    display_name="B Person",
                ),
            ],
        )
        item = session.scalar(select(Item))
        assert item is not None
        app = serialize_email(item, [])

    bcc = app.find("Bcc")
    assert bcc is not None
    assert bcc.text == "a@x.example, B Person <b@x.example>"
