"""On the web: a meeting's iMIP messages are composed after the write.

The calendar's saves and deletes (``writes.create_event`` / ``update_event`` / ``delete_event``)
run in ``DbWork.write``'s transaction and, through the shared steps (``appointments``), used to
compose the iMIP message and store its copies inside it. Now the transaction records the send (a
``composing`` outbound row) and ``DbWork.write`` composes what the function left on the session
once it has committed, with the large-message slot waited for on the event loop and the composing
on the web's executor (``pendingsend.compose_sends``). The web's editor caps the notes it takes at
100 000 characters, but a meeting made by a phone or a Mac has notes of any size, and its delete or
its update from the web sends them again.

Each test says whether it fails on 2fee556.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time

import pytest
from sqlalchemy import select

from one_reading_scenarios import Env
from pyexchangeserver import meetings
from pyexchangeserver.store import (
    Item,
    OutboundMessage,
    SpecialFolder,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.calendar import routes as calendar_routes
from pyexchangeserver.web.apps.calendar.model import event_item
from sending.test_after_the_commit import Sink, ical_of, long_text, relay_pass
from write_lock_probe import lock_probe

from ..harness import WebFactory
from .imip import delivered, queued
from .support import (
    Account,
    CalendarWeb,
    add_user,
    calendar_web,
    default_fid,
    event_form,
    invite,
    save,
    timed,
)

NOW = datetime(2026, 10, 20, 11, 25, tzinfo=UTC)
#: A meeting is "over" by the real clock (``meetings.meeting_has_ended``): these are far ahead.
DAY = "2031-03-04"
CAROL = "carol@example.invalid"
BOB = "bob@example.invalid"
#: Notes of this many characters: the editor takes 100 000 at most; the message made of them is
#: twice that, far over the 64 KiB these tests lower the probe's threshold to.
NOTES = 95_000


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_routes, "utc_now", lambda: NOW)
    monkeypatch.setattr(meetings, "_now", lambda: NOW)


async def start(make_web: WebFactory) -> CalendarWeb:
    web = await calendar_web(make_web)
    add_user(web.harness.factory, BOB, "Bob")
    return web


def meeting_form(
    web: CalendarWeb, *, notes: str = "", title: str = "Planning"
) -> list[tuple[str, str]]:
    with session_scope(web.harness.factory) as session:
        fid = default_fid(session, web.account)
    base = event_form(fid, title=title, start_date=DAY, end_date=DAY, date=DAY, notes=notes)
    return [*base.items(), ("invitee", f"Bob <{BOB}>"), ("invitee", CAROL)]


async def create(web: CalendarWeb, *, notes: str = "") -> int:
    response = await web.post(
        "/calendar/event/new", [*meeting_form(web, notes=notes), ("send_update", "1")]
    )
    assert response.status == 303, await response.text()
    return int(response.headers["Location"].split("event=")[1].split("&")[0].split(":")[0])


def _change_number(web: CalendarWeb, mid: int) -> int:
    with session_scope(web.harness.factory) as session:
        item = event_item(session, web.account.mailbox_id, mid)
        assert item is not None
        return item.change_number


def composing(web: CalendarWeb) -> list[str]:
    with session_scope(web.harness.factory) as session:
        return [
            row.state
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
            if str(row.state) == "composing"
        ]


async def test_a_new_meeting_is_composed_after_the_write_and_before_the_page_answers(
    make_web: WebFactory,
) -> None:
    """Saving a meeting with notes of 95 000 characters: no message is composed, parsed or
    serialized while the write transaction is open, and when the page has answered Bob has the
    REQUEST in his Inbox and Carol's is queued for the relay. (Fails on 2fee556: the message was
    made, read and stored inside the transaction.)"""
    web = await start(make_web)
    with lock_probe(threshold=64 * 1024) as probe:
        await create(web, notes=long_text(NOTES))
    probe.assert_nothing_inside_lock()
    assert [op for op in probe.serializations() if not op.in_write_transaction]
    (request,) = delivered(web.harness.factory, _bob(web))
    assert request.method == "REQUEST"
    (to_carol,) = queued(web.harness.factory)
    assert to_carol.to == [CAROL] and composing(web) == []


async def test_deleting_a_meeting_composes_its_cancel_after_the_write(
    make_web: WebFactory,
) -> None:
    """The delete of a meeting with big notes (made by a phone: the editor takes 100 000, a phone
    any size): the CANCEL is composed after the transaction that cancelled the meeting and moved it
    to Deleted Items, from the item as it was cancelled. (Fails on 2fee556: composed inside.)"""
    web = await start(make_web)
    mid = await create(web, notes=long_text(NOTES))
    change = _change_number(web, mid)
    with lock_probe(threshold=64 * 1024) as probe:
        response = await web.post(
            f"/calendar/event/{mid}/delete",
            {"change_number": str(change), "scope": "all", "send_update": "1"},
        )
        assert response.status in (200, 303), await response.text()
    probe.assert_nothing_inside_lock()
    assert _queued_methods(web) == ["REQUEST", "CANCEL"]
    assert composing(web) == []


def _queued_methods(web: CalendarWeb) -> list[str]:
    """The METHOD of each message queued for the outside world, oldest first."""
    with session_scope(web.harness.factory) as session:
        return [
            ical_of(bytes(row.mime_blob))["METHOD"]
            for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id))
        ]


async def test_an_update_composes_its_request_after_the_write_under_its_own_sequence(
    make_web: WebFactory,
) -> None:
    """Saving a change to a meeting with notes of 95 000 characters and telling the invitees: the
    REQUEST of the change is composed after the write, from the meeting as the write left it, under
    the SEQUENCE the write settled, and Bob has it by the time the page has answered. (Fails on
    2fee556: composed inside the transaction.)"""
    web = await start(make_web)
    mid = await create(web, notes=long_text(NOTES))
    change = _change_number(web, mid)
    fields = meeting_form(web, notes=long_text(NOTES), title="Planning, renamed")
    with lock_probe(threshold=64 * 1024) as probe:
        response = await web.post(
            f"/calendar/event/{mid}",
            [
                *[(k, v) for k, v in fields if k != "change_number"],
                ("change_number", str(change)),
                ("send_update", "1"),
            ],
        )
        assert response.status == 303, await response.text()
    probe.assert_nothing_inside_lock()
    assert [(m.method, m.sequence) for m in delivered(web.harness.factory, _bob(web))] == [
        ("REQUEST", 0),
        ("REQUEST", 1),
    ]
    assert _queued_methods(web) == ["REQUEST", "REQUEST"] and composing(web) == []


async def test_asking_first_and_being_told_no_leaves_no_row_behind(make_web: WebFactory) -> None:
    """An edit that would mail the invitees asks first: the write runs, finds that mail would go,
    rolls back, and answers with the question. The messages it recorded went with the rollback: no
    ``composing`` row is left, nothing is queued, Bob has nothing new. (Passes on 2fee556.)"""
    web = await start(make_web)
    mid = await create(web, notes="short")
    before = len(queued(web.harness.factory))
    change = _change_number(web, mid)
    fields = meeting_form(web, notes="short and changed", title="Planning, renamed")
    asked = await web.post(
        f"/calendar/event/{mid}",
        [*[(k, v) for k, v in fields if k != "change_number"], ("change_number", str(change))],
        htmx=True,
    )
    assert asked.status == 200 and "Send update to" in await asked.text()
    assert composing(web) == [] and len(queued(web.harness.factory)) == before


async def test_a_message_the_web_could_not_compose_is_left_to_the_relay_and_the_page_still_answers(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step that composes after the write fails (a stand-in for a stopped server or a bug):
    the meeting is saved, the page answers as ever, the row waits ``composing`` and the relay's
    next pass composes it once. (Fails on 2fee556: the message is made inside the write, and
    nothing is recorded.)"""

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("the composing step failed (a test)")

    monkeypatch.setattr("pyexchangeserver.web.core.dbwork.compose_sends", refuse)
    web = await start(make_web)
    await create(web, notes="short")
    assert composing(web) == ["composing"]
    assert delivered(web.harness.factory, _bob(web)) == []

    env = Env(web.harness.factory, web.harness.read_factory, None, [])
    sink = Sink()
    await asyncio.wait_for(relay_pass(env, sink), 60)
    assert composing(web) == []
    assert [m.method for m in delivered(web.harness.factory, _bob(web))] == ["REQUEST"]
    assert [(to) for _f, to, _d in sink.sent] == [[CAROL]]


