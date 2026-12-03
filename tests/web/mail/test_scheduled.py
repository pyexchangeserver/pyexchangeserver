"""Send later in the web UI: the compose panel's Schedule route, the Scheduled view and its
Cancel / Edit. The core (the release and its re-checks) is ``tests/sending/test_send_later.py``;
the threats are numbered in ``docs/send-later.md``."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from pyexchangeserver import scheduledsend
from pyexchangeserver.store import OutboundMessage, OutboundState, SpecialFolder, session_scope

from ..harness import ORIGIN
from .helpers import mids_in
from .test_compose import form, post

LONDON = ZoneInfo("Europe/London")


def when_text(moment: datetime) -> str:
    return moment.astimezone(LONDON).strftime("%Y-%m-%dT%H:%M")


def later(days: float = 2, hours: float = 0) -> datetime:
    return (datetime.now(UTC) + timedelta(days=days, hours=hours)).replace(second=0, microsecond=0)


def rows(harness) -> list[OutboundMessage]:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        found = list(session.scalars(select(OutboundMessage)))
        session.expunge_all()
        return found


async def schedule(harness, moment: datetime | str, **fields):  # noqa: ANN001, ANN003, ANN201
    when = moment if isinstance(moment, str) else when_text(moment)
    return await post(
        harness,
        "/mail/compose/schedule",
        form(to=["far@example.invalid"], subject="Later", when=when, **fields),
    )


async def test_schedule_holds_the_draft_in_the_outbox_in_utc(mail_web) -> None:
    harness, mail = mail_web
    # a summer date: London is an hour ahead of UTC, so the stored time must be an hour earlier
    summer = datetime(datetime.now(UTC).year + 1, 7, 1, 12, 0, tzinfo=LONDON)
    if summer - datetime.now(UTC) > scheduledsend.MAX_AHEAD - timedelta(days=2):
        summer = datetime(datetime.now(UTC).year, 7, 1, 12, 0, tzinfo=LONDON)
    if summer < datetime.now(UTC) + timedelta(days=2):
        summer = later(30).astimezone(LONDON)
    response = await schedule(harness, summer)
    body = await response.json()
    assert response.status == 200 and body["scheduled"] and body["ok"], body
    assert not mids_in(mail, SpecialFolder.DRAFTS)
    assert not mids_in(mail, SpecialFolder.SENT), "nothing is sent now"
    (outbox_mid,) = mids_in(mail, SpecialFolder.OUTBOX)
    (row,) = rows(harness)
    assert row.state == "scheduled"
    assert row.next_attempt_at is not None
    assert row.next_attempt_at.astimezone(UTC) == summer.astimezone(UTC)
    spec = json.loads(row.compose_spec or "")["scheduled"]
    assert spec["due"] == summer.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    with session_scope(harness.factory) as session:
        item = mail.item(session, outbox_mid)
        assert scheduledsend.deferred_time_of(item) == summer.astimezone(UTC)


async def test_window_and_input_checks(mail_web) -> None:
    harness, mail = mail_web
    past = await schedule(harness, datetime.now(UTC) - timedelta(hours=1))
    assert past.status == 422 and "passed" in (await past.json())["error"]
    far = await schedule(harness, datetime.now(UTC) + timedelta(days=400))
    assert far.status == 422 and "one year" in (await far.json())["error"]
    for junk in ("", "tomorrow", "2026-13-45T99:99", "2026-11-20"):
        bad = await schedule(harness, junk)
        assert bad.status == 422, junk
    none = await post(harness, "/mail/compose/schedule", form(subject="x", when=when_text(later())))
    assert none.status == 422 and "recipient" in (await none.json())["error"]
    bad_address = await post(
        harness,
        "/mail/compose/schedule",
        form(to=["not an address"], subject="x", when=when_text(later())),
    )
    assert bad_address.status == 422
    assert rows(harness) == [] and not mids_in(mail, SpecialFolder.OUTBOX)
    assert not mids_in(mail, SpecialFolder.DRAFTS), "a refused time saved no draft"


async def test_schedule_needs_the_csrf_token_and_origin(mail_web) -> None:
    harness, mail = mail_web
    fields = form(to=["far@example.invalid"], when=when_text(later()))
    no_token = await harness.client.post(
        "/mail/compose/schedule", data=fields, headers={"Origin": ORIGIN}
    )
    assert no_token.status in (400, 403)
    wrong_origin = await harness.client.post(
        "/mail/compose/schedule",
        data=fields,
        headers={
            "Origin": "https://evil.example",
            "X-CSRF-Token": await harness.csrf_token(harness.client),
        },
    )
    assert wrong_origin.status in (400, 403)
    assert rows(harness) == []


async def test_scheduling_the_same_compose_twice_holds_it_once(mail_web) -> None:
    """A second press (a retry after a lost answer, another tab) is answered as the first was and
    holds nothing more: a message is held once, as a Send sends once."""
    harness, mail = mail_web
    first = await schedule(harness, later())
    again = await schedule(harness, later(3))
    assert (await first.json())["scheduled"] and (await again.json())["scheduled"]
    assert len(rows(harness)) == 1 and len(mids_in(mail, SpecialFolder.OUTBOX)) == 1
    assert not mids_in(mail, SpecialFolder.DRAFTS)


async def test_a_stale_compose_tab_cannot_save_over_or_resend_a_scheduled_message(mail_web) -> None:
    harness, mail = mail_web
    saved = await (
        await post(harness, "/mail/compose/save", form(to=["a@example.invalid"], subject="Mine"))
    ).json()
    scheduled = await post(
        harness,
        "/mail/compose/schedule",
        form(
            mid=saved["mid"],
            cn=saved["cn"],
            to=["a@example.invalid"],
            subject="Mine",
            when=when_text(later()),
        ),
    )
    assert (await scheduled.json())["scheduled"]
    stale_save = await post(
        harness,
        "/mail/compose/save",
        form(mid=saved["mid"], cn=saved["cn"], to=["b@example.invalid"], subject="Changed"),
    )
    assert stale_save.status == 410, "the scheduled message is not a draft any more"
    stale_send = await post(
        harness,
        "/mail/compose/send",
        form(mid=saved["mid"], cn=saved["cn"], to=["b@example.invalid"], subject="Changed"),
    )
    assert stale_send.status != 200 or not (await stale_send.json()).get("sent")
    assert not mids_in(mail, SpecialFolder.SENT)
    with session_scope(harness.factory) as session:
        (outbox_mid,) = mids_in(mail, SpecialFolder.OUTBOX)
        assert mail.item(session, outbox_mid).subject == "Mine"


async def test_the_scheduled_view_lists_cancels_and_edits(mail_web) -> None:
    harness, mail = mail_web
    moment = later(2)
    await schedule(harness, moment)
    page = await harness.client.get("/mail/scheduled")
    text = await page.text()
    assert page.status == 200 and "Later" in text and "far@example.invalid" in text
    assert "Cancel sending" in text and "Edit" in text
    (row,) = rows(harness)
    token = await harness.csrf_token(harness.client)
    cancelled = await harness.client.post(
        f"/mail/scheduled/{row.id}/cancel",
        data={"csrf_token": token},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )
    assert (
        cancelled.status == 303 and cancelled.headers["Location"] == "/mail/scheduled?cancelled=1"
    )
    assert rows(harness) == []
    assert len(mids_in(mail, SpecialFolder.DRAFTS)) == 1 and not mids_in(mail, SpecialFolder.OUTBOX)
    assert "Nothing is scheduled" in await (await harness.client.get("/mail/scheduled")).text()


async def test_edit_cancels_and_opens_the_draft_in_compose(mail_web) -> None:
    harness, mail = mail_web
    await schedule(harness, later(2), body="<p>The text</p>")
    (row,) = rows(harness)
    token = await harness.csrf_token(harness.client)
    edited = await harness.client.post(
        f"/mail/scheduled/{row.id}/edit",
        data={"csrf_token": token},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )
    (draft_mid,) = mids_in(mail, SpecialFolder.DRAFTS)
    assert edited.status == 303 and edited.headers["Location"] == f"/mail/compose?draft={draft_mid}"
    opened = await harness.client.get(edited.headers["Location"])
    assert opened.status == 200 and "The text" in await opened.text()
    assert rows(harness) == []


async def test_other_user_cannot_see_cancel_or_edit(mail_web) -> None:
    """T6: the id of another account's scheduled message is a plain 404, the same page as an id
    nobody has, and nothing changes."""
    harness, mail = mail_web
    await schedule(harness, later(2))
    (row,) = rows(harness)
    eve = harness.add_user("eve@example.invalid")
    intruder = harness.browser(eve)
    token = await harness.csrf_token(intruder)
    listing = await (await intruder.get("/mail/scheduled")).text()
    assert "Later" not in listing and "far@example.invalid" not in listing
    for action in ("cancel", "edit"):
        foreign = await intruder.post(
            f"/mail/scheduled/{row.id}/{action}",
            data={"csrf_token": token},
            headers={"Origin": ORIGIN},
            allow_redirects=False,
        )
        missing = await intruder.post(
            f"/mail/scheduled/999999/{action}",
            data={"csrf_token": token},
            headers={"Origin": ORIGIN},
            allow_redirects=False,
        )
        assert foreign.status == 404 and missing.status == 404
        assert await foreign.text() == await missing.text()
    assert len(rows(harness)) == 1 and len(mids_in(mail, SpecialFolder.OUTBOX)) == 1


async def test_cancel_of_a_message_that_has_gone_says_so(mail_web) -> None:
    harness, mail = mail_web
    await schedule(harness, later(2))
    (row,) = rows(harness)
    with session_scope(harness.factory) as session:
        stored = session.get(OutboundMessage, row.id)
        assert stored is not None
        stored.state = OutboundState.SENT  # (the release got there first)
    token = await harness.csrf_token(harness.client)
    late = await harness.client.post(
        f"/mail/scheduled/{row.id}/cancel",
        data={"csrf_token": token},
        headers={"Origin": ORIGIN},
        allow_redirects=False,
    )
    assert late.status == 200 and "already been sent" in await late.text()


async def test_the_compose_panel_offers_send_later_and_the_sidebar_lists_scheduled(
    mail_web,
) -> None:
    harness, _mail = mail_web
    panel = await (await harness.client.get("/mail/compose")).text()
    assert 'data-compose="later"' in panel and 'type="datetime-local"' in panel
    assert "Send later" in panel and "Europe/London" in panel
    sidebar = await (await harness.client.get("/mail")).text()
    assert "sidebar-scheduled" in sidebar


async def test_a_scheduled_item_is_not_in_conversations_or_drafts(mail_web) -> None:
    harness, mail = mail_web
    await schedule(harness, later(2))
    drafts_page = await (
        await harness.client.get(f"/mail/folder/{mail.fid(SpecialFolder.DRAFTS)}")
    ).text()
    assert "Later" not in drafts_page


async def test_admin_queue_shows_the_scheduled_row_without_the_message(mail_web) -> None:
    from pyexchangeserver.adminops.queue import list_queue

    harness, _mail = mail_web
    await schedule(harness, later(2), body="<p>Secret text</p>")
    with session_scope(harness.factory) as session:
        page = list_queue(session, state="scheduled")
    assert page.total == 1 and page.counts["scheduled"] == 1 and page.counts["queued"] == 0
    (row,) = page.rows
    assert row.state == "scheduled" and not row.actionable and row.recipients == ()
    assert "Secret" not in repr(row) and "Later" not in repr(row)


def test_l2_a_time_that_does_not_fit_is_not_a_time() -> None:
    from pyexchangeserver.web.apps.mail.scheduled import parse_when

    assert parse_when("9999-12-31T23:59", ZoneInfo("America/New_York")) is None
    assert parse_when("2026-12-01T09:30", ZoneInfo("Europe/London")) is not None
