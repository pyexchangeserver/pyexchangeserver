"""EWS answers are well-formed XML whatever the stored text holds (audit-proto P1).

XML 1.0 cannot carry U+0000-0008, U+000B, U+000C, U+000E-001F, U+FFFE, U+FFFF or a lone
surrogate, escaped or not, and ``xml.sax.saxutils.escape`` leaves them alone. Stored text is not
clean of them: a mail Subject or display name decoded from an RFC 2047 word is whatever the sender
chose (``Subject: =?utf-8?q?a=01b?=``), and a list, folder, note or contact note typed on the web
keeps what was typed. One such character made the whole FindFolder / SyncFolderHierarchy /
FindItem / GetItem / SyncFolderItems response ill-formed, and the Mac lost the folder hierarchy or
the folder. The EAS encoder has always stripped them; the EWS serializer now does the same
(``serializers.xml_text`` / ``xml_attr``, and a net over the folder and item fragments).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from xml.etree import ElementTree

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.serializers import (
    serialize_folder,
    serialize_item,
    xml_attr,
    xml_clean,
    xml_text,
)
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_folder,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

OWNER = "alice@example.com"
T_NS = f'xmlns:t="{NS_T}"'

#: One of each kind of illegal character, in a word of text.
ILLEGAL = [f"a{c}b" for c in ("\x01", "\x0b", "\x0c", "\x00", "\x1f", "\ufffe", "\uffff", "\ud800")]
#: The ones the database can hold (SQLite refuses to encode a lone surrogate).
STORABLE = [text for text in ILLEGAL if "\ud800" not in text]


def _parse(fragment: str) -> ElementTree.Element:
    """The fragment as XML (raises ``ParseError`` when it is not well-formed)."""
    return ElementTree.fromstring(f"<r {T_NS}>{fragment}</r>")


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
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


def _folder(factory: sessionmaker[Session], name: str) -> str:
    with session_scope(factory) as session:
        inbox = folder_by_role(session, _mailbox(session).id, SpecialFolder.INBOX)
        assert inbox is not None
        made = create_folder(
            session, mailbox_id=inbox.mailbox_id, parent_fid=inbox.parent_fid, display_name=name
        )
        return str(made.fid)


def _mailbox(session: Session) -> Mailbox:
    mailbox = session.scalar(select(Mailbox))
    assert mailbox is not None
    return mailbox


# --------------------------------------------------------------------------- #
# The helpers
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("text", ILLEGAL)
def test_xml_text_removes_what_xml_cannot_carry_and_still_escapes(text: str) -> None:
    cleaned = xml_text(text + " <&>")
    assert cleaned == "ab &lt;&amp;&gt;"
    _parse(f"<t:X>{cleaned}</t:X>")


def test_xml_text_keeps_tab_newline_and_carriage_return_and_wide_characters() -> None:
    assert xml_text("a\tb\nc\rd é中\U0001f600") == "a\tb\nc\rd é中\U0001f600"
    clean = "nothing to remove"
    assert xml_clean(clean) is clean  # not copied


@pytest.mark.parametrize("text", ILLEGAL)
def test_xml_attr_is_a_quoted_clean_attribute_value(text: str) -> None:
    quoted = xml_attr(text + "\"'<")
    element = _parse(f"<t:X Name={quoted}/>")[0]
    assert element.get("Name") == "ab\"'<"


# --------------------------------------------------------------------------- #
# Folders (a list or folder name typed on the web)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("name", STORABLE)
async def test_a_folder_name_with_an_illegal_character_does_not_break_the_hierarchy(
    ews: Fixture, name: str
) -> None:
    factory, client = ews
    fid = _folder(factory, name)
    with session_scope(factory) as session:
        folder = session.scalar(select(Folder).where(Folder.fid == int(fid)))
        assert folder is not None
        assert _parse(serialize_folder(session, folder, "Default")) is not None  # well-formed
    ews_client = _ews(client)
    found = await ews_client.find_folder("msgfolderroot", "Deep")
    synced = await ews_client.sync_folder_hierarchy()
    assert found and synced
    names = [
        el.text for message in (*found, *synced) for el in message.iter(f"{{{NS_T}}}DisplayName")
    ]
    assert "ab" in names


# --------------------------------------------------------------------------- #
# Items: mail that came in from the internet, a contact note, a note
# --------------------------------------------------------------------------- #


def _inbound(factory: sessionmaker[Session], raw: bytes) -> int:
    with session_scope(factory) as session:
        deliver(session, _mailbox(session), raw)
        item = session.scalar(select(Item).order_by(Item.id.desc()))
        assert item is not None
        return item.mid


HOSTILE_MAIL = (
    b"From: =?utf-8?q?Bob=0B=01_Smith?= <bob@example.net>\r\n"
    b"To: alice@example.com\r\n"
    b"Subject: =?utf-8?q?a=01b=0Bc?=\r\n"
    b"Message-ID: <hostile@example.net>\r\n"
    b"MIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="b"\r\n\r\n'
    b"--b\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nhello\r\n"
    b"--b\r\nContent-Type: application/pdf\r\n"
    b"Content-Disposition: attachment; filename*=utf-8''r%01e%0Bport.pdf\r\n"
    b"Content-Transfer-Encoding: base64\r\n\r\nJVBERi0xLjQ=\r\n--b--\r\n"
)


async def test_an_internet_mail_with_control_characters_in_its_headers_reads_on_the_mac(
    ews: Fixture,
) -> None:
    """The remote vector: nothing about the sender's message has to be well-behaved."""
    factory, client = ews
    mid = _inbound(factory, HOSTILE_MAIL)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        for shape in ("IdOnly", "Default", "AllProperties"):
            assert _parse(serialize_item(item, shape)) is not None
    ews_client = _ews(client)
    found = await ews_client.find_item("inbox")
    assert found
    item_ids = [el.get("Id") for el in found[0].iter(f"{{{NS_T}}}ItemId")]
    assert item_ids and item_ids[0]
    fetched = await ews_client.get_item(item_ids[0], shape="AllProperties")
    assert fetched
    subjects = [el.text for el in fetched[0].iter(f"{{{NS_T}}}Subject")]
    assert subjects and "\x01" not in (subjects[0] or "") and "\x0b" not in (subjects[0] or "")
    synced = await ews_client.sync_folder_items("inbox")
    assert synced
    assert [el.text for el in synced[0].iter(f"{{{NS_T}}}Subject")]
    assert fetched[0].find(f"{{{NS_M}}}Items") is not None


