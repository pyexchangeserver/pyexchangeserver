"""Parity: the Auto-Reply the web writes against what EWS
SetUserOofSettings writes from the same start, compared row for row (the ``oof_settings`` row,
``activation_id`` included), and read back over EWS GetUserOofSettings and EAS Settings/Oof Get.

Ignored: nothing but the user (A and B are two accounts of one server, so each has its own row).
The one difference by design is the form's: it always sends every field, EWS only those present
(``settings_model.py``'s docstring).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest_asyncio
from sqlalchemy import select

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import OofSettings, session_scope, user_by_address
from pyexchangeserver.web.apps.mail import settings_model
from pyexchangeserver.web.apps.mail.settings_model import AutoReply
from scenarios.devices import NS_T, World, start_world  # noqa: F401

WEB_USER = "user-a@example.org"
MAC_USER = "user-b@example.org"
ZONE = ZoneInfo("Europe/London")


@pytest_asyncio.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    async with start_world(tmp_path / "server", also=(MAC_USER,)) as ready:
        yield ready


def stored(world: World, address: str) -> dict:
    with session_scope(world.server.factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        found = session.scalar(select(OofSettings).where(OofSettings.user_id == user.id))
        assert found is not None
        return {
            "state": str(found.state),
            "start": found.start_utc,
            "end": found.end_utc,
            "internal": found.internal_reply,
            "internal_type": found.internal_body_type,
            "external": found.external_reply,
            "external_type": found.external_body_type,
            "audience": found.external_audience,
            "internal_enabled": found.internal_enabled,
            "activation": found.activation_id,
        }


def web_save(world: World, form: AutoReply, now: datetime | None = None) -> list[str]:
    with session_scope(world.server.factory) as session:
        user = user_by_address(session, WEB_USER)
        assert user is not None
        return settings_model.save_auto_reply(session, user.id, form, ZONE, now)


def local(when: datetime) -> str:
    return when.astimezone(ZONE).strftime(settings_model.LOCAL_FORMAT)


async def test_an_enabled_reply_is_what_ews_set_user_oof_settings_stores(world: World) -> None:
    assert not web_save(
        world,
        AutoReply(
            enabled=True, internal="Back on Monday", external="Away until Monday", audience="known"
        ),
    )
    mac = world.others[MAC_USER].ews
    await mac.set_user_oof(MAC_USER, "Enabled", "Back on Monday", "Away until Monday")
    await mac.call(
        "<m:SetUserOofSettingsRequest>"
        f"<t:Mailbox><t:Address>{MAC_USER}</t:Address></t:Mailbox>"
        "<t:UserOofSettings><t:OofState>Enabled</t:OofState>"
        "<t:ExternalAudience>Known</t:ExternalAudience></t:UserOofSettings>"
        "</m:SetUserOofSettingsRequest>"
    )
    assert stored(world, WEB_USER) == stored(world, MAC_USER)


async def test_a_scheduled_reply_matches_ews_and_reads_back_over_ews_and_eas(world: World) -> None:
    start = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(hours=1)
    end = start + timedelta(days=3)
    assert not web_save(
        world,
        AutoReply(
            enabled=True,
            start=local(start),
            end=local(end),
            internal="Away",
            external="Away",
            audience="all",
        ),
    )
    mac = world.others[MAC_USER].ews
    stamp = lambda when: when.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    await mac.call(
        "<m:SetUserOofSettingsRequest>"
        f"<t:Mailbox><t:Address>{MAC_USER}</t:Address></t:Mailbox>"
        "<t:UserOofSettings><t:OofState>Scheduled</t:OofState>"
        "<t:ExternalAudience>All</t:ExternalAudience>"
        f"<t:Duration><t:StartTime>{stamp(start)}</t:StartTime><t:EndTime>{stamp(end)}</t:EndTime></t:Duration>"
        "<t:InternalReply><t:Message>Away</t:Message></t:InternalReply>"
        "<t:ExternalReply><t:Message>Away</t:Message></t:ExternalReply>"
        "</t:UserOofSettings></m:SetUserOofSettingsRequest>"
    )
    a, b = stored(world, WEB_USER), stored(world, MAC_USER)
    assert a == b and a["state"] == "scheduled"
    # EWS GetUserOofSettings (as the Mac reads it) for the web-written account
    got = await world.mac.ews.get_user_oof(WEB_USER)
    text = {e.tag.rsplit("}", 1)[-1]: e.text for e in got.iter() if e.text and e.text.strip()}
    assert text["OofState"] == "Scheduled" and text["ExternalAudience"] == "All"
    assert text["StartTime"] == stamp(start) and text["EndTime"] == stamp(end)
    assert [e.text for e in got.iter() if e.tag.endswith("}Message")] == ["Away", "Away"]
    # EAS Settings/Oof Get (as the phone reads it)
    oof = Element("Settings", "Oof")
    oof.add(Element("Settings", "Get")).add(Element("Settings", "BodyType", text="TEXT"))
    reply = await world.iphone.eas.settings(oof)
    oof_node = reply.find("Oof")
    assert oof_node is not None
    get = oof_node.find("Get")
    assert get is not None
    state_node = get.find("OofState")
    assert state_node is not None and state_node.text == "2"
    assert get.find("StartTime") is not None and get.find("EndTime") is not None
    messages = [m for m in get.children if m.tag == "OofMessage"]
    replies = [m.find("ReplyMessage") for m in messages]
    assert [r.text for r in replies if r is not None] == ["Away", "Away", "Away"]


async def test_turning_it_off_and_on_restarts_the_reply_once_cycle_like_ews(world: World) -> None:
    mac = world.others[MAC_USER].ews
    web_save(world, AutoReply(enabled=True, internal="x", audience="all"))
    await mac.set_user_oof(MAC_USER, "Enabled", "x", None)
    web_save(world, AutoReply(enabled=False, internal="x", audience="all"))
    await mac.set_user_oof(MAC_USER, "Disabled", None, None)
    assert stored(world, WEB_USER)["activation"] == stored(world, MAC_USER)["activation"] == 1
    web_save(world, AutoReply(enabled=True, internal="x", audience="all"))
    await mac.set_user_oof(MAC_USER, "Enabled", "x", None)
    a, b = stored(world, WEB_USER), stored(world, MAC_USER)
    assert a["activation"] == b["activation"] == 2 and a["state"] == b["state"] == "enabled"


async def test_the_same_refusals_as_ews_for_a_schedule_that_cannot_work(world: World) -> None:
    mac = world.others[MAC_USER].ews
    now = datetime.now(UTC)
    problems = web_save(
        world,
        AutoReply(
            enabled=True,
            start=local(now - timedelta(days=3)),
            end=local(now - timedelta(days=2)),
            audience="all",
        ),
    )
    assert problems == ["The end must be in the future."]
    refused = await mac.call(
        "<m:SetUserOofSettingsRequest>"
        f"<t:Mailbox><t:Address>{MAC_USER}</t:Address></t:Mailbox>"
        "<t:UserOofSettings><t:OofState>Scheduled</t:OofState><t:Duration>"
        f"<t:StartTime>{(now - timedelta(days=3)).strftime('%Y-%m-%dT%H:%M:%SZ')}</t:StartTime>"
        f"<t:EndTime>{(now - timedelta(days=2)).strftime('%Y-%m-%dT%H:%M:%SZ')}</t:EndTime>"
        "</t:Duration></t:UserOofSettings></m:SetUserOofSettingsRequest>"
    )
    assert "ErrorInvalidScheduledOofDuration" in "".join(e.text or "" for e in refused.iter())
    with session_scope(world.server.factory) as session:
        for address in (WEB_USER, MAC_USER):
            user = user_by_address(session, address)
            assert user is not None
            assert session.get(OofSettings, user.id) is None, "a refused Set stores nothing"
