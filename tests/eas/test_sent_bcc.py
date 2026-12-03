"""SmartReply / SmartForward keep their Bcc rows, and
``delivery.file_sent_copy`` appends the blind rows exactly as given (what EWS SendItem and the web
Send will pass it: their draft's rows, undeduped, in order)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver, file_sent_copy
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Item,
    Mailbox,
    RecipientType,
    SpecialFolder,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

ALICE = "alice@example.com"
BOB = "bob@example.com"
HIDDEN = "dora@remote.example"

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'f18.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
        create_user(session, BOB, "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _mailbox(session: Session, address: str) -> Mailbox:
    user = session.scalar(select(User).where(User.primary_address == address))
    assert user is not None
    box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert box is not None
    return box


def _blind_of_sent(factory: sessionmaker[Session]) -> list[tuple[str, str]]:
    with session_scope(factory) as session:
        folder = folder_by_role(session, _mailbox(session, ALICE).id, SpecialFolder.SENT)
        assert folder is not None
        item = session.scalar(select(Item).where(Item.folder_id == folder.id))
        assert item is not None
        return [
            (r.email_address, r.display_name)
            for r in item.recipients
            if r.recipient_type == RecipientType.BCC
        ]


def _mime() -> bytes:
    return (
        f"From: {ALICE}\r\nTo: {BOB}\r\nBcc: Dora <{HIDDEN}>\r\nSubject: Re: original\r\n"
        "\r\nreply\r\n"
    ).encode()


@pytest.mark.parametrize("command", ["SmartReply", "SmartForward"])
async def test_smart_reply_and_forward_keep_their_bcc_rows(eas: Fixture, command: str) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        source = deliver(
            session,
            _mailbox(session, ALICE),
            b"From: someone@remote.example\r\nTo: alice@example.com\r\nSubject: original\r\n"
            b"Message-ID: <src@example.com>\r\n\r\nbody\r\n",
        )
        mid = source.mid
    request = Element("ComposeMail", command)
    request.add(Element("ComposeMail", "ClientId", text="c1"))
    request.add(Element("ComposeMail", "Source")).add(
        Element("ComposeMail", "ItemId", text=str(mid))
    )
    request.add(Element("ComposeMail", "SaveInSentItems"))
    request.add(Element("ComposeMail", "Mime", data=_mime()))
    assert await EasClient(client, username=ALICE, password="pw").send(command, request) is None

    assert _blind_of_sent(factory) == [(HIDDEN, "Dora")]


def test_file_sent_copy_appends_the_blind_rows_verbatim(
    tmp_path: Path,
) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'copy.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
    with session_scope(factory) as session:
        mailbox = _mailbox(session, ALICE)
        drafts = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
        assert drafts is not None
        copy = file_sent_copy(
            session,
            mailbox,
            f"From: {ALICE}\r\nTo: {BOB}\r\nSubject: s\r\n\r\nb\r\n".encode(),
            blind=[("x@remote.example", "X"), ("X@remote.example", ""), ("x@remote.example", "X")],
            folder=drafts,
        )
        session.flush()
        assert copy.folder_id == drafts.id  # ``folder`` wins over the Sent role
        assert [
            (r.email_address, r.display_name)
            for r in copy.recipients
            if r.recipient_type == RecipientType.BCC
        ] == [("x@remote.example", "X"), ("X@remote.example", ""), ("x@remote.example", "X")]
