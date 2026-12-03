"""An open editor's check (F7): ``live.js`` shows "changed somewhere else" over an event editor or
the rename form only when ITS item changed, so the editors say what to ask
(``data-live-check``) and the server answers ``204`` still the version the form holds, else ``200``
with ``changed`` or ``gone`` (never a 4xx: the browser would log a console error for each; an item
that is not in this mailbox is ``gone``, byte for byte the answer for an id nobody has)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from email.message import EmailMessage

import pytest

from pyexchangeserver import meetings
from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Mailbox, current_watermark, session_scope
from pyexchangeserver.web.apps.calendar import routes as calendar_routes
from pyexchangeserver.web.apps.calendar.calendars import create_calendar
from pyexchangeserver.web.apps.calendar.model import calendars_of
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput

from ..harness import WebFactory
from ..helpers import assert_cross_mailbox_gone
from .support import (
    CalendarWeb,
    add_user,
    by_class,
    calendar_web,
    default_fid,
    event_form,
    save,
    stored,
    timed,
)

NOW = datetime(2026, 10, 20, 11, 25, tzinfo=UTC)
RETURN = "/calendar?view=week&date=2026-10-20"


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_routes, "utc_now", lambda: NOW)
    monkeypatch.setattr(meetings, "_now", lambda: NOW)


async def with_event(make_web: WebFactory) -> tuple[CalendarWeb, int, int]:
    """A signed-in calendar with one event: the web, the event's ``mid``, its calendar's ``fid``."""
    web = await calendar_web(make_web)
    with session_scope(web.harness.factory) as session:
        fid = default_fid(session, web.account)
    made = save(
        web.harness.factory,
        web.account,
        timed("Standup", date(2026, 10, 20), time(9), time(10), fid=fid),
    )
    return web, made.mid, fid


def held(web: CalendarWeb, mid: int) -> str:
    return stored(web.harness.factory, web.account, mid)["change_number"]


UNCHANGED = (204, "")
CHANGED = (200, "changed")
GONE = (200, "gone")


async def check(web: CalendarWeb, path: str) -> tuple[int, str]:
    """The check's status and body."""
    response = await web.get(path)
    return response.status, await response.text()


def deliver_mail(web: CalendarWeb) -> int:
    """An unrelated change: a new message in the Inbox. Returns its ``mid``."""
    message = EmailMessage()
    message["From"] = "bob@example.net"
    message["To"] = web.account.address
    message["Subject"] = "unrelated"
    message.set_content("hi")
    with session_scope(web.harness.factory) as session:
        mailbox = session.get(Mailbox, web.account.mailbox_id)
        assert mailbox is not None
        return deliver(session, mailbox, message.as_bytes()).mid


# -- what the editors carry ----------------------------------------------------------------------


async def test_the_event_editor_names_its_event_and_the_version_it_holds(
    make_web: WebFactory,
) -> None:
    web, mid, _fid = await with_event(make_web)
    page = await web.page(f"/calendar/event/{mid}/edit")
    (editor,) = by_class(page, "event-form")
    assert editor.get("data-live-editing") is not None
    assert editor.get("data-live-check") == f"/calendar/event/{mid}/check?cn={held(web, mid)}"
    # the page that opens it with ?edit=1 is the same editor
    opened = await web.page(f"/calendar?view=week&date=2026-10-20&event={mid}&edit=1")
    assert by_class(opened, "event-form")[0].get("data-live-check") == editor.get("data-live-check")


async def test_a_new_event_has_nothing_to_go_stale(make_web: WebFactory) -> None:
    web, _mid, _fid = await with_event(make_web)
    page = await web.page("/calendar/event/new?date=2026-10-20")
    (editor,) = by_class(page, "event-form")
    assert editor.get("data-live-editing") is not None
    assert editor.get("data-live-check") == "none"


async def test_the_sidebar_forms_say_what_they_edit(make_web: WebFactory) -> None:
    web, _mid, fid = await with_event(make_web)
    new = await web.page(f"{RETURN}&new_calendar=1")
    (form,) = by_class(new, "cal-inline-form")
    assert form.get("data-live-editing") is not None and form.get("data-live-check") == "none"
    rename = await web.page(f"{RETURN}&edit_calendar={fid}")
    (form,) = by_class(rename, "cal-inline-form")
    with session_scope(web.harness.factory) as session:
        (info,) = calendars_of(session, web.account.mailbox_id, web.account.user_id)
    assert info.change_number > 0
    assert form.get("data-live-check") == f"/calendar/calendars/{fid}/check?cn={info.change_number}"


