"""MS-ASEMAIL Bcc / Sender serialization (send-on-behalf + Sent-copy Bcc).

The Email serializer projects two recipient-role fields the store already models
([MS-OXOMSG] RecipientType) but did not previously emit:

* email2:Bcc ([MS-ASEMAIL] 2.2.2.7) — only on the sender's own Sent-folder copy;
  a received/Inbox copy must never disclose the Bcc list.
* email2:Sender ([MS-ASEMAIL] 2.2.2.68) — only for send-on-behalf mail, where the
  submitting identity (SENDER role) differs from From (ORIG role).

Both elements live in the Email2 codepage and are schema-valid in every advertised
protocol version (16.0, 16.1 — see eas/protocol.SUPPORTED_VERSIONS), so no version
gate applies; the "context" test below pins that a plain received message with no
distinct sender and no Sent-copy Bcc omits both.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.dataclasses.email import serialize_email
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
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'bcc.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    yield factory


def _mailbox(session: Session) -> Mailbox:
    mailbox = session.scalar(select(Mailbox))
    assert mailbox is not None
    return mailbox


def test_bcc_emitted_on_sent_item(factory: sessionmaker[Session]) -> None:
    """A message in Sent Items carrying a BCC recipient emits email2:Bcc."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        sent = folder_by_role(session, mailbox.id, SpecialFolder.SENT)
        assert sent is not None
        create_item(
            session,
            folder=sent,
            subject="With Bcc",
            recipients=[
                Recipient(
                    recipient_type=RecipientType.ORIG,
                    email_address="alice@example.com",
                    display_name="Alice Example",
                ),
                Recipient(
                    recipient_type=RecipientType.TO,
                    email_address="bob@example.com",
                    display_name="Bob",
                ),
                Recipient(
                    recipient_type=RecipientType.BCC,
                    email_address="carol@example.com",
                    display_name="Carol Hidden",
                ),
            ],
        )
        item = session.scalar(select(Item))
        assert item is not None
        app = serialize_email(item, [])

    bcc = app.find("Bcc")
    assert bcc is not None
    assert bcc.ns == "Email2"
    assert bcc.text == "Carol Hidden <carol@example.com>"


def test_bcc_absent_on_received_item(factory: sessionmaker[Session]) -> None:
    """The same BCC recipient on an Inbox copy is never disclosed to a recipient."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        create_item(
            session,
            folder=inbox,
            subject="Received",
            recipients=[
                Recipient(
                    recipient_type=RecipientType.ORIG,
                    email_address="bob@example.com",
                    display_name="Bob",
                ),
                Recipient(
                    recipient_type=RecipientType.BCC,
                    email_address="carol@example.com",
                    display_name="Carol Hidden",
                ),
            ],
        )
        item = session.scalar(select(Item))
        assert item is not None
        app = serialize_email(item, [])

    assert app.find("Bcc") is None


def test_sender_emitted_for_on_behalf(factory: sessionmaker[Session]) -> None:
    """A distinct SENDER role (send-on-behalf) emits email2:Sender alongside From."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        create_item(
            session,
            folder=inbox,
            subject="On behalf",
            recipients=[
                Recipient(
                    recipient_type=RecipientType.ORIG,
                    email_address="boss@example.com",
                    display_name="The Boss",
                ),
                Recipient(
                    recipient_type=RecipientType.SENDER,
                    email_address="assistant@example.com",
                    display_name="The Assistant",
                ),
                Recipient(
                    recipient_type=RecipientType.TO,
                    email_address="alice@example.com",
                    display_name="Alice",
                ),
            ],
        )
        item = session.scalar(select(Item))
        assert item is not None
        app = serialize_email(item, [])

    sender = app.find("Sender")
    assert sender is not None
    assert sender.ns == "Email2"
    assert sender.text == "The Assistant <assistant@example.com>"
    # From still carries the represented owner (ORIG), not the submitter.
    from_el = app.find("From")
    assert from_el is not None and from_el.text == "The Boss <boss@example.com>"


def test_sender_absent_when_equal_to_from(factory: sessionmaker[Session]) -> None:
    """A SENDER role equal to From is not a distinct submitter — no Sender element."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        create_item(
            session,
            folder=inbox,
            subject="Not on behalf",
            recipients=[
                Recipient(
                    recipient_type=RecipientType.ORIG,
                    email_address="self@example.com",
                    display_name="Self",
                ),
                Recipient(
                    recipient_type=RecipientType.SENDER,
                    email_address="self@example.com",
                    display_name="Self",
                ),
            ],
        )
        item = session.scalar(select(Item))
        assert item is not None
        app = serialize_email(item, [])

    assert app.find("Sender") is None


def test_plain_message_omits_bcc_and_sender(factory: sessionmaker[Session]) -> None:
    """A plain received message (no distinct sender, no Bcc) omits both fields —
    the only elements that ship are the ones the schema/context actually allows."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        create_item(
            session,
            folder=inbox,
            subject="Plain",
            recipients=[
                Recipient(
                    recipient_type=RecipientType.ORIG,
                    email_address="bob@example.com",
                    display_name="Bob",
                ),
                Recipient(
                    recipient_type=RecipientType.TO,
                    email_address="alice@example.com",
                    display_name="Alice",
                ),
            ],
        )
        item = session.scalar(select(Item))
        assert item is not None
        app = serialize_email(item, [])

    assert app.find("Bcc") is None
    assert app.find("Sender") is None
