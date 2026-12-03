"""``web/core/prefs.py``: the preference store functions, the zone, ``POST /prefs/timezone`` and
the ``user-timezone`` meta."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from sqlalchemy import select

from pyexchangeserver.store import WebPref, session_scope
from pyexchangeserver.web.core.prefs import (
    DEFAULT_TIMEZONE,
    KEY_LIMIT,
    VALUE_LIMIT,
    SharedPrefs,
    delete_pref,
    get_pref,
    get_prefs,
    set_pref,
    shared_prefs,
    user_zone,
    zone_named,
)
from pyexchangeserver.web.core.sessions import request_prefs, request_zone

from .harness import ORIGIN, WebFactory, WebHarness, WebUser, add_user

META = re.compile(r'<meta name="user-timezone" content="([^"]*)">')


async def _web_with_two_users(make_web: WebFactory) -> tuple[WebHarness, WebUser]:
    harness = await make_web()
    assert harness.user is not None
    return harness, add_user(harness.factory, "bob@example.invalid")


async def test_set_get_upsert_and_delete(make_web: WebFactory) -> None:
    harness, _bob = await _web_with_two_users(make_web)
    assert harness.user is not None
    uid = harness.user.user_id
    with session_scope(harness.factory) as session:
        assert get_pref(session, uid, "mail.density", "normal") == "normal"
        set_pref(session, uid, "mail.density", "compact")
    with session_scope(harness.factory) as session:
        assert get_pref(session, uid, "mail.density", "normal") == "compact"
        set_pref(session, uid, "mail.density", "roomy")  # upsert, not a second row
    with session_scope(harness.factory) as session:
        assert get_pref(session, uid, "mail.density", "normal") == "roomy"
        assert len(session.scalars(select(WebPref)).all()) == 1
        delete_pref(session, uid, "mail.density")
        delete_pref(session, uid, "mail.density")  # a missing key is not an error
    with session_scope(harness.factory) as session:
        assert get_pref(session, uid, "mail.density", "normal") == "normal"


async def test_an_upsert_moves_updated_at(make_web: WebFactory) -> None:
    harness, _bob = await _web_with_two_users(make_web)
    assert harness.user is not None
    with session_scope(harness.factory) as session:
        set_pref(session, harness.user.user_id, "notes.sort", "date")
    with session_scope(harness.factory) as session:
        first = session.scalars(select(WebPref)).one().updated_at
        # Windows' clock ticks every ~15 ms: a write in the same tick carries the same stamp.
        while datetime.now(UTC) <= first.replace(tzinfo=UTC):
            time.sleep(0.001)
        set_pref(session, harness.user.user_id, "notes.sort", "title")
    with session_scope(harness.factory) as session:
        assert session.scalars(select(WebPref)).one().updated_at > first


async def test_prefixes_select_one_apps_keys_and_users_do_not_see_each_other(
    make_web: WebFactory,
) -> None:
    harness, bob = await _web_with_two_users(make_web)
    assert harness.user is not None
    alice = harness.user.user_id
    with session_scope(harness.factory) as session:
        set_pref(session, alice, "mail.a", "1")
        set_pref(session, alice, "mail.b", "2")
        set_pref(session, alice, "mailx", "no")  # not the "mail." namespace
        set_pref(session, alice, "calendar.view", "week")
        set_pref(session, alice, "clock", "24")
        set_pref(session, bob.user_id, "mail.a", "bob's")
    with session_scope(harness.factory) as session:
        assert get_prefs(session, alice, "mail.") == {"mail.a": "1", "mail.b": "2"}
        assert get_prefs(session, alice, "calendar.") == {"calendar.view": "week"}
        assert get_prefs(session, alice, "notes.") == {}
        assert get_prefs(session, alice, "") == {
            "mail.a": "1",
            "mail.b": "2",
            "mailx": "no",
            "calendar.view": "week",
            "clock": "24",
        }
        assert get_prefs(session, bob.user_id, "mail.") == {"mail.a": "bob's"}
        assert get_pref(session, bob.user_id, "calendar.view", "none") == "none"


async def test_like_wildcards_in_a_prefix_are_literal(make_web: WebFactory) -> None:
    harness, _bob = await _web_with_two_users(make_web)
    assert harness.user is not None
    uid = harness.user.user_id
    with session_scope(harness.factory) as session:
        set_pref(session, uid, "mail.x", "1")
        set_pref(session, uid, "mailzx", "2")
    with session_scope(harness.factory) as session:
        assert get_prefs(session, uid, "mail_") == {}
        assert get_prefs(session, uid, "m%") == {}


async def test_key_and_value_limits(make_web: WebFactory) -> None:
    harness, _bob = await _web_with_two_users(make_web)
    assert harness.user is not None
    uid = harness.user.user_id
    with session_scope(harness.factory) as session:
        set_pref(session, uid, "n" * KEY_LIMIT, "v" * VALUE_LIMIT)
        with pytest.raises(ValueError, match="key"):
            set_pref(session, uid, "n" * (KEY_LIMIT + 1), "v")
        with pytest.raises(ValueError, match="key"):
            set_pref(session, uid, "", "v")
        with pytest.raises(ValueError, match="value"):
            set_pref(session, uid, "notes.big", "v" * (VALUE_LIMIT + 1))
        assert get_prefs(session, uid, "") == {"n" * KEY_LIMIT: "v" * VALUE_LIMIT}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("timezone", "Mars/Olympus"),
        ("timezone", ""),
        ("timezone", "../etc/passwd"),
        ("week_start", "7"),
        ("week_start", "monday"),
        ("clock", "13"),
    ],
)
async def test_shared_keys_are_validated_and_nothing_is_written(
    make_web: WebFactory, key: str, value: str
) -> None:
    harness, _bob = await _web_with_two_users(make_web)
    assert harness.user is not None
    with session_scope(harness.factory) as session:
        with pytest.raises(ValueError):
            set_pref(session, harness.user.user_id, key, value)
        assert get_prefs(session, harness.user.user_id, "") == {}


async def test_zone_defaults_to_london_and_follows_the_stored_name(make_web: WebFactory) -> None:
    harness, bob = await _web_with_two_users(make_web)
    assert harness.user is not None
    alice = harness.user.user_id
    with session_scope(harness.factory) as session:
        assert user_zone(session, alice) == ZoneInfo(DEFAULT_TIMEZONE)
        assert shared_prefs(session, alice) == SharedPrefs()
        set_pref(session, alice, "timezone", "America/New_York")
        set_pref(session, alice, "clock", "24")
        set_pref(session, alice, "week_start", "1")
    with session_scope(harness.factory) as session:
        assert user_zone(session, alice).key == "America/New_York"
        assert user_zone(session, bob.user_id).key == DEFAULT_TIMEZONE
        assert shared_prefs(session, alice) == SharedPrefs("America/New_York", "24", 1)


async def test_an_invalid_stored_value_reads_as_the_default(make_web: WebFactory) -> None:
    harness, _bob = await _web_with_two_users(make_web)
    assert harness.user is not None
    uid = harness.user.user_id
    with session_scope(harness.factory) as session:  # rows a future version or a hand edit made
        for key, value in [("timezone", "Nowhere/Land"), ("clock", "7"), ("week_start", "x")]:
            session.add(WebPref(user_id=uid, key=key, value=value))
    with session_scope(harness.factory) as session:
        assert user_zone(session, uid).key == DEFAULT_TIMEZONE
        assert shared_prefs(session, uid) == SharedPrefs()


def test_zone_named_accepts_iana_keys_only() -> None:
    assert zone_named("Europe/London") is not None
    assert zone_named("UTC") is not None
    for bad in ["", "Mars/Olympus", "/etc/localtime", "../x", "Europe/../UTC", "x" * 100]:
        assert zone_named(bad) is None


# --- the route and the meta ---------------------------------------------------------------


async def test_the_meta_is_empty_until_a_zone_is_stored_then_carries_it(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    assert harness.user is not None
    for path in ["/", "/mail"]:
        assert META.findall(await (await harness.client.get(path)).text()) == [""]
    token = await harness.csrf_token(harness.client)
    response = await harness.client.post(
        "/prefs/timezone",
        data={"timezone": "Asia/Tokyo"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": token},
    )
    assert response.status == 204
    assert META.findall(await (await harness.client.get("/mail")).text()) == ["Asia/Tokyo"]
    with session_scope(harness.factory) as session:
        assert get_pref(session, harness.user.user_id, "timezone", "") == "Asia/Tokyo"


async def test_the_meta_is_not_on_the_sign_in_page(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    assert "user-timezone" not in await (await harness.client.get("/signin")).text()


async def test_an_unknown_zone_is_refused_422_and_not_stored(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    token = await harness.csrf_token(harness.client)
    headers = {"Origin": ORIGIN, "X-CSRF-Token": token}
    for data in [{"timezone": "Mars/Olympus"}, {"timezone": ""}, {}, {"timezone": "../x"}]:
        response = await harness.client.post("/prefs/timezone", data=data, headers=headers)
        assert response.status == 422
    with session_scope(harness.factory) as session:
        assert get_prefs(session, harness.user.user_id, "") == {}


async def test_the_post_needs_the_csrf_token_and_the_origin(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user is not None
    data = {"timezone": "Asia/Tokyo"}
    token = await harness.csrf_token(harness.client)
    for headers in [
        {"Origin": ORIGIN},  # no token
        {"Origin": ORIGIN, "X-CSRF-Token": "0" * 64},  # wrong token
        {"X-CSRF-Token": token},  # no Origin
        {"Origin": "https://evil.example", "X-CSRF-Token": token},
    ]:
        response = await harness.client.post("/prefs/timezone", data=data, headers=headers)
        assert response.status == 403
    with session_scope(harness.factory) as session:
        assert get_prefs(session, harness.user.user_id, "") == {}


async def test_a_visitor_without_a_session_cannot_post_it(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    response = await harness.client.post(
        "/prefs/timezone",
        data={"timezone": "Asia/Tokyo"},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )
    assert response.status in (303, 401, 403)


async def test_the_zone_is_per_user(make_web: WebFactory) -> None:
    harness, bob = await _web_with_two_users(make_web)
    token = await harness.csrf_token(harness.client)
    await harness.client.post(
        "/prefs/timezone",
        data={"timezone": "Asia/Tokyo"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": token},
    )
    other = harness.browser(bob)
    assert META.findall(await (await other.get("/")).text()) == [""]


async def test_request_zone_and_request_prefs_come_with_the_session(make_web: WebFactory) -> None:
    async def whoami(request: web.Request) -> web.Response:
        prefs = request_prefs(request)
        return web.json_response(
            {"zone": request_zone(request).key, "clock": prefs.clock, "week": prefs.week_start}
        )

    harness = await make_web(routes=[("GET", "/whoami", whoami)])
    assert harness.user is not None
    assert await (await harness.client.get("/whoami")).json() == {
        "zone": "Europe/London",
        "clock": "12",
        "week": 0,
    }
    with session_scope(harness.factory) as session:
        set_pref(session, harness.user.user_id, "timezone", "Asia/Tokyo")
        set_pref(session, harness.user.user_id, "clock", "24")
        set_pref(session, harness.user.user_id, "week_start", "1")
    assert await (await harness.client.get("/whoami")).json() == {
        "zone": "Asia/Tokyo",
        "clock": "24",
        "week": 1,
    }
