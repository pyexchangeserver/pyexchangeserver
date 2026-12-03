"""Every EWS answer is well-formed XML, whatever string an operation built it from (audit-proto).

``serialize_item`` / ``serialize_folder`` strip what XML 1.0 cannot carry from the strings they
write (``tests/ews/test_ews_xml_illegal_characters.py``), but an operation that builds XML from a
stored string by itself (ResolveNames display names, GetUserOofSettings messages, a FindItem
GroupIndex, a fault text, ...) still could not. The one place every answer is finished -- the
response envelope (``soap.build_response_envelope`` / ``build_fault``, which the buffered answers,
the unsupported-operation answer and each GetStreamingEvents chunk all use) now removes those
characters from the whole text. That is always correct: XML 1.0 admits none of them anywhere, not
even as a ``&#x1;`` reference, so a well-formed document never holds one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations.notification import _streaming_chunk
from pyexchangeserver.ews.soap import (
    NS_M,
    NS_T,
    build_fault,
    build_response_envelope,
    xml_clean,
)
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Mailbox,
    OofSettings,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.models import User
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]
OWNER = "alice@example.com"
_NOW = datetime(2026, 10, 1, tzinfo=UTC)

#: One of each kind of illegal character, in a word of text.
CHARS = ("\x01", "\x0b", "\x0c", "\x00", "\x1f", "￾", "￿", "\ud800")


def _m(tag: str) -> str:
    return f"{{{NS_M}}}{tag}"


def _t(tag: str) -> str:
    return f"{{{NS_T}}}{tag}"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'net.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _ews(client: TestClient) -> EwsClient:
    return EwsClient(client, username=OWNER, password="pw")


# --------------------------------------------------------------------------- #
# The net itself
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("char", CHARS)
def test_the_response_envelope_is_well_formed_whatever_its_body_holds(char: str) -> None:
    body = f'<m:X xmlns:m="{NS_M}" Name="a{char}b">text{char}here<m:Y>{char}</m:Y></m:X>'
    envelope = build_response_envelope(body)
    root = ElementTree.fromstring(envelope)  # raises ParseError on an illegal character
    x = root.find(f"{{http://schemas.xmlsoap.org/soap/envelope/}}Body/{_m('X')}")
    assert x is not None and x.get("Name") == "ab" and x.text == "texthere"


@pytest.mark.parametrize("char", CHARS)
def test_a_fault_is_well_formed_whatever_its_text_holds(char: str) -> None:
    ElementTree.fromstring(build_fault("soap:Sender", f"ErrorImpersonateUserDenied: a{char}b"))


@pytest.mark.parametrize("char", CHARS)
def test_a_streaming_chunk_is_well_formed_whatever_a_notification_holds(char: str) -> None:
    chunk = _streaming_chunk([f"<t:Notification>a{char}b</t:Notification>"])
    ElementTree.fromstring(chunk)


def test_the_net_keeps_everything_a_document_may_hold() -> None:
    text = "a\tb\nc\rd é中\U0001f600 &amp; &#x41; <x/>"
    assert xml_clean(text) is text  # nothing to remove: not even copied
    body = f'<m:X xmlns:m="{NS_M}">{text}</m:X>'
    assert build_response_envelope(body).count(text) == 1


# --------------------------------------------------------------------------- #
# Operations that build XML from a stored string themselves
# --------------------------------------------------------------------------- #


async def test_resolve_names_answers_a_display_name_holding_a_control_character(
    ews: Fixture,
) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        create_user(session, "ann@example.com", "pw", display_name="Ann\x01 \x0bLee")
    messages = await _ews(client).resolve_names("ann@example.com", return_full_contact_data=True)
    assert messages  # parsed: the response is well-formed
    names = [
        el.text
        for message in messages
        for tag in ("Name", "DisplayName")
        for el in message.iter(_t(tag))
    ]
    assert "Ann Lee" in names


async def test_get_user_oof_settings_answers_a_stored_message_with_a_control_character(
    ews: Fixture,
) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == OWNER))
        assert user is not None
        session.add(
            OofSettings(user_id=user.id, internal_reply="away\x01\x0b", external_reply="x\x0c")
        )
    response = await _ews(client).get_user_oof()
    messages = [el.text for el in response.iter(_t("Message"))]
    assert messages and all("\x01" not in (text or "") for text in messages)


async def test_find_item_group_index_holding_a_control_character_is_well_formed(
    ews: Fixture,
) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        # (stored directly: delivery of an encoded-word subject no longer keeps such characters)
        create_item(session, folder=inbox, subject="gr\x01\x0bouped", date_received=_NOW)
    body = (
        '<m:FindItem Traversal="Shallow">'
        "<m:ItemShape><t:BaseShape>Default</t:BaseShape></m:ItemShape>"
        '<m:GroupBy Order="Ascending"><t:FieldURI FieldURI="item:Subject"/>'
        '<t:AggregateOn Aggregate="Maximum"><t:FieldURI FieldURI="item:DateTimeReceived"/>'
        "</t:AggregateOn></m:GroupBy>"
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds>'
        "</m:FindItem>"
    )
    response = await _ews(client).call(body)
    indexes = [el.text for el in response.iter(_t("GroupIndex"))]
    assert indexes and all("\x01" not in (text or "") for text in indexes)


# --------------------------------------------------------------------------- #
# An invite from the internet whose SUMMARY and LOCATION carry control characters
# --------------------------------------------------------------------------- #


def _hostile_invite() -> bytes:
    vcalendar = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:hostile-uid-1",
            "SUMMARY:Plan\x01ning\x0bsession",
            "LOCATION:Room\x0c1\x1f",
            "DESCRIPTION:agenda\x08",
            "ORGANIZER;CN=Car\x01ol:mailto:carol@remote.example",
            "ATTENDEE;CN=Alice;RSVP=TRUE:mailto:alice@example.com",
            "DTSTAMP:20261001T000000Z",
            "DTSTART:20261026T100000Z",
            "DTEND:20261026T110000Z",
            "END:VEVENT",
            "END:VCALENDAR",
            "",
        ]
    )
    return build_meeting_email(
        organizer=Party(email="carol@remote.example", name="Carol"),
        attendees=[Party(email="alice@example.com", name="Alice")],
        subject="Invitation",
        vcalendar=vcalendar,
    )


async def test_an_invite_with_control_characters_reads_on_the_mac_everywhere(ews: Fixture) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _hostile_invite())
    ews_client = _ews(client)
    for folder in ("inbox", "calendar"):
        found = await ews_client.find_item(folder, shape="AllProperties")
        assert found
        ids = [el.get("Id") for el in found[0].iter(_t("ItemId"))]
        for item_id in ids:
            assert item_id
            assert await ews_client.get_item(item_id, shape="AllProperties")
        assert await ews_client.sync_folder_items(folder)
    # free/busy, in the detailed view, over the window the invite sits in
    detailed = await ews_client.get_user_availability(
        OWNER,
        start="2026-10-26T00:00:00Z",
        end="2026-10-27T00:00:00Z",
        view="Detailed",
    )
    assert detailed is not None


def test_the_helper_is_the_serializers_too() -> None:
    from pyexchangeserver.ews import serializers

    assert serializers.xml_clean is xml_clean
    assert isinstance(ElementTree.fromstring("<a/>"), Element)
