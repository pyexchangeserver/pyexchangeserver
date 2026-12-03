"""EWS-composed mail keeps its Reply-To.

A message the Mac composes carries ``t:ReplyTo``. CreateItem stored it as REPLY_TO rows but never
wrote the ``Reply-To`` header, so the mail that went out (and the Sent copy) lost it and the
recipient's replies went to the sender. The header now follows the rows: structured CreateItem
writes it, the SaveOnly-draft-then-SendItem path relays it, and the from-store recompose (iPhone
draft Change, a blob-less draft) writes it back.

Driven by the Layer-2 synthetic EwsClient over an in-process aiohttp server, seeding through the
real CreateItem / deliver / store paths.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from email.utils import getaddresses
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.compose import compose_from_store
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

_OWNER = "alice@example.com"
_TO = "bob@remote.example"
_LIST = "dev@lists.example"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'replyto.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, _OWNER, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username=_OWNER, password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _mailbox(address: str, name: str | None = None) -> str:
    name_xml = f"<t:Name>{escape(name)}</t:Name>" if name else ""
    return f"<t:Mailbox>{name_xml}<t:EmailAddress>{address}</t:EmailAddress></t:Mailbox>"


async def _create(
    c: EwsClient,
    disposition: str,
    *,
    reply_to: str,
    folder: str,
    subject: str = "Release plan",
) -> Element:
    """CreateItem of a structured t:Message carrying ``reply_to`` (t:Mailbox XML)."""
    body = (
        f'<m:CreateItem MessageDisposition="{disposition}">'
        f'<m:SavedItemFolderId><t:DistinguishedFolderId Id="{folder}"/></m:SavedItemFolderId>'
        "<m:Items><t:Message>"
        f"<t:Subject>{escape(subject)}</t:Subject>"
        '<t:Body BodyType="Text">thoughts?</t:Body>'
        f"<t:ToRecipients>{_mailbox(_TO)}</t:ToRecipients>"
        f"<t:ReplyTo>{reply_to}</t:ReplyTo>"
        "</t:Message></m:Items></m:CreateItem>"
    )
    response = await c.call(body)
    (created,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    return created


def _item_id(message: Element) -> str:
    node = message.find(f"{_m('Items')}/*/{_t('ItemId')}")
    assert node is not None and node.get("Id")
    return node.get("Id") or ""


def _relayed(factory: sessionmaker[Session]) -> bytes:
    """The one message queued for the outside world."""
    with session_scope(factory) as session:
        row = session.scalar(select(OutboundMessage))
        assert row is not None
        assert json.loads(row.envelope_to) == [_TO]
        return bytes(row.mime_blob)


def _stored_blob(factory: sessionmaker[Session], role: SpecialFolder) -> bytes:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        item = session.scalar(select(Item).where(Item.folder_id == folder.id))
        assert item is not None and item.mime_blob is not None
        return bytes(item.mime_blob)


def _sent_copy_id(factory: sessionmaker[Session]) -> str:
    """The ItemId of the copy in Sent Items: SendAndSaveCopy files it but does not return it."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, SpecialFolder.SENT)
        assert folder is not None
        item = session.scalar(select(Item).where(Item.folder_id == folder.id))
        assert item is not None
        return encode_item_id(item.mailbox_id, item.mid)


def _reply_to(raw: bytes) -> list[tuple[str, str]]:
    return [(a.name, a.address) for a in parse_message(raw).reply_to]


async def _reply_to_on_server(c: EwsClient, item_id: str) -> list[str]:
    """The addresses GetItem serves as t:ReplyTo (a duplicated row would show twice)."""
    (got,) = await c.get_item(item_id, shape="AllProperties")
    holder = got.find(f"{_m('Items')}/{_t('Message')}/{_t('ReplyTo')}")
    return [
        box.findtext(_t("EmailAddress")) or "" for box in (holder if holder is not None else ())
    ]


# --------------------------------------------------------------------------- #
# CreateItem SendAndSaveCopy
# --------------------------------------------------------------------------- #


async def test_sendandsavecopy_relays_and_files_the_reply_to(ews: Fixture) -> None:
    factory, client = ews
    created = await _create(
        _make_client(client),
        "SendAndSaveCopy",
        reply_to=_mailbox(_LIST, "Dev List"),
        folder="sentitems",
    )
    assert created.get("ResponseClass") == "Success"

    assert _reply_to(_relayed(factory)) == [("Dev List", _LIST)]
    assert _reply_to(_stored_blob(factory, SpecialFolder.SENT)) == [("Dev List", _LIST)]
    # The header is the only source of the rows now: each address is served once.
    assert await _reply_to_on_server(_make_client(client), _sent_copy_id(factory)) == [_LIST]


