"""End to end: sticky Sync Options, MIMESupport on the wire and mail whose parts are
nested as EAS, EWS and SmartForward see it.

Messages are synthesized in the shapes Apple Mail, Gmail and Outlook produce; they go through the
real delivery path, so the attachment rows and bodies are whatever ``parse_message`` finds.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from mime_fixtures import _JPEG, _PDF, _PNG, binary, message, multipart, text
from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
    SyncState,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient, TestClient]

LONG_HTML = (
    "<html><body><p>" + "The quick brown fox jumps over the lazy dog. " * 6 + "</p></body></html>"
)


@pytest_asyncio.fixture
async def servers(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'b1.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
        create_user(session, "bob@example.com", "pw", display_name="Bob Example")
    eas = TestClient(TestServer(build_eas_app(factory)))
    ews = TestClient(TestServer(build_ews_app(factory)))
    await eas.start_server()
    await ews.start_server()
    try:
        yield factory, eas, ews
    finally:
        await eas.close()
        await ews.close()


def _alice(session: Session) -> Mailbox:
    user = session.scalar(select(User).where(User.primary_address == "alice@example.com"))
    assert user is not None
    box = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert box is not None
    return box


def _fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
    with session_scope(factory) as session:
        folder = folder_by_role(session, _alice(session).id, role)
        assert folder is not None
        return str(folder.fid)


def _deliver(
    factory: sessionmaker[Session], raw: bytes, role: SpecialFolder = SpecialFolder.INBOX
) -> int:
    with session_scope(factory) as session:
        return deliver(session, _alice(session), raw, folder_role=role).mid


def _eas(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _html_mail(subject: str, html: str = LONG_HTML) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob <bob@example.net>"
    msg["To"] = "Alice <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    msg.set_content("plain version " + subject)
    msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


def _options(
    *,
    prefs: tuple[tuple[int, int | None], ...] = (),
    mime_support: int | None = None,
    mime_truncation: int | None = None,
    extra: tuple[Element, ...] = (),
) -> Element:
    options = Element("AirSync", "Options")
    for element in extra:
        options.add(element)
    if mime_support is not None:
        options.add(Element("AirSync", "MIMESupport", text=str(mime_support)))
    if mime_truncation is not None:
        options.add(Element("AirSync", "MIMETruncation", text=str(mime_truncation)))
    for body_type, truncation in prefs:
        pref = options.add(Element("AirSyncBase", "BodyPreference"))
        pref.add(Element("AirSyncBase", "Type", text=str(body_type)))
        if truncation is not None:
            pref.add(Element("AirSyncBase", "TruncationSize", text=str(truncation)))
    return options


async def _sync(
    client: EasClient, fid: str, key: str, options: Element | None = None
) -> tuple[Element, str]:
    """One Sync; the Collection element and the new SyncKey."""
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    if key != "0":
        collection.add(Element("AirSync", "GetChanges", text="1"))
    if options is not None:
        collection.add(options)
    response = await client.send("Sync", request)
    assert response is not None
    result = response.find("Collections")
    assert result is not None
    got = result.find("Collection")
    assert got is not None
    new_key = got.find("SyncKey")
    assert new_key is not None and new_key.text
    return got, new_key.text


def _adds(collection: Element) -> list[Element]:
    commands = collection.find("Commands")
    return [] if commands is None else [c for c in commands.children if c.tag == "Add"]


def _body_of(add: Element) -> Element:
    app = add.find("ApplicationData")
    assert app is not None
    body = app.find("Body")
    assert body is not None
    return body


def _text(element: Element, tag: str) -> str | None:
    node = element.find(tag)
    return node.text if node is not None else None


# --- sticky Options --------------------------------------------------------------------------


async def test_options_sent_with_the_priming_sync_govern_the_syncs_after_it(
    servers: Fixture,
) -> None:
    factory, eas, _ews = servers
    fid = _fid(factory, SpecialFolder.INBOX)
    _deliver(factory, _html_mail("first"))
    client = _eas(eas)
    _, key = await _sync(client, fid, "0", _options(prefs=((2, 40),)))

    got, key = await _sync(client, fid, key)  # no Options: the previous block is used
    (add,) = _adds(got)
    body = _body_of(add)
    assert _text(body, "Type") == "2" and _text(body, "Truncated") == "1"
    assert len((_text(body, "Data") or "").encode()) == 40


async def test_a_later_sync_without_options_keeps_serving_the_same_way(servers: Fixture) -> None:
    factory, eas, _ews = servers
    fid = _fid(factory, SpecialFolder.INBOX)
    _deliver(factory, _html_mail("one"))
    client = _eas(eas)
    _, key = await _sync(client, fid, "0")
    got, key = await _sync(client, fid, key, _options(prefs=((2, 25),)))
    first = _body_of(_adds(got)[0])
    _deliver(factory, _html_mail("two"))
    got, key = await _sync(client, fid, key)  # Options-less poll
    second = _body_of(_adds(got)[0])
    assert (_text(first, "Type"), _text(first, "Truncated")) == ("2", "1")
    assert (_text(second, "Type"), _text(second, "Truncated")) == ("2", "1")
    assert len((_text(second, "Data") or "").encode()) == 25


async def test_new_options_replace_the_old_ones(servers: Fixture) -> None:
    factory, eas, _ews = servers
    fid = _fid(factory, SpecialFolder.INBOX)
    client = _eas(eas)
    _, key = await _sync(client, fid, "0", _options(prefs=((2, 25),)))
    _deliver(factory, _html_mail("a"))
    got, key = await _sync(client, fid, key, _options(prefs=((1, None),)))
    assert _text(_body_of(_adds(got)[0]), "Type") == "1"
    _deliver(factory, _html_mail("b"))
    got, key = await _sync(client, fid, key)
    body = _body_of(_adds(got)[0])
    assert _text(body, "Type") == "1" and _text(body, "Truncated") == "0"  # plain, whole
    _deliver(factory, _html_mail("c"))
    # an Options block with no BodyPreference replaces them with nothing: the server's default
    got, key = await _sync(client, fid, key, _options())
    assert _text(_body_of(_adds(got)[0]), "Type") == "1"
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == fid))
        assert state is not None and state.cached_options is not None
        assert json.loads(state.cached_options)["body_prefs"] == []


async def test_options_are_per_collection(servers: Fixture) -> None:
    factory, eas, _ews = servers
    inbox, sent = _fid(factory, SpecialFolder.INBOX), _fid(factory, SpecialFolder.SENT)
    _deliver(factory, _html_mail("in"))
    _deliver(factory, _html_mail("out"), SpecialFolder.SENT)
    client = _eas(eas)
    _, inbox_key = await _sync(client, inbox, "0", _options(prefs=((2, 30),)))
    _, sent_key = await _sync(client, sent, "0")
    got, _ = await _sync(client, inbox, inbox_key)
    assert _text(_body_of(_adds(got)[0]), "Truncated") == "1"
    got, _ = await _sync(client, sent, sent_key)
    body = _body_of(_adds(got)[0])
    assert _text(body, "Type") == "1" and _text(body, "Truncated") == "0"  # never sent Options


async def test_the_sms_options_block_does_not_govern_a_mail_collection(servers: Fixture) -> None:
    factory, eas, _ews = servers
    fid = _fid(factory, SpecialFolder.INBOX)
    _deliver(factory, _html_mail("sms"))
    client = _eas(eas)
    _, key = await _sync(client, fid, "0")
    sms = _options(prefs=((1, 5),), extra=(Element("AirSync", "Class", text="SMS"),))
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    collection.add(Element("AirSync", "GetChanges", text="1"))
    collection.add(sms)
    collection.add(_options(prefs=((2, None),)))
    response = await client.send("Sync", request)
    assert response is not None
    got = response.find("Collections")
    assert got is not None
    coll = got.find("Collection")
    assert coll is not None
    assert _text(_body_of(_adds(coll)[0]), "Type") == "2"


async def test_a_corrupt_options_cache_degrades_to_the_default(servers: Fixture) -> None:
    factory, eas, _ews = servers
    fid = _fid(factory, SpecialFolder.INBOX)
    _deliver(factory, _html_mail("corrupt"))
    client = _eas(eas)
    _, key = await _sync(client, fid, "0", _options(prefs=((2, 10),)))
    with session_scope(factory) as session:
        state = session.scalar(select(SyncState).where(SyncState.collection_key == fid))
        assert state is not None
        state.cached_options = json.dumps({"body_prefs": [{"type": "x"}, 7, {"type": 2}]})
    got, _ = await _sync(client, fid, key)
    body = _body_of(_adds(got)[0])
    assert _text(body, "Type") == "2" and _text(body, "Truncated") == "0"  # {"type": 2}, no size


# --- MIMESupport on the wire -----------------------------------------------------------------


async def test_sync_sends_mime_only_when_mimesupport_allows_it(servers: Fixture) -> None:
    factory, eas, _ews = servers
    fid = _fid(factory, SpecialFolder.INBOX)
    mid = _deliver(factory, _html_mail("mime"))
    client = _eas(eas)

    def type_and_data(got: Element) -> tuple[str | None, str | None]:
        body = _body_of(_adds(got)[0])
        return _text(body, "Type"), _text(body, "Data")

    _, key = await _sync(client, fid, "0")
    got, _ = await _sync(client, fid, key, _options(prefs=((4, None),)))
    assert type_and_data(got)[0] == "2" and type_and_data(got)[1] is None  # named, no Data

    _, key = await _sync(client, fid, "0")
    got, _ = await _sync(client, fid, key, _options(prefs=((2, None), (4, None))))
    assert type_and_data(got)[0] == "2"

    _, key = await _sync(client, fid, "0")
    got, _ = await _sync(client, fid, key, _options(prefs=((2, None), (4, None)), mime_support=2))
    kind, data = type_and_data(got)
    assert kind == "4" and data is not None and "Subject: mime" in data
    assert str(mid)  # the same message throughout


async def test_item_operations_fetch_follows_mimesupport(servers: Fixture) -> None:
    factory, eas, _ews = servers
    fid = _fid(factory, SpecialFolder.INBOX)
    mid = _deliver(factory, _html_mail("fetch"))
    client = _eas(eas)

    def request(mime_support: int | None) -> Element:
        root = Element("ItemOperations", "ItemOperations")
        fetch = root.add(Element("ItemOperations", "Fetch"))
        fetch.add(Element("ItemOperations", "Store", text="Mailbox"))
        fetch.add(Element("AirSync", "CollectionId", text=fid))
        fetch.add(Element("AirSync", "ServerId", text=str(mid)))
        options = fetch.add(Element("ItemOperations", "Options"))
        if mime_support is not None:
            options.add(Element("AirSync", "MIMESupport", text=str(mime_support)))
        options.add(Element("AirSyncBase", "BodyPreference")).add(
            Element("AirSyncBase", "Type", text="4")
        )
        return root

    async def fetched_body(mime_support: int | None) -> Element:
        response = await client.send("ItemOperations", request(mime_support))
        assert response is not None
        fetch = response.find("Response")
        assert fetch is not None
        found = fetch.find("Fetch")
        assert found is not None
        properties = found.find("Properties")
        assert properties is not None
        body = properties.find("Body")
        assert body is not None
        return body

    for denied in (None, 0, 1):  # a plain message is never sent as MIME for 0/absent/1
        body = await fetched_body(denied)
        assert _text(body, "Type") == "2" and body.find("Data") is None
    allowed = await fetched_body(2)
    assert _text(allowed, "Type") == "4" and "Subject: fetch" in (_text(allowed, "Data") or "")


async def test_a_calendar_note_survives_a_type4_preference(servers: Fixture) -> None:
    from pyexchangeserver.store import create_item

    factory, eas, _ews = servers
    with session_scope(factory) as session:
        calendar = folder_by_role(session, _alice(session).id, SpecialFolder.CALENDAR)
        assert calendar is not None
        create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Dentist",
            native_body_type=1,
            body="Bring the form",
        )
        fid = str(calendar.fid)
    client = _eas(eas)
    _, key = await _sync(client, fid, "0")
    got, _ = await _sync(client, fid, key, _options(prefs=((4, None), (2, None)), mime_support=2))
    body = _body_of(_adds(got)[0])
    assert _text(body, "Type") == "2" and "Bring the form" in (_text(body, "Data") or "")


# --- nested parts, as the three protocols see them -----------------------


def _apple_inline_photo() -> bytes:
    return message(
        multipart(
            "alternative",
            text("plain", "Look at this\n"),
            multipart(
                "related",
                text(
                    "html", '<html><body><p>Look at this</p><img src="cid:p1@apple"></body></html>'
                ),
                binary(
                    "image/jpeg", _JPEG, name="IMG_1.jpeg", disposition="inline", cid="p1@apple"
                ),
            ),
        )
    )


def _apple_split_html() -> bytes:
    return message(
        multipart(
            "alternative",
            text("plain", "before\n\nafter\n"),
            multipart(
                "mixed",
                text("html", "<html><body><p>before the picture</p></body></html>"),
                binary("application/pdf", _PDF, name="plan.pdf", disposition="inline"),
                text("html", "<html><body><p>after the picture</p></body></html>"),
            ),
        )
    )


async def test_eas_lists_the_inline_photo_and_serves_its_bytes(servers: Fixture) -> None:
    factory, eas, _ews = servers
    fid = _fid(factory, SpecialFolder.INBOX)
    _deliver(factory, _apple_inline_photo())
    client = _eas(eas)
    _, key = await _sync(client, fid, "0")
    got, _ = await _sync(client, fid, key, _options(prefs=((2, None),)))
    app = _adds(got)[0].find("ApplicationData")
    assert app is not None
    attachments = app.find("Attachments")
    assert attachments is not None
    (attachment,) = attachments.children
    assert _text(attachment, "DisplayName") == "IMG_1.jpeg"
    assert _text(attachment, "ContentId") == "p1@apple" and _text(attachment, "IsInline") == "1"
    assert _text(attachment, "Method") == "1"
    assert "cid:p1@apple" in (_text(_body_of(_adds(got)[0]), "Data") or "")

    fetch = await client.fetch_attachment(_text(attachment, "FileReference") or "")
    assert _text(fetch, "Status") == "1"
    properties = fetch.find("Properties")
    assert properties is not None
    assert base64.b64decode(_text(properties, "Data") or "") == _JPEG


async def test_eas_serves_the_text_after_an_inline_attachment(servers: Fixture) -> None:
    factory, eas, _ews = servers
    fid = _fid(factory, SpecialFolder.INBOX)
    _deliver(factory, _apple_split_html())
    client = _eas(eas)
    _, key = await _sync(client, fid, "0")
    got, _ = await _sync(client, fid, key, _options(prefs=((2, None),)))
    data = _text(_body_of(_adds(got)[0]), "Data") or ""
    assert data.index("before the picture") < data.index("after the picture")
    app = _adds(got)[0].find("ApplicationData")
    assert app is not None
    attachments = app.find("Attachments")
    assert attachments is not None
    ((pdf,),) = [[a] for a in attachments.children]
    assert _text(pdf, "DisplayName") == "plan.pdf" and _text(pdf, "IsInline") == "0"


async def test_ews_has_attachments_and_serves_the_nested_files(servers: Fixture) -> None:
    factory, _eas_client, ews = servers
    from pyexchangeserver.ews.items import encode_item_id

    with session_scope(factory) as session:
        mailbox = _alice(session)
        mid = deliver(session, mailbox, _apple_inline_photo()).mid
        item_id = encode_item_id(mailbox.id, mid)
    client = EwsClient(ews, username="alice@example.com", password="pw")
    (response,) = await client.get_item(item_id)
    items = response.find(f"{{{NS_M}}}Items")
    assert items is not None
    (item,) = list(items)
    has = item.find(f"{{{NS_T}}}HasAttachments")
    assert has is not None and has.text == "true"
    attachments = item.find(f"{{{NS_T}}}Attachments")
    assert attachments is not None
    (file_attachment,) = list(attachments)
    assert file_attachment.findtext(f"{{{NS_T}}}Name") == "IMG_1.jpeg"
    assert file_attachment.findtext(f"{{{NS_T}}}IsInline") == "true"
    assert file_attachment.findtext(f"{{{NS_T}}}ContentId") == "p1@apple"


async def test_smartforward_carries_the_nested_inline_image(servers: Fixture) -> None:
    factory, eas, _ews = servers
    gmail = message(
        multipart(
            "mixed",
            multipart(
                "related",
                multipart(
                    "alternative",
                    text("plain", "logo below\n"),
                    text("html", '<p>logo below</p><img src="cid:ii_logo">'),
                ),
                binary("image/png", _PNG, name="logo.png", disposition="inline", cid="ii_logo"),
            ),
            binary("application/pdf", _PDF, name="doc.pdf", disposition="attachment"),
        )
    )
    mid = _deliver(factory, gmail)
    request = Element("ComposeMail", "SmartForward")
    request.add(Element("ComposeMail", "ClientId", text="fwd-1"))
    source = request.add(Element("ComposeMail", "Source"))
    source.add(Element("ComposeMail", "ItemId", text=str(mid)))
    request.add(Element("ComposeMail", "SaveInSentItems"))
    mime = b"From: alice@example.com\r\nTo: bob@example.com\r\nSubject: Fwd: x\r\n\r\nfyi\r\n"
    request.add(Element("ComposeMail", "Mime", data=mime))
    result = await _eas(eas).send("SmartForward", request)
    assert result is None
    with session_scope(factory) as session:
        bob = session.scalar(select(User).where(User.primary_address == "bob@example.com"))
        assert bob is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == bob.id))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert inbox is not None
        (forwarded,) = inbox.items
        assert forwarded.mime_blob is not None
        attachments = parse_message(forwarded.mime_blob).attachments
    assert sorted((a.name, a.content) for a in attachments) == [
        ("doc.pdf", _PDF),
        ("logo.png", _PNG),
    ]


# --- a forwarded message attachment is an embedded message -------------------


async def test_a_forwarded_eml_is_method_5_and_fetches_as_the_message(servers: Fixture) -> None:
    factory, eas, _ews = servers
    inner = "From: carol@example.org\r\nSubject: Budget\r\n\r\nthe original\r\n"
    raw = message(
        multipart(
            "mixed",
            text("plain", "fyi\n"),
            f"Content-Type: message/rfc822\r\nContent-Disposition: attachment\r\n\r\n{inner}",
        )
    )
    _deliver(factory, raw)
    fid = _fid(factory, SpecialFolder.INBOX)
    client = _eas(eas)
    _, key = await _sync(client, fid, "0")
    got, _ = await _sync(client, fid, key, _options(prefs=((1, None),)))
    app = _adds(got)[0].find("ApplicationData")
    assert app is not None
    attachments = app.find("Attachments")
    assert attachments is not None
    (attachment,) = attachments.children
    assert _text(attachment, "Method") == "5" and _text(attachment, "DisplayName") == "Budget.eml"

    fetch = await client.fetch_attachment(_text(attachment, "FileReference") or "")
    assert _text(fetch, "Status") == "1"
    properties = fetch.find("Properties")
    assert properties is not None
    assert b"the original" in base64.b64decode(_text(properties, "Data") or "")


# --- the whole flag, on the wire ---------------------------------------


async def test_a_flag_with_every_child_round_trips_over_sync(servers: Fixture) -> None:
    factory, eas, _ews = servers
    fid = _fid(factory, SpecialFolder.INBOX)
    mid = _deliver(factory, _html_mail("flagged"))
    client = _eas(eas)
    _, key = await _sync(client, fid, "0")
    got, key = await _sync(client, fid, key, _options(prefs=((1, None),)))
    assert len(_adds(got)) == 1

    flag_children = [
        ("Tasks", "Subject", "Follow up"),
        ("Email", "Status", "2"),
        ("Email", "FlagType", "Flag for follow up"),
        ("Tasks", "StartDate", "2026-10-14T00:00:00.000Z"),
        ("Tasks", "DueDate", "2026-10-16T00:00:00.000Z"),
        ("Tasks", "UtcStartDate", "2026-10-14T07:00:00.000Z"),
        ("Tasks", "UtcDueDate", "2026-10-16T07:00:00.000Z"),
        ("Tasks", "ReminderSet", "1"),
        ("Tasks", "ReminderTime", "2026-10-16T08:00:00.000Z"),
        ("Tasks", "OrdinalDate", "2026-10-14T09:30:00.000Z"),
        ("Tasks", "SubOrdinalDate", "5555555"),
    ]
    request = Element("AirSync", "Sync")
    collection = request.add(Element("AirSync", "Collections")).add(
        Element("AirSync", "Collection")
    )
    collection.add(Element("AirSync", "SyncKey", text=key))
    collection.add(Element("AirSync", "CollectionId", text=fid))
    change = collection.add(Element("AirSync", "Commands")).add(Element("AirSync", "Change"))
    change.add(Element("AirSync", "ServerId", text=str(mid)))
    flag = change.add(Element("AirSync", "ApplicationData")).add(Element("Email", "Flag"))
    for ns, tag, value in flag_children:
        flag.add(Element(ns, tag, text=value))
    response = await client.send("Sync", request)
    assert response is not None

    # a second device (or this one, after a resync) reads the same flag back
    _, key = await _sync(client, fid, "0")
    got, _ = await _sync(client, fid, key, _options(prefs=((1, None),)))
    app = _adds(got)[0].find("ApplicationData")
    assert app is not None
    served = app.find("Flag")
    assert served is not None
    assert [(c.tag, c.text) for c in served.children] == [(t, v) for _ns, t, v in flag_children]
