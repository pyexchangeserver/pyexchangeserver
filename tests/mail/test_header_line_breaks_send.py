"""A header that decodes to a line break never fails a send with an HTTP 500.

``=?utf-8?q?Bob=0D=0ABcc=3A_x?=`` is a legal RFC 2047 header word; READ as text it is a display name
holding a CR and an LF. The standard library refuses to build an address from one (a ValueError),
and anything that wrote the decoded text back into a header would start a header of its own. The
failure was an HTTP 500 on EWS CreateItem / SendItem (a MimeContent whose To name is such a word; a
typed ``t:Subject`` typed with a line break), and it sat in the shared MIME parser, so inbound mail
and every EAS send were exposed too.

Exchange keeps whatever string a header holds and RFC 2047-encodes it when it writes MIME
([MS-OXCMAIL] 2.1.3), so the answer is not an error: the line break reads as ONE space -- as
``compose.header_safe`` already treats a name a client types -- and the message is
accepted. What these tests pin: success instead of 500, no header of the sender's making, the
envelope unchanged, and the exact bytes of a message that never had the problem.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from pathlib import Path
from xml.etree.ElementTree import Element as ElementTreeElement

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.mime import defang_headers, parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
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

OWNER = "alice@example.com"
TO = "bob@remote.example"
EVIL = "spy@evil.example"

#: Display-name / subject words that decode to "<word>CR LF Bcc: spy@evil.example".
Q_BREAK = "=?utf-8?q?Bob=0D=0ABcc=3A_spy=40evil.example?="
B_BREAK = "=?utf-8?b?" + base64.b64encode(b"Bob\r\nBcc: spy@evil.example").decode() + "?="
LATIN_BREAK = "=?iso-8859-1?q?Jos=E9=0A=0DBcc=3A_x?="


def _mime(*, to: str = TO, subject: str = "hello", from_: str = OWNER, extra: str = "") -> bytes:
    return (
        f"From: {from_}\r\nTo: {to}\r\nSubject: {subject}\r\n{extra}"
        "Date: Mon, 13 Jul 2026 09:00:00 +0000\r\nMessage-ID: <b16@example.com>\r\n"
        "MIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nbody\r\n"
    ).encode()


def _header_names(raw: bytes) -> list[str]:
    return [name.lower() for name in message_from_bytes(raw)]


# --------------------------------------------------------------------------- #
# the pure parts
# --------------------------------------------------------------------------- #


def test_defang_turns_the_break_into_one_space_in_the_same_word_kind() -> None:
    for word in (Q_BREAK, B_BREAK):
        raw = _mime(to=f"{word} <{TO}>")
        fixed = defang_headers(raw)
        assert fixed != raw
        (address,) = message_from_bytes(fixed, policy=default_policy)["To"].addresses
        assert address.display_name == "Bob Bcc: spy@evil.example"
        assert address.addr_spec == TO


def test_defang_reads_the_declared_charset_and_collapses_a_run() -> None:
    fixed = defang_headers(_mime(subject=LATIN_BREAK))
    assert message_from_bytes(fixed, policy=default_policy)["Subject"] == "José Bcc: x"


def test_defang_handles_each_word_of_a_split_break() -> None:
    """A CR in one word and the LF in the next: every word is judged on its own."""
    raw = _mime(subject="=?utf-8?q?a=0D?= =?utf-8?q?=0Ab?=")
    subject = message_from_bytes(defang_headers(raw), policy=default_policy)["Subject"]
    assert "\r" not in subject and "\n" not in subject
    assert subject.replace(" ", "") == "ab"


def test_defang_removes_nul_too() -> None:
    subject = message_from_bytes(
        defang_headers(_mime(subject="=?utf-8?q?a=00b?=")), policy=default_policy
    )["Subject"]
    assert "\x00" not in subject


#: Every ``str.splitlines`` boundary but CR and LF: the standard library refuses a header value
#: holding one (``''.join(v.splitlines()) != v``) just as it does a CR or an LF.
OTHER_BREAKS = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]


def _word_of(text: str) -> str:
    return "=?utf-8?b?" + base64.b64encode(text.encode()).decode() + "?="


@pytest.mark.parametrize("brk", OTHER_BREAKS)
def test_defang_turns_every_other_splitlines_boundary_into_one_space(brk: str) -> None:
    raw = _mime(subject=_word_of(f"Invoice{brk}{brk}due"))
    subject = message_from_bytes(defang_headers(raw), policy=default_policy)["Subject"]
    assert subject == "Invoice due"
    parsed = parse_message(raw)
    assert parsed.subject == "Invoice due"
    assert "".join(parsed.subject.splitlines()) == parsed.subject


@pytest.mark.parametrize("control", ["\x01", "\x08", "\x0e", "\x1b", "\x1f"])
def test_defang_drops_the_other_c0_controls_and_keeps_a_tab(control: str) -> None:
    raw = _mime(subject=_word_of(f"a{control}b\tc"))
    assert message_from_bytes(defang_headers(raw), policy=default_policy)["Subject"] == "ab\tc"
    tab_only = _mime(subject=_word_of("a\tb"))
    assert defang_headers(tab_only) is tab_only  # nothing to change: the same bytes


@pytest.mark.parametrize("brk", ["\r", "\n", "\x00", *OTHER_BREAKS])
def test_header_safe_makes_a_value_the_standard_library_accepts(brk: str) -> None:
    from pyexchangeserver.compose import header_safe

    safe = header_safe(f"Re: a{brk}b{brk}{brk}c ")
    assert safe == "Re: a b c"
    message = EmailMessage()
    message["Subject"] = safe  # raised ValueError for the boundaries header_safe did not know


def test_header_safe_drops_c0_controls_and_turns_a_tab_into_a_space() -> None:
    from pyexchangeserver.compose import header_safe

    assert header_safe("a\x01b\x1fc\td") == "abc d"
    assert header_safe("  plain Zo\u00eb  ") == "plain Zo\u00eb"


def test_defang_returns_the_very_same_bytes_when_nothing_needs_it() -> None:
    plain = _mime(to=f"=?utf-8?q?Zo=C3=AB?= <{TO}>", subject="=?utf-8?b?5pel5pys?=")
    assert defang_headers(plain) is plain  # encoded words that decode to no break: untouched
    assert defang_headers(b"Subject: x\r\n\r\nbody") is not None
    nothing = b"From: a@b\r\n\r\nbody has =?utf-8?q?x=0D=0Ay?= in it\r\n"
    assert defang_headers(nothing) is nothing  # the BODY is never read


def test_defang_leaves_the_body_alone() -> None:
    raw = _mime(subject=Q_BREAK) + b"also =?utf-8?q?x=0D=0Ay?= here\r\n"
    fixed = defang_headers(raw)
    assert fixed.endswith(b"also =?utf-8?q?x=0D=0Ay?= here\r\n")


def test_defang_ignores_a_word_it_cannot_decode() -> None:
    raw = _mime(subject="=?no-such-charset?q?abc?= =?utf-8?x?abc?=")
    assert defang_headers(raw) is raw


@pytest.mark.parametrize("header", ["From", "To", "Cc", "Bcc", "Reply-To", "Sender"])
def test_parse_message_survives_a_break_in_any_address_header(header: str) -> None:
    extra = "" if header in ("From", "To") else f"{header}: {Q_BREAK} <x@remote.example>\r\n"
    fields = {"from_": f"{Q_BREAK} <{OWNER}>"} if header == "From" else {}
    if header == "To":
        fields["to"] = f"{Q_BREAK} <{TO}>"
    parsed = parse_message(_mime(extra=extra, **fields))

    people = [
        parsed.sender,
        parsed.actual_sender,
        *parsed.to,
        *parsed.cc,
        *parsed.bcc,
        *parsed.reply_to,
    ]
    named = [p for p in people if p is not None and p.name]
    assert named, "the header was read, not dropped"
    for person in named:
        assert person.name == "Bob Bcc: spy@evil.example"
        assert not any(ch in person.name + person.address for ch in "\r\n\x00")


def test_parse_message_subject_has_no_break() -> None:
    parsed = parse_message(_mime(subject=Q_BREAK))
    assert parsed.subject == "Bob Bcc: spy@evil.example"


def test_parse_message_reports_the_size_of_the_bytes_it_was_given() -> None:
    raw = _mime(subject=Q_BREAK)
    assert parse_message(raw).size == len(raw)


# --------------------------------------------------------------------------- #
# EWS
# --------------------------------------------------------------------------- #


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


def _relayed(factory: sessionmaker[Session]) -> bytes:
    with session_scope(factory) as session:
        row = session.scalar(select(OutboundMessage))
        assert row is not None
        assert json.loads(row.envelope_to) == [TO]  # nobody the break named is addressed
        return bytes(row.mime_blob)


def _assert_one_line_headers(raw: bytes) -> None:
    assert "bcc" not in _header_names(raw), "a header of the sender's making"
    assert _header_names(raw).count("subject") == 1


def _only_class(created: list[ElementTreeElement]) -> str:
    (message,) = created
    return str(message.get("ResponseClass"))


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy", "SaveOnly"])
@pytest.mark.parametrize("word", [Q_BREAK, B_BREAK])
async def test_ews_mime_whose_to_name_decodes_to_a_break_is_accepted(
    ews: Fixture, disposition: str, word: str
) -> None:
    factory, client = ews
    created = await _ews(client).create_item(
        disposition,
        mime=_mime(to=f"{word} <{TO}>"),
        saved_folder="drafts" if disposition == "SaveOnly" else "sentitems",
    )
    assert _only_class(created) == "Success"
    if disposition == "SaveOnly":
        return
    relayed = _relayed(factory)
    _assert_one_line_headers(relayed)
    (address,) = message_from_bytes(relayed, policy=default_policy)["To"].addresses
    assert address.addr_spec == TO and address.display_name == "Bob Bcc: spy@evil.example"
    assert b"\r\nBcc:" not in relayed and b"\nBcc:" not in relayed


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy", "SaveOnly"])
async def test_ews_mime_subject_that_decodes_to_a_break_is_one_line(
    ews: Fixture, disposition: str
) -> None:
    factory, client = ews
    created = await _ews(client).create_item(
        disposition,
        mime=_mime(subject=Q_BREAK),
        saved_folder="drafts" if disposition == "SaveOnly" else "sentitems",
    )
    assert _only_class(created) == "Success"
    if disposition != "SendOnly":  # SendOnly leaves nothing behind but the relay
        with session_scope(factory) as session:
            stored = session.scalars(select(Item).where(Item.message_class == "IPM.Note")).all()
            assert stored and all("\r" not in i.subject and "\n" not in i.subject for i in stored)
            assert {i.subject for i in stored} == {"Bob Bcc: spy@evil.example"}
    if disposition != "SaveOnly":
        relayed = _relayed(factory)
        _assert_one_line_headers(relayed)
        assert message_from_bytes(relayed, policy=default_policy)["Subject"] == (
            "Bob Bcc: spy@evil.example"
        )


@pytest.mark.parametrize("disposition", ["SendOnly", "SendAndSaveCopy", "SaveOnly"])
@pytest.mark.parametrize("subject", ["Hello\nBcc: spy@evil.example", "Hello\rBcc: x", "a\r\nb"])
async def test_ews_typed_subject_with_a_line_break_is_accepted_as_one_line(
    ews: Fixture, disposition: str, subject: str
) -> None:
    factory, client = ews
    created = await _ews(client).create_item(
        disposition,
        subject=subject,
        body="x",
        to=[TO],
        saved_folder="drafts" if disposition == "SaveOnly" else "sentitems",
    )
    assert _only_class(created) == "Success"
    if disposition != "SaveOnly":
        relayed = _relayed(factory)
        _assert_one_line_headers(relayed)
        parsed = message_from_bytes(relayed, policy=default_policy)
        assert "\n" not in parsed["Subject"] and "\r" not in parsed["Subject"]


@pytest.mark.parametrize("brk", ["\u2028", "\u2029", "\x85"])
async def test_ews_typed_subject_with_another_splitlines_boundary_is_one_line(
    ews: Fixture, brk: str
) -> None:
    """U+2028, U+2029 and NEL travel in XML text (unlike VT / FF) and the standard library
    refuses them in a header value just as it does a CR or LF."""
    factory, client = ews
    created = await _ews(client).create_item(
        "SendOnly", subject=f"Hello{brk}there", body="x", to=[TO], saved_folder="sentitems"
    )
    assert _only_class(created) == "Success"
    relayed = _relayed(factory)
    _assert_one_line_headers(relayed)
    assert message_from_bytes(relayed, policy=default_policy)["Subject"] == "Hello there"


@pytest.mark.parametrize("brk", ["\u2028", "\x85"])
async def test_ews_typed_recipient_name_with_another_splitlines_boundary_is_accepted(
    ews: Fixture, brk: str
) -> None:
    factory, client = ews
    body_xml = (
        '<m:CreateItem MessageDisposition="SendOnly"><m:Items><t:Message>'
        '<t:Subject>hi</t:Subject><t:Body BodyType="Text">x</t:Body>'
        f"<t:ToRecipients><t:Mailbox><t:Name>Bob{brk}Smith</t:Name>"
        f"<t:EmailAddress>{TO}</t:EmailAddress></t:Mailbox></t:ToRecipients>"
        "</t:Message></m:Items></m:CreateItem>"
    )
    response = await _ews(client).call(body_xml)
    (created,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    assert created.get("ResponseClass") == "Success"
    relayed = _relayed(factory)
    (address,) = message_from_bytes(relayed, policy=default_policy)["To"].addresses
    assert address.addr_spec == TO and address.display_name == "Bob Smith"


@pytest.mark.parametrize("brk", ["\u2028", "\x85"])
async def test_ews_recipient_address_with_another_splitlines_boundary_is_refused_not_a_500(
    ews: Fixture, brk: str
) -> None:
    """An address cannot be written into a header or an SMTP command around such a character, so
    it is refused as a recipient (like one holding a CR or LF), never composed into a header."""
    factory, client = ews
    created = await _ews(client).create_item(
        "SendOnly",
        subject="hi",
        body="x",
        to=[f"bob{brk}@remote.example"],
        saved_folder="sentitems",
    )
    assert _only_class(created) == "Error"
    with session_scope(factory) as session:
        assert session.scalar(select(OutboundMessage)) is None


async def test_ews_sending_a_draft_whose_headers_decode_to_breaks(ews: Fixture) -> None:
    """SaveOnly, then SendItem: the second request meets the stored bytes."""
    factory, client = ews
    c = _ews(client)
    (created,) = await c.create_item(
        "SaveOnly",
        mime=_mime(to=f"{Q_BREAK} <{TO}>", subject=B_BREAK),
        saved_folder="drafts",
    )
    assert created.get("ResponseClass") == "Success"
    item = created.find(f"{{{NS_M}}}Items/*/*")
    assert item is not None
    item_id = item.get("Id")
    assert item_id
    (sent,) = await c.send_item(item_id, save_to_sent=True)
    assert sent.get("ResponseClass") == "Success"
    _assert_one_line_headers(_relayed(factory))


async def test_ews_from_name_that_decodes_to_a_break_still_passes_the_identity_gate(
    ews: Fixture,
) -> None:
    """The anti-spoof gate reads the From header: a break in its NAME must neither 500 nor change
    who the message is from."""
    factory, client = ews
    created = await _ews(client).create_item(
        "SendAndSaveCopy",
        mime=_mime(from_=f"{Q_BREAK} <{OWNER}>"),
        saved_folder="sentitems",
    )
    assert _only_class(created) == "Success"
    relayed = _relayed(factory)
    _assert_one_line_headers(relayed)
    assert (
        message_from_bytes(relayed, policy=default_policy)["From"].addresses[0].addr_spec == OWNER
    )


async def test_ews_from_break_name_with_a_forged_address_is_still_refused(ews: Fixture) -> None:
    factory, client = ews
    created = await _ews(client).create_item(
        "SendOnly", mime=_mime(from_=f"{Q_BREAK} <boss@other.example>")
    )
    (message,) = created
    assert message.get("ResponseClass") == "Error"
    assert message.findtext(f"{{{NS_M}}}ResponseCode") == "ErrorSendAsDenied"


async def test_ews_a_message_without_the_problem_is_relayed_byte_for_byte(ews: Fixture) -> None:
    factory, client = ews
    raw = _mime(to=f"=?utf-8?q?Zo=C3=AB?= <{TO}>", subject="=?utf-8?b?5pel5pys?=")
    created = await _ews(client).create_item("SendOnly", mime=raw)
    assert _only_class(created) == "Success"
    relayed = _relayed(factory)
    # Date / Message-ID were present, no Bcc: the submit pipeline relays the bytes it was given.
    assert relayed.replace(b"\r\n", b"\n") == raw.replace(b"\r\n", b"\n")


# --------------------------------------------------------------------------- #
# inbound delivery shares the parser
# --------------------------------------------------------------------------- #


def test_inbound_mail_with_such_a_header_is_delivered(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'in.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw")
    raw = _mime(
        to=f"{Q_BREAK} <{OWNER}>",
        subject=B_BREAK,
        from_=f"{Q_BREAK} <sender@remote.example>",
        extra=f"Reply-To: {Q_BREAK} <r@remote.example>\r\n",
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        assert item.subject == "Bob Bcc: spy@evil.example"
        names = {r.display_name for r in item.recipients}
        assert all("\r" not in (n or "") and "\n" not in (n or "") for n in names)


# --------------------------------------------------------------------------- #
# EAS: SendMail, SmartReply and SmartForward share the seam
# --------------------------------------------------------------------------- #


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _phone(client: TestClient) -> EasClient:
    return EasClient(client, username=OWNER, password="pw")


def _compose(command: str, mime: bytes | None, *, item_id: str | None = None) -> Element:
    request = Element("ComposeMail", command)
    request.add(Element("ComposeMail", "ClientId", text="b16-1"))
    if item_id is not None:
        source = request.add(Element("ComposeMail", "Source"))
        source.add(Element("ComposeMail", "ItemId", text=item_id))
    request.add(Element("ComposeMail", "SaveInSentItems"))
    if mime is not None:
        request.add(Element("ComposeMail", "Mime", data=mime))
    return request


def _queued(factory: sessionmaker[Session]) -> bytes:
    with session_scope(factory) as session:
        row = session.scalar(select(OutboundMessage))
        assert row is not None, "nothing was sent"
        assert json.loads(row.envelope_to) == [TO]
        return bytes(row.mime_blob)


def _seed_source(factory: sessionmaker[Session]) -> tuple[str, str]:
    source = EmailMessage()
    source["From"] = "someone@remote.example"
    source["To"] = OWNER
    source["Subject"] = "original"
    source["Message-ID"] = "<src@example.com>"
    source.set_content("body")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, source.as_bytes())
        return str(item.folder.fid), str(item.mid)


@pytest.mark.parametrize("command", ["SendMail", "SmartReply", "SmartForward"])
async def test_eas_send_with_a_break_in_a_name_is_sent_as_one_line(
    eas: Fixture, command: str
) -> None:
    factory, client = eas
    item_id = None if command == "SendMail" else _seed_source(factory)[1]
    mime = _mime(to=f"{Q_BREAK} <{TO}>", subject=B_BREAK)
    response = await _phone(client).send(command, _compose(command, mime, item_id=item_id))
    assert response is None, "an empty 200: sent"
    relayed = _queued(factory)
    _assert_one_line_headers(relayed)
    (address,) = message_from_bytes(relayed, policy=default_policy)["To"].addresses
    assert address.display_name == "Bob Bcc: spy@evil.example"


async def test_eas_a_forwardee_name_with_a_line_break_is_one_line(eas: Fixture) -> None:
    """The 16.x Forwardees form composes the message here from names the device typed."""
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        event = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Planning\r\nBcc: spy@evil.example",
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in {
                    "eas:Calendar:StartTime": "20260713T090000Z",
                    "eas:Calendar:EndTime": "20260713T093000Z",
                    "eas:Calendar:UID": "uid-b16",
                }.items()
            ],
        )
        folder_id, item_id = str(calendar.fid), str(event.mid)
    request = Element("ComposeMail", "SmartForward")
    request.add(Element("ComposeMail", "ClientId", text="b16-fw"))
    source = request.add(Element("ComposeMail", "Source"))
    source.add(Element("ComposeMail", "FolderId", text=folder_id))
    source.add(Element("ComposeMail", "ItemId", text=item_id))
    person = request.add(Element("ComposeMail", "Forwardees")).add(
        Element("ComposeMail", "Forwardee")
    )
    person.add(Element("ComposeMail", "Email", text=TO))
    person.add(Element("ComposeMail", "Name", text="Bob\r\nBcc: spy@evil.example"))
    body = request.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="1"))
    body.add(Element("AirSyncBase", "Data", text="come along"))

    assert await _phone(client).send("SmartForward", request) is None
    relayed = _queued(factory)
    _assert_one_line_headers(relayed)
    parsed = message_from_bytes(relayed, policy=default_policy)
    assert "\n" not in parsed["Subject"] and "\r" not in parsed["Subject"]
    assert parsed["To"].addresses[0].addr_spec == TO