async def test_sendonly_relays_the_reply_to(ews: Fixture) -> None:
    factory, client = ews
    created = await _create(
        _make_client(client), "SendOnly", reply_to=_mailbox(_LIST), folder="sentitems"
    )
    assert created.get("ResponseClass") == "Success"

    assert _reply_to(_relayed(factory)) == [("", _LIST)]


async def test_several_reply_to_addresses_are_all_written(ews: Fixture) -> None:
    factory, client = ews
    other = "carol@remote.example"
    created = await _create(
        _make_client(client),
        "SendAndSaveCopy",
        reply_to=_mailbox(_LIST, "Dev List") + _mailbox(other),
        folder="sentitems",
    )
    assert created.get("ResponseClass") == "Success"

    assert _reply_to(_relayed(factory)) == [("Dev List", _LIST), ("", other)]
    assert await _reply_to_on_server(_make_client(client), _sent_copy_id(factory)) == [_LIST, other]


async def test_a_message_without_reply_to_gets_no_header(ews: Fixture) -> None:
    factory, client = ews
    body = (
        '<m:CreateItem MessageDisposition="SendAndSaveCopy"><m:Items><t:Message>'
        "<t:Subject>plain</t:Subject>"
        f"<t:ToRecipients>{_mailbox(_TO)}</t:ToRecipients>"
        "</t:Message></m:Items></m:CreateItem>"
    )
    await _make_client(client).call(body)

    assert message_from_bytes(_relayed(factory))["Reply-To"] is None


# --------------------------------------------------------------------------- #
# Non-ASCII and special-character display names
# --------------------------------------------------------------------------- #


async def test_a_non_ascii_display_name_is_encoded_in_the_header(ews: Fixture) -> None:
    factory, client = ews
    created = await _create(
        _make_client(client),
        "SendAndSaveCopy",
        reply_to=_mailbox("zoe@lists.example", "Zoë Müller 日本"),
        folder="sentitems",
    )
    assert created.get("ResponseClass") == "Success"

    for raw in (_relayed(factory), _stored_blob(factory, SpecialFolder.SENT)):
        # On the wire the header is plain ASCII (RFC 2047), never raw 8-bit...
        header_line = next(
            line for line in raw.split(b"\r\n") + raw.split(b"\n") if line.startswith(b"Reply-To:")
        )
        assert header_line.isascii() and b"=?" in header_line
        # ...and decodes back to the name that was typed.
        assert _reply_to(raw) == [("Zoë Müller 日本", "zoe@lists.example")]


async def test_a_display_name_with_a_comma_stays_one_address(ews: Fixture) -> None:
    factory, client = ews
    await _create(
        _make_client(client),
        "SendAndSaveCopy",
        reply_to=_mailbox(_LIST, "Dev, List"),
        folder="sentitems",
    )

    relayed = message_from_bytes(_relayed(factory), policy=default_policy)
    assert getaddresses([str(relayed["Reply-To"])]) == [("Dev, List", _LIST)]


async def test_a_reply_to_name_cannot_smuggle_a_header(ews: Fixture) -> None:
    factory, client = ews
    created = await _create(
        _make_client(client),
        "SendAndSaveCopy",
        # Real CR/LF characters in the name (character references in the XML).
        reply_to=(
            "<t:Mailbox><t:Name>Dev&#13;&#10;Bcc: spy@evil.example</t:Name>"
            f"<t:EmailAddress>{_LIST}</t:EmailAddress></t:Mailbox>"
        ),
        folder="sentitems",
    )

    # The line break in the name is folded to a space: the item is accepted, the header is one
    # line, and nothing started a Bcc header of its own.
    assert created.get("ResponseClass") == "Success"
    relayed = message_from_bytes(_relayed(factory), policy=default_policy)
    assert relayed["Bcc"] is None
    assert getaddresses([str(relayed["Reply-To"])]) == [("Dev Bcc: spy@evil.example", _LIST)]


async def test_a_reply_to_address_with_a_line_break_is_skipped(ews: Fixture) -> None:
    factory, client = ews
    created = await _create(
        _make_client(client),
        "SendAndSaveCopy",
        reply_to=(
            f"<t:Mailbox><t:EmailAddress>x@evil.example&#10;Bcc: spy@evil.example"
            f"</t:EmailAddress></t:Mailbox>{_mailbox(_LIST)}"
        ),
        folder="sentitems",
    )

    assert created.get("ResponseClass") == "Success"
    assert _reply_to(_relayed(factory)) == [("", _LIST)]