async def test_the_check_url_of_a_series_occurrence_is_its_masters(make_web: WebFactory) -> None:
    web, _mid, fid = await with_event(make_web)
    series = save(
        web.harness.factory,
        web.account,
        timed(
            "Gym",
            date(2026, 10, 20),
            time(7),
            time(8),
            fid=fid,
            repeat=RepeatInput(kind="daily"),
        ),
    )
    page = await web.page(f"/calendar/event/{series.mid}/edit?occ=20261021T060000Z")
    (editor,) = by_class(page, "event-form")
    assert editor.get("data-live-check") == (
        f"/calendar/event/{series.mid}/check?cn={held(web, series.mid)}"
    )


# -- the event check -----------------------------------------------------------------------------


async def test_an_event_that_has_not_changed_is_a_204_whatever_else_changes(
    make_web: WebFactory,
) -> None:
    web, mid, fid = await with_event(make_web)
    path = f"/calendar/event/{mid}/check?cn={held(web, mid)}"
    assert await check(web, path) == UNCHANGED
    deliver_mail(web)  # the unrelated change of the audit: new mail
    other = save(  # another event of the same calendar
        web.harness.factory,
        web.account,
        timed("Lunch", date(2026, 10, 20), time(12), time(13), fid=fid),
    )
    assert other.mid != mid
    assert await check(web, path) == UNCHANGED


async def test_an_event_changed_elsewhere_is_changed(make_web: WebFactory) -> None:
    web, mid, fid = await with_event(make_web)
    before = held(web, mid)
    path = f"/calendar/event/{mid}/check?cn={before}"
    saved = await web.post(
        f"/calendar/event/{mid}", event_form(fid, title="Standup (moved)", change_number=before)
    )
    assert saved.status == 303, await saved.text()
    after = held(web, mid)
    assert after != before
    assert await check(web, path) == CHANGED  # the form still holds the old number
    assert await check(web, f"/calendar/event/{mid}/check?cn={after}") == UNCHANGED


async def test_a_deleted_event_is_gone(make_web: WebFactory) -> None:
    web, mid, _fid = await with_event(make_web)
    path = f"/calendar/event/{mid}/check?cn={held(web, mid)}"
    deleted = await web.post(
        f"/calendar/event/{mid}/delete",
        {"change_number": held(web, mid), "scope": "all", "occ": "", "view": "week"},
    )
    assert deleted.status == 303, await deleted.text()
    assert await check(web, path) == GONE  # it went to Deleted Items under a new id


async def test_a_check_without_a_usable_number_cannot_say_unchanged(make_web: WebFactory) -> None:
    web, mid, _fid = await with_event(make_web)
    for query in ("", "?cn=", "?cn=abc", "?cn=-1", "?cn=1.5", "?cn=" + "9" * 40):
        assert await check(web, f"/calendar/event/{mid}/check{query}") == CHANGED, query


async def test_the_check_answers_one_word_or_nothing_and_never_a_4xx(
    make_web: WebFactory,
) -> None:
    web, mid, _fid = await with_event(make_web)
    cn = held(web, mid)
    for path, status, body in (
        (f"/calendar/event/{mid}/check?cn={cn}", 204, ""),
        (f"/calendar/event/{mid}/check?cn=0", 200, "changed"),
        ("/calendar/event/999999/check?cn=1", 200, "gone"),
    ):
        response = await web.get(path)
        assert (response.status, await response.text()) == (status, body), path
        assert response.headers["Cache-Control"] == "no-store"
        if body:
            assert response.headers["Content-Type"].startswith("text/plain")


async def test_the_check_reads_and_writes_nothing(make_web: WebFactory) -> None:
    web, mid, fid = await with_event(make_web)

    def mark() -> tuple[int, str]:
        with session_scope(web.harness.factory) as session:
            watermark = current_watermark(session, web.account.mailbox_id)
        return watermark, held(web, mid)

    before = mark()
    for path in (
        f"/calendar/event/{mid}/check?cn={before[1]}",
        f"/calendar/event/{mid}/check?cn=0",
        f"/calendar/calendars/{fid}/check?cn=0",
        "/calendar/event/999999/check?cn=1",
    ):
        await web.get(path)
    assert mark() == before