async def test_an_answer_to_an_invitation_with_a_large_place_is_composed_after_the_write(
    make_web: WebFactory,
) -> None:
    """Bob invites the signed-in user to a meeting whose place is 95 000 characters (a phone, a Mac
    or an inbound message stores any length; the REPLY says it). The user accepts from the browser
    with no comment: the answer's transaction records the REPLY (the title and the place, read
    there: the invitation leaves the Inbox in it) and the write composes it once it has committed.
    Nothing is composed or parsed under the lock, and Bob has the REPLY by the time the page has
    answered. (Fails on 2fee556: composed inside the write.)"""
    web = await calendar_web(make_web)
    bob = add_user(web.harness.factory, BOB, "Bob")
    with session_scope(web.harness.factory) as session:
        bob_fid = default_fid(session, bob)
    made = save(
        web.harness.factory,
        bob,
        timed(
            "Planning",
            date(2031, 3, 4),
            time(9),
            time(10),
            fid=bob_fid,
            location=long_text(NOTES).replace("\n", " "),
        ),
    )
    invite(web.harness.factory, bob, made.mid, web.account)
    with session_scope(web.harness.factory) as session:
        inbox = folder_by_role(session, web.account.mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        request = session.scalar(
            select(Item).where(
                Item.folder_id == inbox.id, Item.message_class.startswith("IPM.Schedule.Meeting")
            )
        )
        assert request is not None
        request_mid = request.mid
    with lock_probe(threshold=64 * 1024) as probe:
        response = await web.post(
            f"/calendar/invitations/{request_mid}/answer", {"response": "accept", "send_reply": "1"}
        )
        assert response.status == 303, await response.text()
    probe.assert_nothing_inside_lock()
    assert [op for op in probe.serializations() if not op.in_write_transaction]
    (reply,) = [m for m in delivered(web.harness.factory, bob) if m.method == "REPLY"]
    assert "PARTSTAT=ACCEPTED" in reply.line("ATTENDEE")
    assert composing(web) == []


def _bob(web: CalendarWeb) -> Account:
    with session_scope(web.harness.factory) as session:
        user = user_by_address(session, BOB)
        assert user is not None and user.mailbox is not None
        return Account(user.id, user.mailbox.id, user.primary_address)