async def test_a_to_address_with_a_line_break_is_in_neither_header_nor_envelope(
    ews: Fixture,
) -> None:
    """The address a header cannot carry must not reach RCPT TO either (a line break there would
    be a second SMTP command), so the relayed mail and its envelope name only the good one."""
    factory, client = ews
    body = (
        '<m:CreateItem MessageDisposition="SendOnly"><m:Items><t:Message>'
        "<t:Subject>two to-s</t:Subject>"
        "<t:ToRecipients><t:Mailbox><t:EmailAddress>x@evil.example&#10;Bcc: spy@evil.example"
        f"</t:EmailAddress></t:Mailbox>{_mailbox(_TO)}</t:ToRecipients>"
        "</t:Message></m:Items></m:CreateItem>"
    )
    await _make_client(client).call(body)

    relayed = message_from_bytes(_relayed(factory))  # _relayed also asserts envelope == [_TO]
    assert relayed["To"] == _TO and relayed["Bcc"] is None


# --------------------------------------------------------------------------- #
# SaveOnly draft, then SendItem
# --------------------------------------------------------------------------- #


async def test_saveonly_draft_keeps_the_reply_to_through_senditem(ews: Fixture) -> None:
    factory, client = ews
    c = _make_client(client)
    created = await _create(
        c, "SaveOnly", reply_to=_mailbox(_LIST, "Dev List"), folder="drafts", subject="Draft"
    )
    assert created.get("ResponseClass") == "Success"
    draft_id = _item_id(created)

    # The draft itself already carries the header and serves the address once.
    assert _reply_to(_stored_blob(factory, SpecialFolder.DRAFTS)) == [("Dev List", _LIST)]
    assert await _reply_to_on_server(c, draft_id) == [_LIST]

    (sent,) = await c.send_item(draft_id, save_to_sent=True)
    assert sent.get("ResponseClass") == "Success"

    assert _reply_to(_relayed(factory)) == [("Dev List", _LIST)]
    assert _reply_to(_stored_blob(factory, SpecialFolder.SENT)) == [("Dev List", _LIST)]


async def test_a_draft_saved_without_the_header_gets_it_from_its_rows_at_send(
    ews: Fixture,
) -> None:
    """A draft stored before CreateItem wrote the header holds the address only as a REPLY_TO row;
    SendItem writes it back instead of silently dropping it."""
    factory, client = ews
    draft = EmailMessage()
    draft["From"] = _OWNER
    draft["To"] = _TO
    draft["Subject"] = "Old draft"
    draft.set_content("hi")
    c = _make_client(client)
    (created,) = await c.create_item("SaveOnly", mime=draft.as_bytes(), saved_folder="drafts")
    draft_id = _item_id(created)
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "Old draft"))
        assert item is not None
        item.recipients.append(
            Recipient(
                recipient_type=RecipientType.REPLY_TO, email_address=_LIST, display_name="Dev List"
            )
        )

    (sent,) = await c.send_item(draft_id)
    assert sent.get("ResponseClass") == "Success"

    assert _reply_to(_relayed(factory)) == [("Dev List", _LIST)]


async def test_a_raw_mime_draft_with_its_own_reply_to_is_untouched(ews: Fixture) -> None:
    """t:MimeContent is authoritative: the client's Reply-To relays as written, once."""
    factory, client = ews
    draft = EmailMessage()
    draft["From"] = _OWNER
    draft["To"] = _TO
    draft["Reply-To"] = "Dev List <dev@lists.example>"
    draft["Subject"] = "Raw"
    draft.set_content("hi")
    c = _make_client(client)
    (created,) = await c.create_item("SaveOnly", mime=draft.as_bytes(), saved_folder="drafts")
    draft_id = _item_id(created)

    assert await _reply_to_on_server(c, draft_id) == [_LIST]
    (sent,) = await c.send_item(draft_id)
    assert sent.get("ResponseClass") == "Success"

    relayed = message_from_bytes(_relayed(factory))
    assert relayed.get_all("Reply-To") == ["Dev List <dev@lists.example>"]


# --------------------------------------------------------------------------- #
# compose_from_store (a blob-less draft; the EAS draft Change recompose)
# --------------------------------------------------------------------------- #


def test_compose_from_store_writes_reply_to_like_to_and_cc(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        create_user(session, _OWNER, "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        drafts = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
        assert drafts is not None
        item = create_item(session, folder=drafts, subject="Re: plan", body="hi")
        item.recipients.extend(
            [
                Recipient(recipient_type=RecipientType.TO, email_address=_TO, display_name="Bob"),
                Recipient(
                    recipient_type=RecipientType.REPLY_TO,
                    email_address=_LIST,
                    display_name="Zoë, Dev",
                ),
            ]
        )
        composed = compose_from_store(mailbox, item)

    assert _reply_to(composed) == [("Zoë, Dev", _LIST)]
    assert parse_message(composed).to[0].address == _TO


def test_compose_from_store_without_reply_to_writes_no_header(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        create_user(session, _OWNER, "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        drafts = folder_by_role(session, mailbox.id, SpecialFolder.DRAFTS)
        assert drafts is not None
        item = create_item(session, folder=drafts, subject="x", body="hi")
        composed = compose_from_store(mailbox, item)

    assert message_from_bytes(composed)["Reply-To"] is None