@pytest.mark.parametrize("bad", ["new", "abc", "-1", "1" + "0" * 30])
async def test_a_check_for_an_id_that_is_no_number_is_a_404(make_web: WebFactory, bad: str) -> None:
    web, _mid, _fid = await with_event(make_web)
    # the route refuses it before any lookup (live.js reads that as "unknown": no bar)
    assert (await web.get(f"/calendar/event/{bad}/check?cn=1")).status == 404
    assert (await web.get(f"/calendar/calendars/{bad}/check?cn=1")).status == 404


async def test_a_mail_message_is_not_an_event(make_web: WebFactory) -> None:
    """The check looks in the mailbox's calendars only: the id of a message answers like no id."""
    web, _mid, _fid = await with_event(make_web)
    message_mid = deliver_mail(web)
    assert await check(web, f"/calendar/event/{message_mid}/check?cn=1") == GONE


async def test_another_mailboxs_event_and_calendar_answer_like_an_id_nobody_has(
    make_web: WebFactory,
) -> None:
    web, mid, _fid = await with_event(make_web)
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    # mids and fids count per mailbox: give Bob enough that his last one is one Alice has not got
    for n in range(10):
        with session_scope(web.harness.factory) as session:
            bobs_fid = default_fid(session, bob)
        made = save(
            web.harness.factory,
            bob,
            timed(f"Secret {n}", date(2026, 10, 20), time(9), time(10), fid=bobs_fid),
        )
    assert made.mid > mid
    for n in range(4):
        with session_scope(web.harness.factory) as session:
            calendar = create_calendar(session, bob.mailbox_id, bob.user_id, f"Bob {n}", "red")
            assert calendar.fid is not None
            foreign_calendar = calendar.fid
    cn = stored(web.harness.factory, bob, made.mid)["change_number"]
    # the right number, so that only the mailbox could make the difference
    await assert_cross_mailbox_gone(
        web.client,
        f"/calendar/event/{made.mid}/check?cn={cn}",
        "/calendar/event/999999/check?cn=" + cn,
    )
    with session_scope(web.harness.factory) as session:
        bob_folder_cn = next(
            c.change_number for c in calendars_of(session, bob.mailbox_id, bob.user_id)
        )
    await assert_cross_mailbox_gone(
        web.client,
        f"/calendar/calendars/{foreign_calendar}/check?cn={bob_folder_cn}",
        f"/calendar/calendars/999999/check?cn={bob_folder_cn}",
    )


async def test_a_visitor_without_a_session_gets_no_answer(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    for path in ("/calendar/event/1/check?cn=1", "/calendar/calendars/1/check?cn=1"):
        response = await harness.client.get(path, allow_redirects=False)
        assert response.status == 303 and response.headers["Location"].startswith("/signin")


# -- the calendar check --------------------------------------------------------------------------


async def test_a_calendar_check_follows_the_folder_not_its_events(make_web: WebFactory) -> None:
    web, _mid, _fid = await with_event(make_web)
    created = await web.post(
        "/calendar/calendars", {"name": "Work", "colour": "blue", "return_to": RETURN}
    )
    assert created.status == 303

    def work(fid: int | None = None) -> tuple[int, int]:
        """The calendar's ``fid`` and folder ``change_number`` (found by name, or by ``fid``)."""
        with session_scope(web.harness.factory) as session:
            info = next(
                c
                for c in calendars_of(session, web.account.mailbox_id, web.account.user_id)
                if (c.fid == fid if fid is not None else c.name == "Work")
            )
            return info.fid, info.change_number

    fid, cn = work()
    path = f"/calendar/calendars/{fid}/check?cn={cn}"
    assert await check(web, path) == UNCHANGED
    deliver_mail(web)
    save(
        web.harness.factory,
        web.account,
        timed("In Work", date(2026, 10, 20), time(14), time(15), fid=fid),
    )
    assert await check(web, path) == UNCHANGED  # events and mail do not move the folder
    renamed = await web.post(
        f"/calendar/calendars/{fid}", {"name": "Work stuff", "colour": "blue", "return_to": RETURN}
    )
    assert renamed.status == 303
    assert work(fid)[1] != cn
    assert await check(web, path) == CHANGED
    assert await check(web, f"/calendar/calendars/{fid}/check?cn={work(fid)[1]}") == UNCHANGED
    deleted = await web.post(f"/calendar/calendars/{fid}/delete", {"return_to": RETURN})
    assert deleted.status == 303, await deleted.text()
    assert await check(web, path) == GONE
