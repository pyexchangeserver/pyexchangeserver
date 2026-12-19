"""Settings separates account defaults from app controls and server administration."""

from __future__ import annotations

from pyexchangeserver.store import session_scope
from pyexchangeserver.web.core.prefs import WEEK_START_KEY, SharedPrefs, set_pref, shared_prefs

from .harness import ORIGIN, WebFactory
from .helpers import assert_clean_markup, parse

PATH = "/settings/regional"
CHOICES = {"timezone": "Asia/Tokyo", "clock": "24", "week_start": "1"}


async def test_settings_links_to_real_app_controls(make_web: WebFactory) -> None:
    harness = await make_web()
    page = await (await harness.client.get("/settings")).text()
    assert_clean_markup(page)
    tree = parse(page)
    assert not tree.xpath('//main//a[@href="/admin"]')
    assert tree.xpath('//*[@id="apps"]//a/@href') == [
        "/mail/settings/viewing",
        "/calendar/settings?section=events",
        "/contacts/settings",
        "/reminders",
        "/notes",
        "/mail/settings/rules",
        "/settings/forwarding",
    ]
    for href in tree.xpath('//*[@id="apps"]//a/@href'):
        assert (await harness.client.get(href)).status == 200, href


async def test_settings_and_calendar_share_regional_preferences(make_web: WebFactory) -> None:
    harness = await make_web()
    client = harness.client
    token = await harness.csrf_token(client)
    result = await client.post(
        PATH, data=CHOICES, headers={"Origin": ORIGIN, "X-CSRF-Token": token}, allow_redirects=False
    )
    assert result.status == 303
    assert result.headers["Location"] == "/settings?saved=regional#regional"
    tree = parse(await (await client.get(result.headers["Location"])).text())
    assert "Date and time saved" in tree.text_content()
    for key, value in CHOICES.items():
        assert tree.xpath(f'//select[@name="{key}"]/option[@selected]/@value') == [value]
    bob = harness.add_user("bob@example.invalid")
    other = harness.browser(bob)
    assert 'name="user-timezone" content=""' in await (await other.get("/settings")).text()
    calendar = parse(await (await client.get("/calendar/settings?section=formats")).text())
    assert calendar.xpath('//select[@name="timezone"]/option[@selected]/@value') == ["Asia/Tokyo"]
    # Both pages offer the same first days of the week, so neither shows a day the other lacks.
    week = parse(await (await client.get("/calendar/settings?section=appearance")).text())
    offered = week.xpath('//select[@name="week_start"]/option/@value')
    assert tree.xpath('//select[@name="week_start"]/option/@value') == offered == ["0", "1", "6"]
    assert week.xpath('//select[@name="week_start"]/option[@selected]/@value') == ["1"]


async def test_regional_preferences_require_an_account(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    result = await harness.client.post(
        PATH, data=CHOICES, headers={"Origin": ORIGIN}, allow_redirects=False
    )
    assert result.status == 303
    assert result.headers["Location"] == "/signin"


async def test_regional_post_is_protected_and_atomic(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user
    client = harness.client
    assert (await client.post(PATH, data=CHOICES, headers={"Origin": ORIGIN})).status == 403
    headers = {"Origin": ORIGIN, "X-CSRF-Token": await harness.csrf_token(client)}
    for invalid in (
        {"timezone": "Unknown"},
        {"clock": "other"},
        {"week_start": "7"},
        {"week_start": "3"},  # a day Calendar does not offer
    ):
        result = await client.post(PATH, data=CHOICES | invalid, headers=headers)
        assert result.status == 422
        assert "Nothing was saved" in await result.text()
    with session_scope(harness.factory) as session:
        assert shared_prefs(session, harness.user.user_id) == SharedPrefs()


async def test_a_stored_week_start_outside_the_offered_days_is_kept(make_web: WebFactory) -> None:
    harness = await make_web()
    assert harness.user
    user_id = harness.user.user_id
    with session_scope(harness.factory) as session:
        set_pref(session, user_id, WEEK_START_KEY, "3")  # Wednesday, stored by an older client
    client = harness.client
    for path in ("/settings", "/calendar/settings?section=appearance"):
        tree = parse(await (await client.get(path)).text())
        assert tree.xpath('//select[@name="week_start"]/option/@value') == ["0", "1", "3", "6"]
        assert tree.xpath('//select[@name="week_start"]/option[@selected]/@value') == ["3"], path
    headers = {"Origin": ORIGIN, "X-CSRF-Token": await harness.csrf_token(client)}
    # Changing only the clock keeps Wednesday; so does saving Calendar's week section as shown.
    changed = CHOICES | {"week_start": "3"}
    result = await client.post(PATH, data=changed, headers=headers, allow_redirects=False)
    assert result.status == 303
    week = {"section": "appearance", "week_start": "3"}
    result = await client.post(
        "/calendar/settings", data=week, headers=headers, allow_redirects=False
    )
    assert result.status == 303
    with session_scope(harness.factory) as session:
        assert shared_prefs(session, user_id) == SharedPrefs("Asia/Tokyo", "24", 3)
    # Another day that is neither offered nor stored is still refused, with nothing saved.
    result = await client.post(PATH, data=CHOICES | {"week_start": "4"}, headers=headers)
    assert result.status == 422
    with session_scope(harness.factory) as session:
        assert shared_prefs(session, user_id).week_start == 3
