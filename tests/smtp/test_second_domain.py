"""MD1 A1/A2: a second mail domain, end to end.

``alex@example.org`` holds the alias ``a@example.net`` (added through the admin command's own
function), and ``sam@example.net`` is a user whose PRIMARY address is in the second domain. Inbound
delivery, EAS and EWS sign-in, sending (envelope sender and DKIM), the GAL, autodiscover and the
domain lists are checked for both. Out of scope here and in the product: DNS (the second domain's
MX / SPF / DKIM / DMARC records, and the ``autodiscover.<domain>`` host).
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path

import aiosmtplib
import dkim
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from defusedxml import ElementTree as SafeET
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _dkim_signer, _inbound_smtp_factory
from pyexchangeserver.admin import cli
from pyexchangeserver.autodiscover import SCHEMA_MOBILESYNC, add_autodiscover_routes
from pyexchangeserver.config import Config
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations.getserviceconfiguration import local_domains
from pyexchangeserver.ews.soap import NS_T
from pyexchangeserver.ews.transport import add_ews_routes
from pyexchangeserver.smtp.helo import HeloGuard
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.outbound import OutboundRelay
from pyexchangeserver.store import (
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    User,
    UserAddress,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

ALEX = "alex@example.org"
SAM = "sam@example.net"
ALIAS = "a@example.net"


def _dkim_pair() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return pem, b"v=DKIM1; k=rsa; p=" + base64.b64encode(der)


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'md1.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALEX, "pw", display_name="Alex Example")
        create_user(session, SAM, "pw", display_name="Sam Example", given_name="Sam")
    return factory


@pytest.fixture
def aliased(factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> str:
    """``a@example.net`` added through the admin command."""
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(factory.kw["bind"].url))
    assert cli.main(["add-alias", ALEX, "A@example.NET", "--no-dns"]) == 0
    return ALIAS


@pytest_asyncio.fixture
async def http(factory: sessionmaker[Session], aliased: str) -> AsyncIterator[TestClient]:
    app = build_eas_app(factory)
    add_autodiscover_routes(app, factory)
    add_ews_routes(app, factory)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()


def _mime(from_: str, to: str = "carol@remote.example", subject: str = "Hello") -> bytes:
    msg = EmailMessage()
    msg["From"] = from_
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content("body")
    return msg.as_bytes()


def _inbox_subjects(factory: sessionmaker[Session], address: str) -> list[str]:
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == address))
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        return [i.subject for i in session.scalars(select(Item).where(Item.folder_id == inbox.id))]


def _queued(factory: sessionmaker[Session]) -> list[OutboundMessage]:
    with session_scope(factory) as session:
        rows = list(session.scalars(select(OutboundMessage)))
        for row in rows:
            _ = row.mime_blob  # load the deferred column before the session closes
        session.expunge_all()
        return rows


def _texts(element: WbxmlElement) -> list[str]:
    found = [element.text] if element.text else []
    for child in element.children:
        found += _texts(child)
    return found


# ---- A1: the admin commands -------------------------------------------------------------


def test_alias_commands(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(factory.kw["bind"].url))
    run = cli.main
    # stored lower-case; the server compares case-folded
    assert run(["add-alias", ALEX, "A@example.NET", "--no-dns"]) == 0
    with session_scope(factory) as session:
        assert session.scalar(select(UserAddress.address)) == "a@example.net"
    capsys.readouterr()
    # an existing alias (any case), a primary address (any case), and bad syntax are refused
    for taken in ("a@example.net", "A@EXAMPLE.NET", SAM, "SAM@example.net", ALEX):
        assert run(["add-alias", SAM, taken, "--no-dns"]) == 1, taken
    for bad in (
        "nodomain",
        "a b@example.net",
        "<a@example.net>",
        "a@@example.net",
        "a@example",
        "",
    ):
        assert run(["add-alias", SAM, bad, "--no-dns"]) == 1, bad
    assert run(["add-alias", "nobody@example.net", "x@example.net", "--no-dns"]) == 1
    err = capsys.readouterr().err
    assert "already an alias of alex@example.org" in err
    assert "already its primary address of sam@example.net" in err or "primary address" in err
    # list
    assert run(["add-alias", SAM, "s@example.net", "--no-dns"]) == 0
    capsys.readouterr()
    assert run(["list-aliases"]) == 0
    out = capsys.readouterr().out
    assert "a@example.net" in out and "s@example.net" in out
    assert run(["list-aliases", SAM]) == 0
    out = capsys.readouterr().out
    assert "s@example.net" in out and "a@example.net" not in out
    # remove: any case; a primary address is not an alias
    assert run(["remove-alias", "S@Example.net"]) == 0
    assert run(["remove-alias", "s@example.net"]) == 1
    assert run(["remove-alias", SAM]) == 1
    with session_scope(factory) as session:
        assert session.scalar(select(User).where(User.primary_address == SAM)) is not None


def test_add_alias_warns_when_the_mx_is_elsewhere(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(factory.kw["bind"].url))
    monkeypatch.setenv("PYEXCHANGE_HELO_NAME", "mail.example.org")
    zones = {
        ("example.org", "MX"): ["10 mail.example.org."],
        ("example.net", "MX"): ["10 mail.example.org."],
        ("elsewhere.example", "MX"): ["10 mx.other.example."],
        ("mail.example.org", "A"): ["192.0.2.1"],
        ("mx.other.example", "A"): ["198.51.100.9"],
        ("alt.example", "MX"): ["10 mx2.alt.example."],
        ("mx2.alt.example", "A"): ["192.0.2.1"],  # another name for this server
    }
    monkeypatch.setattr(cli, "dns_lookup", lambda name, rdtype: zones.get((name, rdtype), []))
    assert cli.main(["add-alias", ALEX, "a@example.net"]) == 0
    assert "WARNING" not in capsys.readouterr().err
    assert cli.main(["add-alias", ALEX, "y@alt.example"]) == 0
    assert "WARNING" not in capsys.readouterr().err
    assert cli.main(["add-alias", ALEX, "y@elsewhere.example"]) == 0  # warns, still stored
    assert "does not point at this server" in capsys.readouterr().err
    assert cli.main(["add-alias", ALEX, "y@nomx.example"]) == 0
    assert "no MX record" in capsys.readouterr().err
    with session_scope(factory) as session:
        assert session.scalar(
            select(UserAddress).where(UserAddress.address == "y@elsewhere.example")
        )


async def test_a_new_alias_domain_is_live_without_a_restart(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The HELO own-domain list (the one cached lookup) picks the new domain up within its TTL;
    the get-service-configuration list and recipient routing read the database each time."""
    clock = [1000.0]
    guard = HeloGuard(factory, Config(), clock=lambda: clock[0])
    assert "elsewhere.example" not in await guard._local_domains()
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(factory.kw["bind"].url))
    assert cli.main(["add-alias", ALEX, "me@elsewhere.example", "--no-dns"]) == 0
    clock[0] += 61
    assert "elsewhere.example" in await guard._local_domains()
    with session_scope(factory) as session:
        assert "elsewhere.example" in local_domains(session)