def test_a_contact_note_and_a_note_body_with_control_characters_are_well_formed(
    tmp_path: Path,
) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'x.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw")
    with session_scope(factory) as session:
        mailbox = _mailbox(session)
        contacts = folder_by_role(session, mailbox.id, SpecialFolder.CONTACTS)
        notes = folder_by_role(session, mailbox.id, SpecialFolder.NOTES)
        assert contacts is not None and notes is not None
        contact = create_item(
            session,
            folder=contacts,
            message_class="IPM.Contact",
            subject="Ann\x0bLee",
            body="line\x0bbreak",
            native_body_type=1,
            properties=[
                ItemProperty(prop_key="eas:Contacts:FirstName", prop_type=0x1F, value_text="A\x01"),
                ItemProperty(
                    prop_key="eas:Contacts:LastName", prop_type=0x1F, value_text="L\x0cee"
                ),
            ],
        )
        note = create_item(
            session,
            folder=notes,
            message_class="IPM.StickyNote",
            subject="Plan\x01",
            body="<html><body><div>a\x0bb</div></body></html>",
            native_body_type=2,
        )
        for item in (contact, note):
            for shape in ("Default", "AllProperties"):
                xml = serialize_item(item, shape)
                assert _parse(xml) is not None
                assert not any(ch in xml for ch in "\x01\x0b\x0c")
    engine.dispose()
