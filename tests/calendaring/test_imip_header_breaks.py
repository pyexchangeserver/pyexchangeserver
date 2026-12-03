"""The iMIP writer never lets event text break a header (audit-proto).

``build_meeting_email`` writes the subject ("Accepted: <SUMMARY>") and the From / To names of a
meeting message into headers. The SUMMARY and the CN of an invite are whatever the external
organizer chose; a vertical tab, a form feed, NEL, U+2028 or U+2029 in one of them made the
standard library refuse the header (a ``ValueError``), so accepting such an invite answered HTTP 500
and the organizer was never told. ``content.mime.header_safe`` is now the one rule (the same as
``compose.header_safe`` and the EWS draft writers).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import compose
from pyexchangeserver.content import mime
from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

#: A line break of some kind the standard library refuses in a header value, and a control that is
#: no text at all.
BREAKS = ["\x0b", "\x0c", "\x1c", "\x85", " ", " ", "\n"]


def test_one_rule_for_every_writer() -> None:
    assert compose.header_safe is mime.header_safe


@pytest.mark.parametrize("brk", BREAKS)
def test_a_meeting_message_with_a_line_break_in_its_subject_or_names_is_built(brk: str) -> None:
    raw = build_meeting_email(
        organizer=Party(email="carol@remote.example", name=f"Car{brk}ol"),
        attendees=[Party(email="alice@example.com", name=f"Ali{brk}ce")],
        subject=f"Accepted: Plan{brk}ning",
        vcalendar="BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
        method="REPLY",
    )
    message = message_from_bytes(raw, policy=default_policy)
    assert message["Subject"] == "Accepted: Plan ning"
    assert message["From"].addresses[0].display_name == "Car ol"
    assert message["To"].addresses[0].display_name == "Ali ce"


def test_a_control_character_in_a_meeting_subject_is_dropped() -> None:
    raw = build_meeting_email(
        organizer=Party(email="carol@remote.example", name="Car\x01ol"),
        attendees=[Party(email="alice@example.com", name="Alice")],
        subject="a\x01b",
        vcalendar="BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
    )
    message = message_from_bytes(raw, policy=default_policy)
    assert message["Subject"] == "ab" and message["From"].addresses[0].display_name == "Carol"


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _text(element: Element, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, tag
    return node.text


@pytest.mark.parametrize("brk", ["\x0b", " ", "\x85"])
async def test_accepting_an_invite_whose_summary_holds_a_line_break_answers_the_organizer(
    eas: Fixture, brk: str
) -> None:
    factory, client = eas
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email="alice@example.com", name="Alice")
    summary = f"Plan{brk}ning"
    vcalendar = build_vcalendar(
        uid="hostile-1",
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary=summary,
        organizer=organizer,
        attendees=[alice],
        method="REQUEST",
    )
    invite = build_meeting_email(
        organizer=organizer,
        attendees=[alice],
        subject="Invitation",
        vcalendar=vcalendar,
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, invite)
        inbox = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
    assert inbox is not None
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key = _text(await eas_client.sync(str(inbox), "0"), "SyncKey")
    read = await eas_client.sync(str(inbox), key, body_type=1)
    commands = read.find("Commands")
    assert commands is not None
    server_id = _text(commands.children[0], "ServerId")

    response = await eas_client.meeting_response(str(inbox), server_id, 1)
    result = response.find("Result")
    assert result is not None and _text(result, "Status") == "1"

    with session_scope(factory) as session:
        reply = session.scalar(select(OutboundMessage))
        assert reply is not None, "the organizer was never answered"
        message = message_from_bytes(bytes(reply.mime_blob), policy=default_policy)
        assert message["Subject"].startswith("Accepted: Plan")
        assert "".join(message["Subject"].splitlines()) == message["Subject"]