# ---- A2: inbound -----------------------------------------------------------------------


async def test_inbound_delivers_to_primary_and_alias_in_the_second_domain(
    factory: sessionmaker[Session], aliased: str
) -> None:
    handler = InboundHandler(factory)
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(handler, None), host="127.0.0.1", port=0
    )
    port = server.sockets[0].getsockname()[1]
    try:
        async with aiosmtplib.SMTP(hostname="127.0.0.1", port=port, start_tls=False) as smtp:
            await smtp.sendmail(
                "carol@remote.example", [SAM], _mime("c@remote.example", SAM, "to sam")
            )
            await smtp.sendmail(
                "carol@remote.example",
                ["A@EXAMPLE.NET"],
                _mime("c@remote.example", ALIAS, "to alias"),
            )
            with pytest.raises(aiosmtplib.SMTPRecipientsRefused):
                await smtp.sendmail(
                    "carol@remote.example", ["nobody@example.net"], _mime("c@remote.example")
                )
    finally:
        server.close()
        await server.wait_closed()
    assert _inbox_subjects(factory, SAM) == ["to sam"]
    assert _inbox_subjects(factory, ALEX) == ["to alias"]


# ---- A2: sign-in, sending ----------------------------------------------------------------


async def test_eas_and_ews_sign_in_with_the_second_domain_address(http: TestClient) -> None:
    sync = await EasClient(http, username=SAM, password="pw").folder_sync()
    status = sync.find("Status")
    assert status is not None and status.text == "1"
    folders = await EwsClient(http, username=SAM, password="pw").get_folder("inbox")
    assert folders  # the inbox of sam@example.net
    bad = EasClient(http, username=SAM, password="nope")
    with pytest.raises(Exception):  # noqa: B017, PT011 - 401 surfaces as the client's error
        await bad.folder_sync()


