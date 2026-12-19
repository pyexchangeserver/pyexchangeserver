"""The settings sheet (Auto-Reply, Viewing, Composing) through its forms."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from lxml import html as lxml_html
from sqlalchemy import select

from pyexchangeserver.store import OofSettings, OofState, SpecialFolder, session_scope
from pyexchangeserver.web.apps.mail import model
from pyexchangeserver.web.core.static import STATIC_ROOT

from ..harness import ORIGIN
from ..helpers import alerts_in_forms, assert_clean_markup

LOCAL = "%Y-%m-%dT%H:%M"


async def post(harness, path, data=None):  # noqa: ANN001, ANN201
    token = await harness.csrf_token(harness.client)
    return await harness.client.post(
        path,
        data=data or {},
        headers={"Origin": ORIGIN, "X-CSRF-Token": token},
        allow_redirects=False,
    )


def find_row(harness) -> OofSettings | None:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        found = session.scalar(
            select(OofSettings).where(OofSettings.user_id == harness.user.user_id)
        )
        if found is not None:
            session.expunge(found)
        return found


def row(harness) -> OofSettings:  # noqa: ANN001
    found = find_row(harness)
    assert found is not None, "the user has no Auto-Reply row"
    return found


def future(days: float) -> str:
    return (datetime.now(UTC) + timedelta(days=days)).strftime(LOCAL)


async def test_the_gear_menu_opens_settings_and_the_sheet_has_its_three_sections(mail_web) -> None:
    harness, _mail = mail_web
    page = await harness.client.get("/mail")
    tree = lxml_html.fromstring(await page.text())
    labels = [
        t.strip() for t in tree.xpath('//*[contains(@class, "sidebar-gear")]//li//span/text()')
    ]
    assert labels == ["Refresh", "Settings", "Empty Trash", "Empty Junk"]
    assert tree.xpath('//a[@href="/mail/settings"]')
    # the gear is at the sidebar's right edge: its list is right-aligned (opens inward), and no
    # sidebar rule turns that back into a left-aligned list, which the sidebar's edge clips
    assert tree.xpath('//*[contains(@class, "sidebar-gear")]/ul[contains(@class, "menu-list-end")]')
    css = (STATIC_ROOT / "css" / "mail.css").read_text(encoding="utf-8")
    gear_rules = [line for line in css.splitlines() if ".sidebar-gear .menu-list" in line]
    assert not [
        rule
        for rule in gear_rules
        if re.search(r"(^|[\s{;])(left|right|inset)\s*:", rule.split("{", 1)[-1])
    ]
    for path, title in (
        ("/mail/settings", "Auto-Reply"),
        ("/mail/settings/viewing", "Viewing"),
        ("/mail/settings/composing", "Composing"),
    ):
        response = await harness.client.get(path)
        text = await response.text()
        assert response.status == 200 and 'class="sheet"' in text and 'id="mail-list"' in text
        assert_clean_markup(text)
        sheet = lxml_html.fromstring(text)
        assert sheet.xpath('//h2[@id="sheet-title"]/text()') == [title]
        assert sheet.xpath('//a[contains(@class, "sheet-close")]/@href') == ["/mail"]
        assert [s.strip() for s in sheet.xpath('//a[contains(@class,"sheet-section")]/text()')] == [
            "Auto-Reply",
            "Viewing",
            "Composing",
            "Rules",
        ]
    assert (await harness.client.get("/mail/settings/nonsense")).status == 404


async def test_auto_reply_on_with_no_dates_is_enabled_and_off_is_disabled(mail_web) -> None:
    harness, _mail = mail_web
    saved = await post(
        harness,
        "/mail/settings/auto-reply",
        {
            "enabled": "1",
            "internal": "Back Monday.\nSee you.",
            "external": "Away.",
            "audience": "known",
        },
    )
    assert saved.status == 303 and saved.headers["Location"] == "/mail/settings/auto-reply?saved=1"
    stored = row(harness)
    assert stored.state == OofState.ENABLED and stored.start_utc is None
    assert stored.internal_body_type == stored.external_body_type == "HTML"
    assert stored.internal_reply == "Back Monday.<br>\r\nSee you."
    assert stored.external_audience == "known" and stored.internal_enabled is True
    assert stored.activation_id == 1, "a first enable starts a reply-once cycle"
    page = lxml_html.fromstring(await (await harness.client.get("/mail/settings?saved=1")).text())
    assert page.xpath('//textarea[@name="internal"]/text()') == ["Back Monday.\nSee you."]
    assert page.xpath('//input[@name="enabled"]/@checked') != []
    assert "".join(page.xpath('//p[@class="settings-status"]/text()')) == "Your auto-reply is on."
    again = await post(
        harness,
        "/mail/settings/auto-reply",
        {"enabled": "1", "internal": "Edited", "audience": "all"},
    )
    assert again.status == 303 and row(harness).activation_id == 1, (
        "an edit while on does not restart it"
    )
    await post(harness, "/mail/settings/auto-reply", {"internal": "Edited", "audience": "all"})
    assert row(harness).state == OofState.DISABLED
    await post(harness, "/mail/settings/auto-reply", {"enabled": "1", "audience": "all"})
    assert row(harness).activation_id == 2, "turned off then on: a fresh cycle"


async def test_a_schedule_needs_both_dates_end_after_start_and_in_the_future(mail_web) -> None:
    harness, _mail = mail_web
    ok = await post(
        harness,
        "/mail/settings/auto-reply",
        {
            "enabled": "1",
            "start": future(-1),
            "end": future(2),
            "internal": "Away",
            "audience": "all",
        },
    )
    assert ok.status == 303
    stored = row(harness)
    assert stored.state == OofState.SCHEDULED
    assert (
        stored.start_utc is not None
        and stored.end_utc is not None
        and stored.end_utc > stored.start_utc
    )
    cases = (
        ({"start": future(1)}, "both a start and an end"),
        ({"start": future(2), "end": future(1)}, "end must be after"),
        ({"start": future(-3), "end": future(-2)}, "end must be in the future"),
        ({"start": "junk", "end": future(1)}, "not valid"),
    )
    for fields, reason in cases:
        response = await post(
            harness, "/mail/settings/auto-reply", {"enabled": "1", "audience": "all", **fields}
        )
        text = await response.text()
        assert response.status == 422 and reason in text, (fields, text[:200])
        assert 'class="sheet"' in text
        # the refusal sits in the form whose values it shows: Escape keeps the sheet open
        assert alerts_in_forms(text) == [True]
    assert row(harness).state == OofState.SCHEDULED, "a refused form changes nothing"
    bad_audience = await post(
        harness, "/mail/settings/auto-reply", {"enabled": "1", "audience": "everyone"}
    )
    assert bad_audience.status == 422


async def test_the_status_line_says_active_scheduled_or_inactive(mail_web) -> None:
    harness, _mail = mail_web

    async def status() -> str:
        tree = lxml_html.fromstring(await (await harness.client.get("/mail/settings")).text())
        return "".join(tree.xpath('//p[@class="settings-status"]/text()'))

    assert "currently inactive" in await status()
    await post(
        harness,
        "/mail/settings/auto-reply",
        {"enabled": "1", "start": future(1), "end": future(2), "audience": "all"},
    )
    assert "starts" in await status()
    await post(
        harness,
        "/mail/settings/auto-reply",
        {"enabled": "1", "start": future(-1), "end": future(1), "audience": "all"},
    )
    assert "on until" in await status()
    await post(harness, "/mail/settings/auto-reply", {"audience": "all"})
    assert "currently inactive" in await status()


async def test_viewing_preferences_drive_the_reader_and_the_list(mail_web) -> None:
    harness, mail = mail_web
    saved = await post(harness, "/mail/settings/viewing", {"mark_read": "2s", "remote_all": "1"})
    assert saved.status == 303
    with session_scope(harness.factory) as session:
        prefs = model.mail_prefs(session, harness.user.user_id)
    assert (prefs.mark_read, prefs.threads, prefs.remote_all) == ("2s", False, True)
    mid = mail.deliver(
        subject="Tracked",
        html='<p>Hi</p><img src="https://track.example/p.gif">',
        sender="Bob <bob@example.net>",
    )
    inbox = mail.fid(SpecialFolder.INBOX)
    reader = await (await harness.client.get(f"/mail/folder/{inbox}/message/{mid}")).text()
    assert 'data-mark-delay="2000"' in reader, "the reader marks read after 2 seconds"
    assert "Remote content is blocked" not in reader, "remote content loads everywhere when on"
    body = await harness.client.get(f"/mail/message/{mid}/body")
    assert (
        "track.example" in await body.text() and "https:" in body.headers["Content-Security-Policy"]
    )
    bad = await post(harness, "/mail/settings/viewing", {"mark_read": "sometimes"})
    assert bad.status == 422
    await post(harness, "/mail/settings/viewing", {"mark_read": "off", "threads": "1"})
    with session_scope(harness.factory) as session:
        prefs = model.mail_prefs(session, harness.user.user_id)
    assert (prefs.mark_read, prefs.threads, prefs.remote_all) == ("off", True, False)


async def test_allowed_senders_are_listed_and_can_be_removed(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        subject="From Bob",
        html='<img src="https://t.example/p.gif">',
        sender="Bob <bob@example.net>",
    )
    mail.deliver(
        subject="From Carol",
        html='<img src="https://t.example/q.gif">',
        sender="Carol <carol@example.net>",
        message_id="<c@t.invalid>",
    )
    assert (await post(harness, f"/mail/message/{mid}/remote")).status == 204
    page = lxml_html.fromstring(await (await harness.client.get("/mail/settings/viewing")).text())
    listed = page.xpath('//li[@class="sender"]/span[@class="sender-address"]/text()')
    assert listed == ["bob@example.net"]
    row_form = page.xpath('//li[@class="sender"]/form[@action="/mail/settings/viewing/forget"]')
    assert len(row_form) == 1 and not row_form[0].xpath("ancestor::form")
    key = page.xpath('//li[@class="sender"]//input[@name="key"]/@value')[0]
    assert key == model.sender_pref_key("bob@example.net")
    for junk in ("mail.threads", "mail.rc.nothex", "mail.rc." + "z" * 32, ""):
        await post(harness, "/mail/settings/viewing/forget", {"key": junk})
    after_junk = lxml_html.fromstring(
        await (await harness.client.get("/mail/settings/viewing")).text()
    )
    assert after_junk.xpath('//li[@class="sender"]'), "only a sender key can be removed"
    removed = await post(harness, "/mail/settings/viewing/forget", {"key": key})
    assert removed.status == 303
    final = await (await harness.client.get("/mail/settings/viewing")).text()
    assert "bob@example.net" not in final and "None yet" in final


async def test_composing_preferences_are_saved_and_validated(mail_web) -> None:
    harness, _mail = mail_web
    saved = await post(
        harness, "/mail/settings/composing", {"signature_on": "1", "signature": "Alice\r\nWeb mail"}
    )
    assert saved.status == 303
    with session_scope(harness.factory) as session:
        prefs = model.mail_prefs(session, harness.user.user_id)
    assert (prefs.include_original, prefs.signature_on, prefs.signature) == (
        False,
        True,
        "Alice\nWeb mail",
    )
    page = lxml_html.fromstring(await (await harness.client.get("/mail/settings/composing")).text())
    assert page.xpath('//textarea[@name="signature"]/text()') == ["Alice\nWeb mail"]
    too_long = await post(
        harness, "/mail/settings/composing", {"signature": "x" * (model.SIGNATURE_MAX + 1)}
    )
    assert too_long.status == 422
    await post(harness, "/mail/settings/composing", {"include_original": "1"})
    with session_scope(harness.factory) as session:
        prefs = model.mail_prefs(session, harness.user.user_id)
    assert prefs.include_original is True and prefs.signature_on is False


async def test_settings_need_a_token_and_belong_to_the_signed_in_user(mail_web) -> None:
    harness, _mail = mail_web
    refused = await harness.client.post("/mail/settings/viewing", data={"mark_read": "off"})
    assert refused.status in (400, 403)
    other = harness.add_user("mallory@example.invalid")
    browser = harness.browser(other)
    token = await harness.csrf_token(browser)
    await browser.post(
        "/mail/settings/auto-reply",
        data={"enabled": "1", "internal": "Mallory's", "audience": "all"},
        headers={"Origin": ORIGIN, "X-CSRF-Token": token},
        allow_redirects=False,
    )
    assert find_row(harness) is None, "another user's settings never touch this user's row"


async def test_the_reply_the_web_writes_is_the_one_delivery_sends(mail_web) -> None:
    """What the form stores is what ``oof.maybe_oof_reply`` answers from: mail from outside gets
    one auto-reply (queued for the relay, never sent from the test), once."""
    import json

    from pyexchangeserver.store import OutboundMessage

    harness, mail = mail_web
    await post(
        harness,
        "/mail/settings/auto-reply",
        {
            "enabled": "1",
            "internal": "Inside reply",
            "external": "Away until Monday",
            "audience": "all",
        },
    )
    mail.deliver(
        subject="Anyone there?", sender="Carol <carol@remote.example>", message_id="<o1@t.invalid>"
    )
    mail.deliver(
        subject="And again?", sender="Carol <carol@remote.example>", message_id="<o2@t.invalid>"
    )
    with session_scope(harness.factory) as session:
        queued = session.scalars(select(OutboundMessage)).all()
        assert len(queued) == 1, "reply-once per sender and enable cycle"
        assert json.loads(queued[0].envelope_to) == ["carol@remote.example"]
        wire = bytes(queued[0].mime_blob)
        assert b"Auto-Submitted" in wire and b"Away until Monday" in wire


async def test_saving_the_form_does_not_flatten_a_reply_that_was_not_edited(mail_web) -> None:
    """Audit W12: a Mac-set HTML reply was shown as plain text and written back as plain text on
    every save of the form (even a change of dates), losing its links and formatting."""
    harness, _mail = mail_web
    html = '<p>Back <b>Monday</b>, see <a href="https://example.net/">the page</a>.</p>'
    with session_scope(harness.factory) as session:
        session.add(
            OofSettings(
                user_id=harness.user.user_id,
                state=OofState.ENABLED,
                internal_reply=html,
                internal_body_type="HTML",
                external_reply=html,
                external_body_type="HTML",
            )
        )
    shown = lxml_html.fromstring(await (await harness.client.get("/mail/settings")).text())
    internal = shown.xpath('//textarea[@name="internal"]/text()')[0]
    assert "Monday" in internal and "<" not in internal
    # the browser sends the textarea's lines with CRLF; nothing is edited but the dates
    await post(
        harness,
        "/mail/settings/auto-reply",
        {
            "enabled": "1",
            "internal": internal.replace("\n", "\r\n"),
            "external": html_to_plain(html),
            "audience": "all",
            "start": future(-1),
            "end": future(3),
        },
    )
    stored = row(harness)
    assert stored.state == OofState.SCHEDULED
    assert stored.internal_reply == html and stored.external_reply == html
    # an edited reply is written, as HTML, as before
    await post(
        harness,
        "/mail/settings/auto-reply",
        {
            "enabled": "1",
            "internal": "New text",
            "external": html_to_plain(html),
            "audience": "all",
        },
    )
    stored = row(harness)
    assert stored.internal_reply == "New text" and stored.internal_body_type == "HTML"
    assert stored.external_reply == html, "the other reply was not edited"


def html_to_plain(markup: str) -> str:
    from pyexchangeserver.web.apps.mail.settings_model import _plain

    return _plain(markup, "HTML")


async def test_a_reply_or_signature_holds_no_character_xml_cannot(mail_web) -> None:
    """Audit W7: the stored reply is read by the Mac as XML (GetUserOofSettings)."""
    harness, _mail = mail_web
    await post(
        harness,
        "/mail/settings/auto-reply",
        {"enabled": "1", "internal": "Ba\x01ck\x0b soon", "audience": "all"},
    )
    assert row(harness).internal_reply == "Back soon"
    await post(
        harness, "/mail/settings/composing", {"signature_on": "1", "signature": "Ada\x02\nLovelace"}
    )
    page = lxml_html.fromstring(await (await harness.client.get("/mail/settings/composing")).text())
    assert page.xpath('//textarea[@name="signature"]/text()') == ["Ada\nLovelace"]
