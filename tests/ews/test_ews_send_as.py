"""An EWS send keeps an owned alias as the From (send-as alias from macOS Mail).

``alex@example.org`` owns ``a@example.net``. Every EWS send surface must leave the message From the
alias -- display name included -- with the envelope sender and the DKIM domain following it and the
Sent Items copy showing it. The bug: ``AccessContext.send_identity`` returned the PRIMARY address
for an owned alias, so ``sendmime.enforce_send_identity`` rewrote the From to the primary.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path
from xml.sax.saxutils import escape

import dkim
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _dkim_signer
from pyexchangeserver.config import Config
from pyexchangeserver.content.headerguard import SMTP_POLICY, header_addresses, parse_bytes
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.ews.transport import add_ews_routes
from pyexchangeserver.smtp.outbound import OutboundRelay
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    UserAddress,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from smtp.test_second_domain import _dkim_pair

ALEX = "alex@example.org"
ALIAS = "a@example.net"
NAMED = "Alex at Example <a@example.net>"
BOB = "bob@other.example"
CAROL = "carol@remote.example"


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'alias1.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        user = create_user(session, ALEX, "pw", display_name="Alex Example")
        create_user(session, "pat@example.org", "pw", display_name="Pat")
        session.add(UserAddress(user_id=user.id, address=ALIAS))
    return factory


@pytest_asyncio.fixture
async def http(factory: sessionmaker[Session]) -> AsyncIterator[TestClient]:
    app = build_eas_app(factory)
    add_ews_routes(app, factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


def _mime(from_: str, subject: str = "Hello", bcc: str | None = None) -> bytes:
    msg = EmailMessage()
    msg["From"] = from_
    msg["To"] = CAROL
    msg["Cc"] = BOB
    if bcc:
        msg["Bcc"] = bcc
    msg["Subject"] = subject
    msg.set_content("body")
    return msg.as_bytes()


def _queued(factory: sessionmaker[Session]) -> list[OutboundMessage]:
    with session_scope(factory) as session:
        rows = list(session.scalars(select(OutboundMessage)))
        for row in rows:
            _ = row.mime_blob
        session.expunge_all()
        return rows


def _folder_blobs(factory: sessionmaker[Session], role: SpecialFolder) -> list[bytes]:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=ALEX)))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        return [
            i.mime_blob or b""
            for i in session.scalars(select(Item).where(Item.folder_id == folder.id))
        ]


def _from_of(raw: bytes) -> str:
    return str(message_from_bytes(raw)["From"])


def _code(message) -> str:  # type: ignore[no-untyped-def]
    node = message.find(f"{{{NS_M}}}ResponseCode")
    return node.text


def _ews(http: TestClient, user: str = ALEX) -> EwsClient:
    return EwsClient(http, username=user, password="pw")


async def _create(c: EwsClient, disposition: str, inner: str, saved: str = ""):  # type: ignore[no-untyped-def]
    body = (
        f'<m:CreateItem MessageDisposition="{disposition}">{saved}<m:Items><t:Message>{inner}'
        "</t:Message></m:Items></m:CreateItem>"
    )
    response = await c.call(body)
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    return message


def _mime_el(raw: bytes) -> str:
    return f"<t:MimeContent>{base64.b64encode(raw).decode('ascii')}</t:MimeContent>"


# ---- the rule itself ------------------------------------------------------------------------


def test_send_identity_keeps_an_owned_alias_and_its_spelling(
    factory: sessionmaker[Session],
) -> None:
    from pyexchangeserver.ews.access import AccessContext, SendIdentityError
    from pyexchangeserver.store import User

    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == ALEX))
        assert user is not None and user.mailbox is not None
        access = AccessContext(
            principal=user,
            principal_mailbox=user.mailbox,
            effective_mailbox=user.mailbox,
            session=session,
            grants={},
        )
        assert access.send_identity(None) == (ALEX, None)
        assert access.send_identity(ALIAS) == (ALIAS, None)
        assert access.send_identity("A@example.NET") == ("A@example.NET", None)
        assert access.send_identity(NAMED) == (NAMED, None)
        assert access.send_identity(ALEX) == (ALEX, None)
        with pytest.raises(SendIdentityError):
            access.send_identity("pat@example.org")
        with pytest.raises(SendIdentityError):
            access.send_identity("nobody@elsewhere.example")


def test_an_owned_alias_from_passes_byte_identical(factory: sessionmaker[Session]) -> None:
    from pyexchangeserver.ews.access import AccessContext, SendIdentityError
    from pyexchangeserver.ews.sendmime import enforce_send_identity
    from pyexchangeserver.store import User

    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == ALEX))
        assert user is not None and user.mailbox is not None
        access = AccessContext(
            principal=user,
            principal_mailbox=user.mailbox,
            effective_mailbox=user.mailbox,
            session=session,
            grants={},
        )
        for from_ in (ALIAS, NAMED, "A@example.NET", ALEX):
            raw = _mime(from_)
            assert enforce_send_identity(access, raw) == raw
        with pytest.raises(SendIdentityError):
            enforce_send_identity(access, _mime("pat@example.org"))
        with pytest.raises(SendIdentityError):
            enforce_send_identity(access, _mime(f"{ALIAS}, pat@example.org"))
        stamped = enforce_send_identity(access, b"To: a@b.example\r\nSubject: x\r\n\r\nhi\r\n")
        assert _from_of(stamped) == ALEX


# ---- every EWS send surface -----------------------------------------------------------------


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy"])
@pytest.mark.parametrize("from_", [ALIAS, NAMED])
async def test_createitem_mimecontent_from_the_alias(
    http: TestClient, factory: sessionmaker[Session], disposition: str, from_: str
) -> None:
    message = await _create(_ews(http), disposition, _mime_el(_mime(from_, bcc="dan@x.example")))
    assert _code(message) == "NoError"
    (row,) = _queued(factory)
    assert row.envelope_from == ALIAS
    assert _from_of(row.mime_blob) == from_
    assert b"Bcc" not in row.mime_blob
    if disposition == "SendAndSaveCopy":
        (copy,) = _folder_blobs(factory, SpecialFolder.SENT)
        assert _from_of(copy) == from_


async def test_createitem_mimecontent_with_t_from_beside_it(
    http: TestClient, factory: sessionmaker[Session]
) -> None:
    inner = (
        _mime_el(_mime(NAMED)) + f"<t:From><t:Mailbox><t:Name>Alex at Example</t:Name>"
        f"<t:EmailAddress>{ALIAS}</t:EmailAddress></t:Mailbox></t:From>"
    )
    message = await _create(_ews(http), "SendAndSaveCopy", inner)
    assert _code(message) == "NoError"
    (row,) = _queued(factory)
    assert row.envelope_from == ALIAS and _from_of(row.mime_blob) == NAMED


async def test_createitem_item_elements_from_the_alias(
    http: TestClient, factory: sessionmaker[Session]
) -> None:
    inner = (
        "<t:Subject>Compose</t:Subject>"
        '<t:Body BodyType="Text">hi</t:Body>'
        f"<t:ToRecipients><t:Mailbox><t:EmailAddress>{CAROL}</t:EmailAddress></t:Mailbox></t:ToRecipients>"
        f"<t:CcRecipients><t:Mailbox><t:EmailAddress>{BOB}</t:EmailAddress></t:Mailbox></t:CcRecipients>"
        "<t:BccRecipients><t:Mailbox><t:EmailAddress>dan@x.example</t:EmailAddress></t:Mailbox>"
        "</t:BccRecipients>"
        f"<t:From><t:Mailbox><t:Name>Alex at Example</t:Name>"
        f"<t:EmailAddress>{escape(ALIAS)}</t:EmailAddress></t:Mailbox></t:From>"
    )
    message = await _create(_ews(http), "SendAndSaveCopy", inner)
    assert _code(message) == "NoError"
    (row,) = _queued(factory)
    assert row.envelope_from == ALIAS
    assert "a@example.net" in _from_of(row.mime_blob) and "Alex at Example" in _from_of(
        row.mime_blob
    )
    (copy,) = _folder_blobs(factory, SpecialFolder.SENT)
    assert "a@example.net" in _from_of(copy)


async def test_save_only_then_send_item_of_an_alias_draft(
    http: TestClient, factory: sessionmaker[Session]
) -> None:
    c = _ews(http)
    saved = await _create(c, "SaveOnly", _mime_el(_mime(NAMED)))
    assert _code(saved) == "NoError"
    item_id = saved.find(
        f".//{{{'http://schemas.microsoft.com/exchange/services/2006/types'}}}ItemId"
    )
    assert item_id is not None
    (sent,) = await c.send_item(item_id.get("Id") or "", save_to_sent=True)
    assert _code(sent) == "NoError"
    (row,) = _queued(factory)
    assert row.envelope_from == ALIAS and _from_of(row.mime_blob) == NAMED
    (copy,) = _folder_blobs(factory, SpecialFolder.SENT)
    assert _from_of(copy) == NAMED


def _deliver_original(factory: sessionmaker[Session]) -> str:
    original = EmailMessage()
    original["From"] = f"Bob <{BOB}>"
    original["To"] = ALEX
    original["Subject"] = "Budget"
    original["Message-ID"] = "<budget@other.example>"
    original.set_content("numbers")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=ALEX)))
        assert mailbox is not None
        return encode_item_id(mailbox.id, deliver(session, mailbox, original.as_bytes()).mid)


@pytest.mark.parametrize("verb", ["ReplyToItem", "ReplyAllToItem", "ForwardItem"])
async def test_response_objects_from_the_alias(
    http: TestClient, factory: sessionmaker[Session], verb: str
) -> None:
    original_id = _deliver_original(factory)
    to = (
        f"<t:ToRecipients><t:Mailbox><t:EmailAddress>{CAROL}</t:EmailAddress></t:Mailbox>"
        "</t:ToRecipients>"
        if verb == "ForwardItem"
        else ""
    )
    inner = (
        f"{to}<t:From><t:Mailbox><t:Name>Alex at Example</t:Name>"
        f"<t:EmailAddress>{ALIAS}</t:EmailAddress></t:Mailbox></t:From>"
        f'<t:ReferenceItemId Id="{original_id}"/>'
    )
    body = (
        f'<m:CreateItem MessageDisposition="SendAndSaveCopy"><m:Items><t:{verb}>{inner}'
        f"</t:{verb}></m:Items></m:CreateItem>"
    )
    response = await _ews(http).call(body)
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    assert _code(message) == "NoError"
    (row,) = _queued(factory)
    assert row.envelope_from == ALIAS
    assert "a@example.net" in _from_of(row.mime_blob)
    (copy,) = _folder_blobs(factory, SpecialFolder.SENT)
    assert "a@example.net" in _from_of(copy)


async def test_a_foreign_from_is_still_refused(
    http: TestClient, factory: sessionmaker[Session]
) -> None:
    for inner in (_mime_el(_mime("pat@example.org")), _mime_el(_mime(f"{ALIAS}, {BOB}"))):
        message = await _create(_ews(http), "SendOnly", inner)
        assert _code(message) == "ErrorSendAsDenied"
    assert _queued(factory) == []


async def test_an_absent_from_is_stamped_with_the_primary(
    http: TestClient, factory: sessionmaker[Session]
) -> None:
    raw = f"To: {CAROL}\r\nSubject: x\r\n\r\nhi\r\n".encode()
    message = await _create(_ews(http), "SendOnly", _mime_el(raw))
    assert _code(message) == "NoError"
    (row,) = _queued(factory)
    assert row.envelope_from == ALEX and _from_of(row.mime_blob) == ALEX


# ---- downstream: the signature follows the alias domain -------------------------------------


async def test_dkim_signs_an_ews_alias_send_as_with_the_alias_domain(
    http: TestClient, factory: sessionmaker[Session], tmp_path: Path
) -> None:
    keys = {}
    for domain in ("example.org", "example.net"):
        pem, txt = _dkim_pair()
        path = tmp_path / f"{domain}.pem"
        path.write_bytes(pem)
        keys[domain] = (path, txt)
    config = Config(
        dkim_domain="example.org",
        dkim_selector="s1",
        dkim_key_path=keys["example.org"][0],
        dkim_keys=(("example.net", "s2", keys["example.net"][0]),),
    )
    signer = _dkim_signer(config)
    assert signer is not None
    message = await _create(_ews(http), "SendOnly", _mime_el(_mime(NAMED)))
    assert _code(message) == "NoError"
    sent: list[tuple[str, bytes]] = []

    async def recording(sender: str, recipients: list[str], mime: bytes) -> None:
        sent.append((sender, mime))

    assert await OutboundRelay(factory, recording, dkim_signer=signer).process_once() == 1
    ((sender, mime),) = sent
    assert sender == ALIAS
    assert b"d=example.net" in mime.split(b"\r\n\r\n")[0]
    dns = {b"s2._domainkey.example.net.": keys["example.net"][1]}
    assert dkim.verify(
        mime, dnsfunc=lambda n, timeout=5: dns.get(n if isinstance(n, bytes) else n.encode())
    )


# ---- alias1-02: one plain mailbox, judged on its addr-spec, re-rendered ---------------------

_HOSTILE_FROMS = [
    "a@example.net, ceo@bank.com",  # (a) two mailboxes, the first owned
    "Name <a@example.net>, ceo@bank.com",  # (b)
    '"a@example.net" <ceo@bank.com>',  # (c) owned-looking display name, foreign addr-spec
    "a@example.net\r\nBcc: x@evil.example",  # (d) header injection
    "=?utf-8?q?a=40example=2Enet?= <ceo@bank.com>",  # (e) encoded-word look-alike
    "g: a@example.net;",  # (f) a group
    "<a@example.net> ceo@bank.com",
    "",
    "a@example.net\x00",
]


def _access(session: Session):  # type: ignore[no-untyped-def]
    from pyexchangeserver.ews.access import AccessContext
    from pyexchangeserver.store import User

    user = session.scalar(select(User).where(User.primary_address == ALEX))
    assert user is not None and user.mailbox is not None
    return AccessContext(
        principal=user,
        principal_mailbox=user.mailbox,
        effective_mailbox=user.mailbox,
        session=session,
        grants={},
    )


@pytest.mark.parametrize("hostile", _HOSTILE_FROMS)
def test_send_identity_refuses_anything_but_one_plain_owned_mailbox(
    factory: sessionmaker[Session], hostile: str
) -> None:
    from pyexchangeserver.ews.access import SendIdentityError

    with session_scope(factory) as session, pytest.raises(SendIdentityError):
        _access(session).send_identity(hostile)


def test_send_identity_returns_a_re_rendered_value(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        access = _access(session)
        assert access.send_identity('  "Alex, S" <A@example.NET> ') == (
            '"Alex, S" <A@example.NET>',
            None,
        )
        assert access.send_identity("Alex <a@example.net>") == ("Alex <a@example.net>", None)


@pytest.mark.parametrize("hostile", _HOSTILE_FROMS[:6])
async def test_hostile_from_over_mimecontent_and_t_from(
    http: TestClient, factory: sessionmaker[Session], hostile: str
) -> None:
    c = _ews(http)
    # MimeContent: the From header carrying the hostile value is never relayed as the alias.
    msg = EmailMessage()
    msg["To"] = CAROL
    msg["Subject"] = "x"
    msg.set_content("b")
    raw = b"From: " + hostile.encode().replace(b"\r\n", b"\r\n ") + b"\r\n" + msg.as_bytes()
    message = await _create(c, "SendOnly", _mime_el(raw))
    for row in _queued(factory):
        # only acceptable if judged on a genuinely owned single address
        assert "ceo@bank.com" not in _from_of(row.mime_blob)
        parsed = message_from_bytes(row.mime_blob)
        assert parsed["Bcc"] is None  # an injected line is at most folded text inside From
        # one of the caller's own addresses: the alias, or the primary when the field was one the
        # parser calls invalid (an injected line folded into it) and so was rewritten
        assert header_addresses(parse_bytes(row.mime_blob, SMTP_POLICY), "From") in (
            [ALIAS],
            [ALEX],
        )
    if _code(message) == "NoError":
        for row in _queued(factory):
            assert row.envelope_from in (ALIAS, ALEX)
    # t:From compose path: the element text is the whole requested value.
    inner = (
        "<t:Subject>x</t:Subject>"
        f"<t:ToRecipients><t:Mailbox><t:EmailAddress>{CAROL}</t:EmailAddress></t:Mailbox>"
        "</t:ToRecipients>"
        f"<t:From><t:Mailbox><t:EmailAddress>{escape(hostile)}</t:EmailAddress></t:Mailbox></t:From>"
    )
    before = len(_queued(factory))
    message = await _create(c, "SendOnly", inner)
    if "\n" in hostile:
        # an address holding a line break is unusable: skipped, the message goes from the primary
        assert _code(message) == "NoError"
        (new,) = _queued(factory)[before:]
        assert _from_of(new.mime_blob) == ALEX and new.envelope_from == ALEX
    else:
        assert _code(message) == "ErrorSendAsDenied"
        assert len(_queued(factory)) == before
