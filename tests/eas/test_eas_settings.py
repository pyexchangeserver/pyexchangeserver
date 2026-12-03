"""Settings command Oof/DevicePassword conformance tests (MS-ASCMD S16 mirrors).

Per-case mirrors of the MS-ASCMD S16_Settings scenario, pinning both status
values and the SettingsResponse.xsd shapes (the Oof Get body is a sequence, so
child order and child *sets* are asserted, not just presence).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    OofReplyLog,
    OofSettings,
    OofState,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

NS = "Settings"


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _client(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


# --------------------------------------------------------------------------- #
# Request builders (mirroring the suite's Request.Settings* classes)
# --------------------------------------------------------------------------- #


def _oof_message(
    *audiences: str,
    enabled: str | None = None,
    reply: str | None = None,
    body_type: str | None = None,
) -> Element:
    message = Element(NS, "OofMessage")
    for audience in audiences:
        message.add(Element(NS, audience))
    if enabled is not None:
        message.add(Element(NS, "Enabled", text=enabled))
    if reply is not None:
        message.add(Element(NS, "ReplyMessage", text=reply))
    if body_type is not None:
        message.add(Element(NS, "BodyType", text=body_type))
    return message


def _oof_set(
    *messages: Element,
    state: str | None = None,
    start: str | None = None,
    end: str | None = None,
) -> Element:
    oof = Element(NS, "Oof")
    set_node = oof.add(Element(NS, "Set"))
    if state is not None:
        set_node.add(Element(NS, "OofState", text=state))
    if start is not None:
        set_node.add(Element(NS, "StartTime", text=start))
    if end is not None:
        set_node.add(Element(NS, "EndTime", text=end))
    for message in messages:
        set_node.add(message)
    return oof


def _oof_get(body_type: str = "TEXT") -> Element:
    oof = Element(NS, "Oof")
    oof.add(Element(NS, "Get")).add(Element(NS, "BodyType", text=body_type))
    return oof


def _device_password_set(password: str | None) -> Element:
    prop = Element(NS, "DevicePassword")
    set_node = prop.add(Element(NS, "Set"))
    if password is not None:
        set_node.add(Element(NS, "Password", text=password))
    return prop


# --------------------------------------------------------------------------- #
# Response shape helpers
# --------------------------------------------------------------------------- #


def _tags(element: Element) -> list[str]:
    return [child.tag for child in element.children]


def _child(element: Element, *tags: str) -> Element:
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None, f"<{tag}> has no text"
    return value


def _get_messages(response: Element) -> dict[str, Element]:
    """The Get's three OofMessages keyed by audience flag, shape-checked.

    SettingsResponse.xsd makes Get a sequence (OofState, StartTime?, EndTime?,
    OofMessage{0,3}); Exchange always returns all three audiences, in
    Internal / ExternalKnown / ExternalUnknown order.
    """
    get = _child(response, "Oof", "Get")
    tags = _tags(get)
    assert tags[0] == "OofState"
    assert tags[-3:] == ["OofMessage", "OofMessage", "OofMessage"]
    messages = [child for child in get.children if child.tag == "OofMessage"]
    flags = ("AppliesToInternal", "AppliesToExternalKnown", "AppliesToExternalUnknown")
    keyed: dict[str, Element] = {}
    for flag, message in zip(flags, messages, strict=True):
        applies = _child(message, flag)
        assert applies.text is None and not applies.children, f"<{flag}> must be an empty tag"
        # xs:all in the XSD, but pin the spec order; BodyType only with ReplyMessage.
        expected = [flag, "Enabled"]
        if message.find("ReplyMessage") is not None:
            expected += ["ReplyMessage", "BodyType"]
        assert _tags(message) == expected
        keyed[flag] = message
    return keyed


async def _settings(client: TestClient, *properties: Element) -> Element:
    response = await _client(client).settings(*properties)
    assert (response.ns, response.tag) == (NS, "Settings")
    return response


# --------------------------------------------------------------------------- #
# Oof state machine (S16_TC01 / TC03 / TC17)
# --------------------------------------------------------------------------- #


async def test_oof_set_state_returns_success(eas: Fixture) -> None:
    """S16_TC01: Set OofState=2 -> command Status 1 and Oof Status 1."""
    _factory, client = eas
    response = await _settings(client, _oof_set(state="2"))
    assert _text(response, "Status") == "1"
    oof = _child(response, "Oof")
    assert _tags(oof) == ["Status"]  # a Set acknowledgement carries no Get
    assert _text(oof, "Status") == "1"


@pytest.mark.parametrize("bound", ["start", "end"])
async def test_oof_one_time_bound_without_other_is_status_2(eas: Fixture, bound: str) -> None:
    """S16_TC03: StartTime or EndTime alone -> Oof Status 2, nothing applied."""
    _factory, client = eas
    start = "2026-07-10T00:00:00.000Z" if bound == "start" else None
    end = "2026-07-10T00:00:00.000Z" if bound == "end" else None
    response = await _settings(client, _oof_set(state="2", start=start, end=end))
    assert _text(response, "Status") == "1"
    oof = _child(response, "Oof")
    assert _tags(oof) == ["Status"]
    assert _text(oof, "Status") == "2"

    # The rejected Set left no trace: state still 0, no schedule.
    get_response = await _settings(client, _oof_get())
    get = _child(get_response, "Oof", "Get")
    assert _text(get, "OofState") == "0"
    assert get.find("StartTime") is None and get.find("EndTime") is None


async def test_oof_state_round_trips_through_get(eas: Fixture) -> None:
    """OofState 0/1/2 round-trip; state 2 carries its StartTime/EndTime pair."""
    _factory, client = eas
    for state in ("1", "0"):
        await _settings(client, _oof_set(state=state))
        get = _child(await _settings(client, _oof_get()), "Oof", "Get")
        assert _text(get, "OofState") == state
        assert get.find("StartTime") is None and get.find("EndTime") is None

    await _settings(
        client,
        _oof_set(state="2", start="2026-07-10T08:00:00.000Z", end="2026-07-11T08:00:00.000Z"),
    )
    get = _child(await _settings(client, _oof_get()), "Oof", "Get")
    assert _tags(get)[:3] == ["OofState", "StartTime", "EndTime"]  # XSD sequence order
    assert _text(get, "OofState") == "2"
    assert _text(get, "StartTime") == "2026-07-10T08:00:00.000Z"
    assert _text(get, "EndTime") == "2026-07-11T08:00:00.000Z"


async def test_oof_times_with_offset_normalise_to_utc(eas: Fixture) -> None:
    """The suite serializes DateTime.Today with a zone offset; we store UTC."""
    _factory, client = eas
    await _settings(
        client,
        _oof_set(state="2", start="2026-07-10T08:00:00+02:00", end="2026-07-11T10:30:00+02:00"),
    )
    get = _child(await _settings(client, _oof_get()), "Oof", "Get")
    assert _text(get, "StartTime") == "2026-07-10T06:00:00.000Z"
    assert _text(get, "EndTime") == "2026-07-11T08:30:00.000Z"


async def test_oof_times_without_state_follow_the_stored_state(eas: Fixture) -> None:
    """A Set with StartTime/EndTime and no OofState uses the STORED state for the
    "schedule only for OofState 2" rule: a stored Scheduled row takes the new times, a stored
    Enabled row keeps its old ones."""
    _factory, client = eas
    await _settings(
        client,
        _oof_set(state="2", start="2026-07-10T08:00:00.000Z", end="2026-07-11T08:00:00.000Z"),
    )
    await _settings(
        client,
        _oof_set(start="2026-08-01T09:00:00+02:00", end="2026-08-02T09:00:00.000Z"),
    )
    get = _child(await _settings(client, _oof_get()), "Oof", "Get")
    assert _text(get, "OofState") == "2"
    assert _text(get, "StartTime") == "2026-08-01T07:00:00.000Z"
    assert _text(get, "EndTime") == "2026-08-02T09:00:00.000Z"

    # A stored non-Scheduled state ignores the times: back to Scheduled afterwards shows the
    # window the row still holds.
    await _settings(client, _oof_set(state="1"))
    await _settings(
        client,
        _oof_set(start="2026-09-01T00:00:00.000Z", end="2026-09-02T00:00:00.000Z"),
    )
    await _settings(client, _oof_set(state="2"))
    get = _child(await _settings(client, _oof_get()), "Oof", "Get")
    assert _text(get, "StartTime") == "2026-08-01T07:00:00.000Z"
    assert _text(get, "EndTime") == "2026-08-02T09:00:00.000Z"


async def test_oof_state_not_two_with_both_times_succeeds(eas: Fixture) -> None:
    """S16_TC17: OofState=1 plus a full StartTime/EndTime pair -> Status 1."""
    _factory, client = eas
    response = await _settings(
        client,
        _oof_set(state="1", start="2026-07-10T00:00:00.000Z", end="2026-07-11T00:00:00.000Z"),
    )
    assert _text(_child(response, "Oof"), "Status") == "1"


# --------------------------------------------------------------------------- #
# Per-audience OofMessage persistence (S16_TC05 / TC06 / TC07 / TC08 / TC10)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "flag",
    ["AppliesToInternal", "AppliesToExternalKnown", "AppliesToExternalUnknown"],
)
async def test_oof_message_round_trips_per_audience(eas: Fixture, flag: str) -> None:
    """S16_TC05/TC06/TC07 (and TC08's BodyType-with-ReplyMessage shape)."""
    _factory, client = eas
    set_response = await _settings(
        client,
        _oof_set(
            _oof_message(flag, enabled="1", reply="Out of office", body_type="TEXT"),
            state="2",
        ),
    )
    assert _text(_child(set_response, "Oof"), "Status") == "1"

    messages = _get_messages(await _settings(client, _oof_get()))
    message = messages[flag]
    assert _text(message, "Enabled") == "1"
    assert _text(message, "ReplyMessage") == "Out of office"
    assert _text(message, "BodyType") == "TEXT"


async def test_oof_message_without_reply_omits_body_type(eas: Fixture) -> None:
    """S16_TC09: Enabled=0 with no ReplyMessage -> neither ReplyMessage nor
    BodyType in the Get, even when a reply was stored before."""
    _factory, client = eas
    await _settings(
        client,
        _oof_set(
            _oof_message("AppliesToInternal", enabled="1", reply="Old reply", body_type="TEXT"),
            state="2",
        ),
    )
    set_response = await _settings(
        client, _oof_set(_oof_message("AppliesToInternal", enabled="0"), state="2")
    )
    assert _text(_child(set_response, "Oof"), "Status") == "1"

    message = _get_messages(await _settings(client, _oof_get()))["AppliesToInternal"]
    assert _tags(message) == ["AppliesToInternal", "Enabled"]
    assert _text(message, "Enabled") == "0"


async def test_oof_set_three_audiences(eas: Fixture) -> None:
    """S16_TC10: one Set for all three audiences; each Get echoes its own."""
    _factory, client = eas
    set_response = await _settings(
        client,
        _oof_set(
            _oof_message("AppliesToInternal", enabled="1", reply="Out of office", body_type="TEXT"),
            _oof_message(
                "AppliesToExternalKnown", enabled="1", reply="Call my mobile", body_type="TEXT"
            ),
            _oof_message(
                "AppliesToExternalUnknown", enabled="1", reply="Call my mobile", body_type="TEXT"
            ),
            state="2",
        ),
    )
    assert _text(_child(set_response, "Oof"), "Status") == "1"

    messages = _get_messages(await _settings(client, _oof_get()))
    expected = {
        "AppliesToInternal": "Out of office",
        "AppliesToExternalKnown": "Call my mobile",
        "AppliesToExternalUnknown": "Call my mobile",
    }
    for flag, reply in expected.items():
        assert _text(messages[flag], "Enabled") == "1"
        assert _text(messages[flag], "ReplyMessage") == reply
        assert _text(messages[flag], "BodyType") == "TEXT"


async def test_oof_set_touches_only_named_audiences(eas: Fixture) -> None:
    """A Set names its audiences; the others keep their stored settings."""
    _factory, client = eas
    await _settings(
        client,
        _oof_set(
            _oof_message("AppliesToInternal", enabled="1", reply="Internal", body_type="TEXT"),
            state="2",
        ),
    )
    await _settings(
        client,
        _oof_set(
            _oof_message("AppliesToExternalKnown", enabled="1", reply="External", body_type="TEXT")
        ),
    )
    messages = _get_messages(await _settings(client, _oof_get()))
    assert _text(messages["AppliesToInternal"], "ReplyMessage") == "Internal"
    assert _text(messages["AppliesToExternalKnown"], "ReplyMessage") == "External"


async def test_oof_message_for_all_audiences_in_one_element(eas: Fixture) -> None:
    """The suite's cleanup sends ONE OofMessage carrying all three AppliesTo
    flags with OofState=0; every audience must then read back Enabled 0."""
    _factory, client = eas
    await _settings(
        client,
        _oof_set(
            _oof_message("AppliesToInternal", enabled="1", reply="Out of office", body_type="TEXT"),
            state="2",
        ),
    )
    set_response = await _settings(
        client,
        _oof_set(
            _oof_message(
                "AppliesToInternal",
                "AppliesToExternalKnown",
                "AppliesToExternalUnknown",
                enabled="1",
                body_type="TEXT",
            ),
            state="0",
        ),
    )
    assert _text(_child(set_response, "Oof"), "Status") == "1"

    messages = _get_messages(await _settings(client, _oof_get()))
    for message in messages.values():
        # OofState 0 gates the reported Enabled flag; the cleared replies are gone.
        assert _text(message, "Enabled") == "0"
        assert message.find("ReplyMessage") is None


async def test_oof_get_honors_requested_body_type(eas: Fixture) -> None:
    """The Get's BodyType element picks the reply rendering (HTML <-> TEXT)."""
    _factory, client = eas
    await _settings(
        client,
        _oof_set(
            _oof_message(
                "AppliesToInternal", enabled="1", reply="<b>Out &amp; about</b>", body_type="HTML"
            ),
            state="1",
        ),
    )
    html = _get_messages(await _settings(client, _oof_get("HTML")))["AppliesToInternal"]
    assert _text(html, "ReplyMessage") == "<b>Out &amp; about</b>"
    assert _text(html, "BodyType") == "HTML"

    text = _get_messages(await _settings(client, _oof_get("TEXT")))["AppliesToInternal"]
    assert _text(text, "ReplyMessage") == "Out & about"
    assert _text(text, "BodyType") == "TEXT"


# --------------------------------------------------------------------------- #
# Oof validation statuses (S16_TC11 / TC12)
# --------------------------------------------------------------------------- #


async def test_oof_invalid_body_type_is_status_5(eas: Fixture) -> None:
    """S16_TC11: BodyType outside TEXT/HTML -> Oof Status 5, not a global 2."""
    _factory, client = eas
    response = await _settings(
        client,
        _oof_set(
            _oof_message(
                "AppliesToExternalKnown", enabled="1", reply="Oof", body_type="InvalidValue"
            )
        ),
    )
    assert _text(response, "Status") == "1"  # R484: not a protocol error
    oof = _child(response, "Oof")
    assert _tags(oof) == ["Status"]
    assert _text(oof, "Status") == "5"


async def test_oof_conflicting_external_replies_is_status_6(eas: Fixture) -> None:
    """S16_TC12: differing known/unknown external replies -> Oof Status 6."""
    factory, client = eas
    response = await _settings(
        client,
        _oof_set(
            _oof_message(
                "AppliesToExternalKnown",
                enabled="1",
                reply="Message to external known",
                body_type="TEXT",
            ),
            _oof_message(
                "AppliesToExternalUnknown",
                enabled="1",
                reply="Message to unknown external users",
                body_type="TEXT",
            ),
        ),
    )
    assert _text(response, "Status") == "1"
    assert _text(_child(response, "Oof"), "Status") == "6"

    # The conflicting Set applied nothing.
    with session_scope(factory) as session:
        settings = session.scalar(select(OofSettings))
        assert settings is None or settings.external_reply == ""


# --------------------------------------------------------------------------- #
# DevicePassword (S16_TC02 / TC16)
# --------------------------------------------------------------------------- #


async def test_device_password_empty_set_is_global_status_2(eas: Fixture) -> None:
    """S16_TC02 / R483: an empty DevicePassword Set is a protocol error —
    global Status 2 and NO property responses, even for valid siblings."""
    _factory, client = eas
    response = await _settings(client, _device_password_set(None), _oof_get())
    assert _tags(response) == ["Status"]
    assert _text(response, "Status") == "2"


async def test_device_password_too_long_is_status_5(eas: Fixture) -> None:
    """S16_TC16: a 256-character password -> DevicePassword Status 5."""
    _factory, client = eas
    response = await _settings(client, _device_password_set("password".ljust(256, "a")))
    assert _text(response, "Status") == "1"
    password = _child(response, "DevicePassword")
    assert _tags(password) == ["Status"]
    assert _text(password, "Status") == "5"


async def test_device_password_at_bound_is_accepted(eas: Fixture) -> None:
    """Settings.xsd caps Password at 255 characters; the bound itself passes."""
    _factory, client = eas
    response = await _settings(client, _device_password_set("p" * 255))
    assert _text(_child(response, "DevicePassword"), "Status") == "1"


# --------------------------------------------------------------------------- #
# Shared store row (EAS Settings/Oof and EWS Get/SetUserOofSettings)
# --------------------------------------------------------------------------- #


async def test_oof_set_updates_shared_store_row(eas: Fixture) -> None:
    """EAS writes land in the OofSettings shape the EWS operations read."""
    factory, client = eas
    await _settings(
        client,
        _oof_set(
            _oof_message("AppliesToInternal", enabled="1", reply="Inside", body_type="TEXT"),
            _oof_message("AppliesToExternalKnown", enabled="1", reply="Outside", body_type="TEXT"),
            state="1",
        ),
    )
    with session_scope(factory) as session:
        settings = session.scalar(select(OofSettings))
        assert settings is not None
        assert settings.state == OofState.ENABLED
        assert settings.internal_enabled is True
        assert settings.internal_reply == "Inside"
        assert settings.external_reply == "Outside"
        # Unknown-external was not named, so it keeps the row default (on),
        # and "all" is how the audience pair reads in EWS terms.
        assert settings.external_audience == "all"

    # Disabling the unknown audience narrows external_audience, EWS-style.
    await _settings(
        client, _oof_set(_oof_message("AppliesToExternalUnknown", enabled="0", reply="Outside"))
    )
    with session_scope(factory) as session:
        settings = session.scalar(select(OofSettings))
        assert settings is not None
        assert settings.external_audience == "known"


# --------------------------------------------------------------------------- #
# activation_id bump (scopes the reply-once OofReplyLog per enable cycle)
# --------------------------------------------------------------------------- #


def _activation_id(factory: sessionmaker[Session]) -> int:
    with session_scope(factory) as session:
        settings = session.scalar(select(OofSettings))
        assert settings is not None
        return settings.activation_id


async def test_oof_enable_bumps_activation_id(eas: Fixture) -> None:
    """DISABLED -> ENABLED bumps the activation_id off its 0 default."""
    factory, client = eas
    await _settings(client, _oof_set(state="1"))
    assert _activation_id(factory) == 1


async def test_oof_editing_reply_while_enabled_does_not_bump(eas: Fixture) -> None:
    """Editing reply text while already enabled must NOT bump (reply-once holds)."""
    factory, client = eas
    await _settings(client, _oof_set(state="1"))
    assert _activation_id(factory) == 1
    await _settings(
        client,
        _oof_set(_oof_message("AppliesToInternal", enabled="1", reply="edited"), state="1"),
    )
    assert _activation_id(factory) == 1


async def test_oof_enabled_to_scheduled_does_not_bump(eas: Fixture) -> None:
    """ENABLED <-> SCHEDULED stays within one enable cycle — no bump."""
    factory, client = eas
    await _settings(client, _oof_set(state="1"))
    assert _activation_id(factory) == 1
    await _settings(
        client,
        _oof_set(state="2", start="2026-07-16T00:00:00.000Z", end="2026-07-17T00:00:00.000Z"),
    )
    assert _activation_id(factory) == 1


async def test_oof_toggle_off_then_on_bumps_and_purges_log(eas: Fixture) -> None:
    """Disabling then re-enabling bumps again and purges the stale reply-once rows."""
    factory, client = eas
    await _settings(client, _oof_set(state="1"))
    assert _activation_id(factory) == 1
    # A reply was sent this cycle: seed its ledger row.
    with session_scope(factory) as session:
        settings = session.scalar(select(OofSettings))
        assert settings is not None
        session.add(
            OofReplyLog(user_id=settings.user_id, activation_id=1, sender="bob@example.com")
        )
    await _settings(client, _oof_set(state="0"))
    assert _activation_id(factory) == 1  # disabling never bumps
    await _settings(client, _oof_set(state="1"))
    assert _activation_id(factory) == 2
    with session_scope(factory) as session:
        # The activation_id<2 row is purged; the sender may reply-once again.
        assert session.scalars(select(OofReplyLog)).all() == []