async def test_eas_send_as_primary_in_second_domain_uses_its_envelope_sender(
    http: TestClient, factory: sessionmaker[Session]
) -> None:
    eas = EasClient(http, username=SAM, password="pw")
    assert await eas.send_mail(_mime(SAM), client_id="s1") is None
    # a forged From of another user's address is rewritten to the sender's own
    assert await eas.send_mail(_mime(ALEX), client_id="s2") is None
    rows = _queued(factory)
    assert [r.envelope_from for r in rows] == [SAM, SAM]
    assert b"From: sam@example.net" in rows[1].mime_blob


async def test_eas_send_as_an_alias_in_the_second_domain(
    http: TestClient, factory: sessionmaker[Session]
) -> None:
    eas = EasClient(http, username=ALEX, password="pw")
    assert await eas.send_mail(_mime(ALIAS), client_id="a1") is None
    (row,) = _queued(factory)
    assert row.envelope_from == ALIAS  # SPF aligns with example.net
    assert b"From: a@example.net" in row.mime_blob


async def test_dkim_follows_the_from_domain_for_both_shapes(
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
    await EasClient(http, username=SAM, password="pw").send_mail(_mime(SAM), client_id="d1")
    await EasClient(http, username=ALEX, password="pw").send_mail(_mime(ALIAS), client_id="d2")
    await EasClient(http, username=ALEX, password="pw").send_mail(_mime(ALEX), client_id="d3")
    sent: list[bytes] = []

    async def recording(sender: str, recipients: list[str], mime: bytes) -> None:
        sent.append(mime)

    assert await OutboundRelay(factory, recording, dkim_signer=signer).process_once() == 3
    dns = {
        b"s1._domainkey.example.org.": keys["example.org"][1],
        b"s2._domainkey.example.net.": keys["example.net"][1],
    }
    domains = []
    for mime in sent:
        assert dkim.verify(
            mime, dnsfunc=lambda n, timeout=5: dns.get(n if isinstance(n, bytes) else n.encode())
        )
        domains.append(b"d=example.net" in mime.split(b"\r\n\r\n")[0])
    assert sorted(domains) == [False, True, True]


# ---- A2: directory, autodiscover ----------------------------------------------------------


async def test_gal_finds_the_second_domain_user_over_ews_and_eas(http: TestClient) -> None:
    ews = EwsClient(http, username=ALEX, password="pw")
    for query in ("Sam Example", "sam@example.net", "SAM@EXAMPLE.NET"):
        (message,) = await ews.resolve_names(query)
        boxes = [r.find(f"{{{NS_T}}}Mailbox") for r in message.iter(f"{{{NS_T}}}Resolution")]
        assert [b.findtext(f"{{{NS_T}}}EmailAddress") for b in boxes if b is not None] == [SAM], (
            query
        )
    # an alias resolves to the user that owns it
    (message,) = await ews.resolve_names("a@example.net")
    found = [
        b.findtext(f"{{{NS_T}}}EmailAddress")
        for b in (r.find(f"{{{NS_T}}}Mailbox") for r in message.iter(f"{{{NS_T}}}Resolution"))
        if b is not None
    ]
    assert found == [ALEX]  # the mailbox's primary address comes back

    request = WbxmlElement("ResolveRecipients", "ResolveRecipients")
    request.add(WbxmlElement("ResolveRecipients", "To", text="Sam"))
    response = await EasClient(http, username=ALEX, password="pw").send(
        "ResolveRecipients", request
    )
    assert response is not None
    assert SAM in json.dumps(_texts(response))


async def test_autodiscover_for_a_second_domain_primary_and_for_an_alias(http: TestClient) -> None:
    def body(email: str) -> bytes:
        ns = "http://schemas.microsoft.com/exchange/autodiscover/mobilesync/requestschema/2006"
        return (
            f'<?xml version="1.0" encoding="utf-8"?><Autodiscover xmlns="{ns}"><Request>'
            f"<EMailAddress>{email}</EMailAddress>"
            f"<AcceptableResponseSchema>{SCHEMA_MOBILESYNC}</AcceptableResponseSchema>"
            "</Request></Autodiscover>"
        ).encode()

    for user, email in ((SAM, SAM), (ALEX, ALIAS)):
        token = base64.b64encode(f"{user}:pw".encode()).decode()
        response = await http.post(
            "/autodiscover/autodiscover.xml",
            data=body(email),
            headers={"Authorization": f"Basic {token}"},
        )
        root = SafeET.fromstring(await response.text())
        names = {n.tag.rsplit("}", 1)[-1]: n.text for n in root.iter() if isinstance(n.tag, str)}
        assert names.get("Error") is None, email
        assert names.get("Type") == "MobileSync", email


async def test_service_configuration_lists_both_domains(
    factory: sessionmaker[Session], aliased: str
) -> None:
    with session_scope(factory) as session:
        assert local_domains(session) == ["example.net", "example.org"]
