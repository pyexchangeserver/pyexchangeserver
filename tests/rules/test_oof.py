"""Out-of-Office Set over EWS and EAS, and what each Get shows of it.

EWS ([MS-OXWOOF]):
* ``t:OofSettings`` is a TYPES-namespace element -- it was written as ``m:OofSettings``;
* a reply is HTML: a Set that carries one stores it as HTML, so the auto-reply goes out as
  ``text/html`` (it used to stay "TEXT" and an HTML reply was sent as ``text/plain``);
* EWS has no internal switch, so a successful Set re-enables internal replies that an EAS
  Settings/Oof had switched off;
* a Scheduled state needs a Duration that ends after it starts and in the future, else
  ``ErrorInvalidScheduledOofDuration`` and nothing is applied;
* an EAS-written plain-text reply is shown to an EWS client as HTML (line breaks kept).

EAS ([MS-ASCMD] 2.2.3.124): StartTime/EndTime are not stored unless OofState is 2; a plain-text
reply asked for as HTML keeps its line breaks; HTML asked for as text is converted by the one
converter every body surface uses.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from pathlib import Path
from xml.etree.ElementTree import Element as XmlElement

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.mime import parse_message
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.oof import maybe_oof_reply
from pyexchangeserver.store import (
    Mailbox,
    OofSettings,
    OofState,
    OutboundMessage,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

NS = "Settings"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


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


def _alice(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _oof_row(factory: sessionmaker[Session]) -> OofSettings:
    with session_scope(factory) as session:
        row = session.scalar(select(OofSettings))
        assert row is not None
        session.expunge(row)
        return row


def _set_body(
    state: str,
    *,
    internal: str | None = None,
    external: str | None = None,
    duration: tuple[str, str] | None = None,
    audience: str = "All",
) -> str:
    parts = [
        f"<t:OofState>{state}</t:OofState>",
        f"<t:ExternalAudience>{audience}</t:ExternalAudience>",
    ]
    if duration is not None:
        parts.append(
            f"<t:Duration><t:StartTime>{duration[0]}</t:StartTime>"
            f"<t:EndTime>{duration[1]}</t:EndTime></t:Duration>"
        )
    if internal is not None:
        parts.append(f"<t:InternalReply><t:Message>{internal}</t:Message></t:InternalReply>")
    if external is not None:
        parts.append(f"<t:ExternalReply><t:Message>{external}</t:Message></t:ExternalReply>")
    return (
        "<m:SetUserOofSettingsRequest>"
        "<t:Mailbox><t:Address>alice@example.com</t:Address></t:Mailbox>"
        f"<t:UserOofSettings>{''.join(parts)}</t:UserOofSettings>"
        "</m:SetUserOofSettingsRequest>"
    )


def _response_code(response: XmlElement) -> str:
    message = response.find(_m("ResponseMessage"))
    assert message is not None
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# EWS
# --------------------------------------------------------------------------- #


async def test_ews_get_serves_oof_settings_in_the_types_namespace(ews: Fixture) -> None:
    _factory, client = ews
    c = _alice(client)
    await c.call(_set_body("Enabled", internal="Away", external="Away"))
    response = await c.get_user_oof()
    assert response.find(_t("OofSettings")) is not None
    assert response.find(_m("OofSettings")) is None


async def test_ews_set_stores_the_replies_as_html(ews: Fixture) -> None:
    factory, client = ews
    await _alice(client).call(
        _set_body("Enabled", internal="&lt;b&gt;Away&lt;/b&gt;", external="&lt;i&gt;Away&lt;/i&gt;")
    )
    row = _oof_row(factory)
    assert (row.internal_body_type, row.external_body_type) == ("HTML", "HTML")
    assert row.internal_reply == "<b>Away</b>"


async def test_ews_html_reply_goes_out_as_text_html(ews: Fixture) -> None:
    """The user-visible half: the auto-reply of an HTML OOF is a text/html message."""
    factory, client = ews
    await _alice(client).call(
        _set_body("Enabled", internal="&lt;b&gt;Away&lt;/b&gt;", external="&lt;b&gt;Away&lt;/b&gt;")
    )
    sender = EmailMessage()
    sender["From"] = "carol@remote.example"
    sender["To"] = "alice@example.com"
    sender["Subject"] = "Question"
    sender["Message-ID"] = "<q-1@remote.example>"
    sender.set_content("Hello")
    raw = sender.as_bytes()
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        maybe_oof_reply(session, mailbox, raw, parse_message(raw))
        (queued,) = session.scalars(select(OutboundMessage)).all()
        reply = message_from_bytes(queued.mime_blob, policy=default_policy)
        assert reply.get_content_type() == "text/html"
        assert "<b>Away</b>" in str(reply.get_content())


async def test_ews_set_reenables_the_internal_audience_an_eas_set_switched_off(
    ews: Fixture,
) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        user_id = session.scalar(select(Mailbox.owner_user_id))
        assert user_id is not None
        session.add(OofSettings(user_id=user_id, internal_enabled=False, state=OofState.DISABLED))
    await _alice(client).call(_set_body("Enabled", internal="Away"))
    row = _oof_row(factory)
    assert row.internal_enabled is True
    assert row.state == OofState.ENABLED


async def test_ews_scheduled_without_a_duration_is_refused(ews: Fixture) -> None:
    factory, client = ews
    response = await _alice(client).call(_set_body("Scheduled", internal="Away"))
    assert _response_code(response) == "ErrorInvalidScheduledOofDuration"
    message = response.find(_m("ResponseMessage"))
    assert message is not None and message.get("ResponseClass") == "Error"
    assert message.findtext(_m("MessageText"))
    with session_scope(factory) as session:
        assert session.scalar(select(OofSettings)) is None  # nothing was applied


@pytest.mark.parametrize(
    ("start", "end"),
    [
        pytest.param(
            _iso(datetime.now(UTC) + timedelta(days=2)),
            _iso(datetime.now(UTC) + timedelta(days=1)),
            id="ends-before-it-starts",
        ),
        pytest.param(
            _iso(datetime.now(UTC) + timedelta(days=1)),
            _iso(datetime.now(UTC) + timedelta(days=1)),
            id="ends-when-it-starts",
        ),
        pytest.param(
            _iso(datetime.now(UTC) - timedelta(days=2)),
            _iso(datetime.now(UTC) - timedelta(days=1)),
            id="ends-in-the-past",
        ),
        pytest.param("garbage", "garbage", id="unreadable"),
    ],
)
async def test_ews_scheduled_with_a_duration_that_cannot_work_is_refused(
    ews: Fixture, start: str, end: str
) -> None:
    factory, client = ews
    response = await _alice(client).call(
        _set_body("Scheduled", internal="Away", duration=(start, end))
    )
    assert _response_code(response) == "ErrorInvalidScheduledOofDuration"
    with session_scope(factory) as session:
        assert session.scalar(select(OofSettings)) is None


async def test_ews_scheduled_with_a_future_window_is_stored(ews: Fixture) -> None:
    factory, client = ews
    start = datetime.now(UTC) + timedelta(days=1)
    end = datetime.now(UTC) + timedelta(days=3)
    response = await _alice(client).call(
        _set_body("Scheduled", internal="Away", duration=(_iso(start), _iso(end)))
    )
    assert _response_code(response) == "NoError"
    row = _oof_row(factory)
    assert row.state == OofState.SCHEDULED
    assert row.start_utc is not None and abs((row.start_utc - start).total_seconds()) < 1
    assert row.end_utc is not None and abs((row.end_utc - end).total_seconds()) < 1


async def test_ews_get_shows_an_eas_written_plain_text_reply_as_html(ews: Fixture) -> None:
    """EAS Settings/Oof stores the text the phone sent; an EWS client renders the message as HTML,
    where newlines would collapse and ``<`` would be taken for markup."""
    factory, client = ews
    with session_scope(factory) as session:
        user_id = session.scalar(select(Mailbox.owner_user_id))
        assert user_id is not None
        session.add(
            OofSettings(
                user_id=user_id,
                state=OofState.ENABLED,
                internal_reply="Back Monday.\nCall me <urgent> & I'll answer",
                internal_body_type="TEXT",
                external_reply="<p>Away</p>",
                external_body_type="HTML",
            )
        )
    response = await _alice(client).get_user_oof()
    settings = response.find(_t("OofSettings"))
    assert settings is not None
    internal = settings.findtext(f"{_t('InternalReply')}/{_t('Message')}") or ""
    assert "Back Monday.<br>" in internal
    assert "&lt;urgent&gt; &amp;" in internal
    assert settings.findtext(f"{_t('ExternalReply')}/{_t('Message')}") == "<p>Away</p>"


# --------------------------------------------------------------------------- #
# EAS
# --------------------------------------------------------------------------- #


def _eas_set(
    *,
    state: str | None = None,
    start: str | None = None,
    end: str | None = None,
    reply: str | None = None,
    body_type: str | None = None,
) -> Element:
    oof = Element(NS, "Oof")
    set_node = oof.add(Element(NS, "Set"))
    if state is not None:
        set_node.add(Element(NS, "OofState", text=state))
    if start is not None:
        set_node.add(Element(NS, "StartTime", text=start))
    if end is not None:
        set_node.add(Element(NS, "EndTime", text=end))
    if reply is not None:
        message = set_node.add(Element(NS, "OofMessage"))
        message.add(Element(NS, "AppliesToInternal"))
        message.add(Element(NS, "Enabled", text="1"))
        message.add(Element(NS, "ReplyMessage", text=reply))
        if body_type is not None:
            message.add(Element(NS, "BodyType", text=body_type))
    return oof


def _eas_get(body_type: str = "TEXT") -> Element:
    oof = Element(NS, "Oof")
    oof.add(Element(NS, "Get")).add(Element(NS, "BodyType", text=body_type))
    return oof


async def _settings(client: TestClient, prop: Element) -> Element:
    return await EasClient(client, username="alice@example.com", password="pw").settings(prop)


def _get(response: Element) -> Element:
    oof = response.find("Oof")
    assert oof is not None
    get = oof.find("Get")
    assert get is not None
    return get


async def test_eas_times_are_not_stored_unless_the_state_is_time_based(eas: Fixture) -> None:
    """[MS-ASCMD] 2.2.3.124: a full pair with OofState 1 is a success that stores nothing."""
    factory, client = eas
    response = await _settings(
        client,
        _eas_set(state="1", start="2026-07-10T00:00:00.000Z", end="2026-07-11T00:00:00.000Z"),
    )
    oof = response.find("Oof")
    assert oof is not None
    status = oof.find("Status")
    assert status is not None and status.text == "1"
    row = _oof_row(factory)
    assert row.start_utc is None and row.end_utc is None


async def test_eas_a_stale_window_does_not_come_back_with_the_next_time_based_state(
    eas: Fixture,
) -> None:
    factory, client = eas
    await _settings(
        client,
        _eas_set(state="2", start="2026-07-10T00:00:00.000Z", end="2026-07-11T00:00:00.000Z"),
    )
    await _settings(
        client,
        _eas_set(state="1", start="2026-08-01T00:00:00.000Z", end="2026-08-02T00:00:00.000Z"),
    )
    row = _oof_row(factory)
    # The window of the earlier time-based state is still the stored one; the Enabled Set's
    # window was ignored (it used to overwrite it).
    assert row.start_utc == datetime(2026, 7, 10, tzinfo=UTC)
    assert row.end_utc == datetime(2026, 7, 11, tzinfo=UTC)


async def test_eas_time_based_state_stores_its_window(eas: Fixture) -> None:
    factory, client = eas
    await _settings(
        client,
        _eas_set(state="2", start="2026-07-10T00:00:00.000Z", end="2026-07-11T00:00:00.000Z"),
    )
    row = _oof_row(factory)
    assert row.start_utc == datetime(2026, 7, 10, tzinfo=UTC)
    assert row.end_utc == datetime(2026, 7, 11, tzinfo=UTC)


async def test_eas_get_as_html_keeps_the_line_breaks_of_a_plain_text_reply(eas: Fixture) -> None:
    _factory, client = eas
    await _settings(
        client, _eas_set(state="1", reply="Back Monday.\nCall <me> & wait", body_type="TEXT")
    )
    message = _get(await _settings(client, _eas_get("HTML"))).find("OofMessage")
    assert message is not None
    reply = message.find("ReplyMessage")
    assert reply is not None and reply.text is not None
    assert "Back Monday.<br>" in reply.text
    assert "Call &lt;me&gt; &amp; wait" in reply.text


async def test_eas_get_as_text_converts_html_with_the_shared_converter(eas: Fixture) -> None:
    """HTML asked for as text: block ends become line breaks, entities are decoded, <head>/<style>
    content never appears (the regex it replaced left the stylesheet in the text)."""
    _factory, client = eas
    html = (
        "<html><head><style>p{color:red}</style></head>"
        "<body><p>Back Monday.</p><p>Tom &amp; Jerry<br>Call me</p></body></html>"
    )
    await _settings(client, _eas_set(state="1", reply=html, body_type="HTML"))
    message = _get(await _settings(client, _eas_get("TEXT"))).find("OofMessage")
    assert message is not None
    reply = message.find("ReplyMessage")
    assert reply is not None and reply.text is not None
    assert reply.text == "Back Monday.\n\nTom & Jerry\nCall me"
    assert "color" not in reply.text


async def test_eas_get_as_html_of_a_one_line_text_reply_reads_back_as_sent(eas: Fixture) -> None:
    """The conversion adds nothing to a reply that has no line break and no run of spaces (so a
    client that compares what it set with what it gets back, as the [MS-ASCMD] S16 suite does for
    the same body type, still sees equal text); only the characters HTML needs escaped change."""
    _factory, client = eas
    await _settings(
        client, _eas_set(state="1", reply="Back on Monday, Tom & Jerry", body_type="TEXT")
    )
    message = _get(await _settings(client, _eas_get("HTML"))).find("OofMessage")
    assert message is not None
    reply = message.find("ReplyMessage")
    assert reply is not None and reply.text == "Back on Monday, Tom &amp; Jerry"
