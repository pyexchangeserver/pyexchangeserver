"""Answering an invitation from the browser: Accept / Maybe / Decline, with or without a reply."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time

import pytest
from sqlalchemy import select

from pyexchangeserver import meetings
from pyexchangeserver.meetings import EXCEPTIONS_KEY
from pyexchangeserver.store import Item, SpecialFolder, move_item, session_scope
from pyexchangeserver.store.service import create_folder, folder_by_role
from pyexchangeserver.web.apps.calendar import routes as calendar_routes
from pyexchangeserver.web.apps.calendar.model import event_detail
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput
from pyexchangeserver.web.apps.calendar.writes import apply_changes

from ..harness import WebFactory
from .imip import delivered
from .support import (
    LONDON,
    Account,
    CalendarWeb,
    add_user,
    by_class,
    calendar_web,
    default_fid,
    event_form,
    invite,
    save,
    stored,
    texts,
    timed,
)

NOW = datetime(2026, 10, 20, 11, 25, tzinfo=UTC)
START = date(2031, 3, 4)
SECOND_WEEK = "20310311T090000Z"


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_routes, "utc_now", lambda: NOW)
    # "has this meeting already happened?" reads the clock of the meetings module
    monkeypatch.setattr(meetings, "_now", lambda: NOW)


class Invited:
    """The signed-in user was invited by Bob to "Planning" (9:00-10:00 London, 4 March 2031)."""

    def __init__(self, web: CalendarWeb, bob: Account, bobs_mid: int, request: int, copy: int):
        self.web, self.bob = web, bob
        #: Bob's own event, the id of the request in the user's Inbox, of their calendar copy
        self.bobs_mid, self.request, self.copy = bobs_mid, request, copy

    def mails_to_bob(self, method: str) -> list:
        return [m for m in delivered(self.web.harness.factory, self.bob) if m.method == method]

    def where_is(self, mid: int) -> str | None:
        with session_scope(self.web.harness.factory) as session:
            item = session.scalar(
                select(Item).where(Item.mailbox_id == self.web.account.mailbox_id, Item.mid == mid)
            )
            if item is None:
                return None
            return item.folder.special_role or item.folder.display_name

    def bobs_view_of_the_user(self) -> str:
        with session_scope(self.web.harness.factory) as session:
            detail = event_detail(
                session, self.bob.mailbox_id, self.bob.user_id, self.bobs_mid, "", LONDON
            )
            assert detail is not None
            return " ".join(i.answer for i in detail.invitees)


async def invited(
    make_web: WebFactory, *, weekly: bool = False, no_replies: bool = False
) -> Invited:
    web = await calendar_web(make_web)
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    with session_scope(web.harness.factory) as session:
        bob_fid = default_fid(session, bob)
    repeat = RepeatInput(kind="weekly") if weekly else None
    made = save(
        web.harness.factory,
        bob,
        timed("Planning", START, time(9), time(10), fid=bob_fid, repeat=repeat),
    )
    if no_replies:
        with session_scope(web.harness.factory) as session:
            item = session.scalar(
                select(Item).where(Item.mailbox_id == bob.mailbox_id, Item.mid == made.mid)
            )
            assert item is not None
            apply_changes(item, {"eas:Calendar:ResponseRequested": "0"})
    invite(web.harness.factory, bob, made.mid, web.account)
    with session_scope(web.harness.factory) as session:
        inbox = folder_by_role(session, web.account.mailbox_id, SpecialFolder.INBOX)
        assert inbox is not None
        request = session.scalar(
            select(Item).where(
                Item.folder_id == inbox.id, Item.message_class.startswith("IPM.Schedule.Meeting")
            )
        )
        copy = session.scalar(
            select(Item).where(
                Item.mailbox_id == web.account.mailbox_id, Item.message_class == "IPM.Appointment"
            )
        )
        assert request is not None and copy is not None
        return Invited(web, bob, made.mid, request.mid, copy.mid)


async def answer(who: Invited, mid: int, response: str, **fields: str):  # noqa: ANN201
    return await who.web.post(
        f"/calendar/invitations/{mid}/answer", {"response": response, **fields}
    )


async def test_accept_replies_to_the_organizer_and_the_copy_becomes_accepted(
    make_web: WebFactory,
) -> None:
    who = await invited(make_web)
    response = await answer(who, who.request, "accept", send_reply="1")
    assert response.status == 303 and response.headers["Location"] == "/calendar"
    assert (
        stored(who.web.harness.factory, who.web.account, who.copy)["eas:Calendar:ResponseType"]
        == "3"
    )
    assert who.where_is(who.request) == SpecialFolder.DELETED.value  # it left the Inbox
    (reply,) = who.mails_to_bob("REPLY")
    assert "PARTSTAT=ACCEPTED" in reply.line("ATTENDEE")
    assert who.bobs_view_of_the_user() == "Accepted"


async def test_an_htmx_answer_is_204_and_says_so_to_the_page(make_web: WebFactory) -> None:
    who = await invited(make_web)
    response = await who.web.post(
        f"/calendar/invitations/{who.request}/answer",
        {"response": "tentative", "send_reply": "1"},
        htmx=True,
    )
    assert response.status == 204 and response.headers["HX-Trigger"] == "invitation-answered"
    assert (
        stored(who.web.harness.factory, who.web.account, who.copy)["eas:Calendar:ResponseType"]
        == "2"
    )
    assert who.bobs_view_of_the_user() == "Maybe"


async def test_decline_without_a_reply_mails_nobody_and_removes_the_copy(
    make_web: WebFactory,
) -> None:
    who = await invited(make_web)
    response = await answer(who, who.request, "decline", send_reply="0")
    assert response.status == 303
    assert who.mails_to_bob("REPLY") == []
    assert who.where_is(who.copy) is None  # a decline takes it off the calendar
    assert who.where_is(who.request) == SpecialFolder.DELETED.value
    assert who.bobs_view_of_the_user() == "No reply"


async def test_a_comment_rides_the_reply(make_web: WebFactory) -> None:
    who = await invited(make_web)
    await answer(
        who, who.request, "tentative", send_reply="1", comment="Probably, if I can leave early"
    )
    (reply,) = who.mails_to_bob("REPLY")
    assert "PARTSTAT=TENTATIVE" in reply.line("ATTENDEE")
    assert reply.line("COMMENT") == "COMMENT:Probably\\, if I can leave early"


async def test_an_organizer_who_asked_for_no_replies_is_not_mailed(make_web: WebFactory) -> None:
    who = await invited(make_web, no_replies=True)
    await answer(who, who.request, "accept", send_reply="1")
    assert who.mails_to_bob("REPLY") == []
    # the answer itself is still given
    assert (
        stored(who.web.harness.factory, who.web.account, who.copy)["eas:Calendar:ResponseType"]
        == "3"
    )
    assert who.where_is(who.request) == SpecialFolder.DELETED.value


async def test_the_calendar_copy_can_be_answered_and_retires_the_waiting_request(
    make_web: WebFactory,
) -> None:
    who = await invited(make_web)
    page = await who.web.page(f"/calendar/event/{who.copy}")
    assert "Your answer: No answer yet" in " ".join(page.text_content().split())
    (form,) = page.xpath("//aside[@id='cal-aside']//form[contains(@class,'cal-answer-form')]")
    assert form.get("action") == f"/calendar/invitations/{who.copy}/answer"
    response = await answer(who, who.copy, "accept", send_reply="1")
    assert response.status == 303
    assert who.where_is(who.request) == SpecialFolder.DELETED.value
    (reply,) = who.mails_to_bob("REPLY")
    assert "PARTSTAT=ACCEPTED" in reply.line("ATTENDEE")
    after = await who.web.page(f"/calendar/event/{who.copy}")
    assert "Your answer: Accepted" in " ".join(after.text_content().split())


async def test_the_invitations_popover_has_the_answer_buttons(make_web: WebFactory) -> None:
    who = await invited(make_web)
    page = await who.web.page("/calendar?view=week&date=2031-03-04")
    (item,) = by_class(page, "cal-invitation")
    assert item.get("data-invitation") == str(who.request)
    buttons = item.xpath(".//button[@name='response']")
    assert [(b.get("value"), b.text_content()) for b in buttons] == [
        ("accept", "Accept"),
        ("tentative", "Maybe"),
        ("decline", "Decline"),
    ]
    assert item.xpath(".//select[@name='send_reply']/option/@value") == ["1", "0"]
    assert texts(page, "cal-badge") == ["1"]


async def test_one_occurrence_of_a_repeating_meeting_is_answered_alone(
    make_web: WebFactory,
) -> None:
    who = await invited(make_web, weekly=True)
    page = await who.web.page(f"/calendar/event/{who.copy}?occ={SECOND_WEEK}")
    (form,) = page.xpath("//aside[@id='cal-aside']//form[contains(@class,'cal-answer-form')]")
    assert form.xpath(".//select[@name='scope']/option/@value") == ["this", "all"]
    response = await answer(who, who.copy, "accept", send_reply="1", scope="this", occ=SECOND_WEEK)
    assert response.status == 303
    bag = stored(who.web.harness.factory, who.web.account, who.copy)
    assert json.loads(bag[EXCEPTIONS_KEY])[SECOND_WEEK]["ResponseType"] == "3"
    assert bag["eas:Calendar:ResponseType"] != "3"  # the series' own answer stands
    (reply,) = who.mails_to_bob("REPLY")
    assert reply.line("RECURRENCE-ID").endswith("20310311T090000")
    assert who.where_is(who.request) == SpecialFolder.INBOX.value  # the series is still asked


@pytest.mark.parametrize(
    "occ",
    ["20310311TXXXXXXZ", "20310312T090000Z", "20310311T090001Z", "00000000T000000Z"],
    ids=["garbage", "a-day-the-series-does-not-have", "a-second-off", "no-such-date"],
)
async def test_a_made_up_occurrence_is_refused_and_nothing_is_stored_or_mailed(
    make_web: WebFactory, occ: str
) -> None:
    """The key would be stored as an exception, mailed to the organizer as a RECURRENCE-ID and
    served to the iPhone as an InstanceId."""
    who = await invited(make_web, weekly=True)
    before = stored(who.web.harness.factory, who.web.account, who.copy)
    response = await answer(who, who.copy, "accept", send_reply="1", scope="this", occ=occ)
    assert response.status == 404
    after = stored(who.web.harness.factory, who.web.account, who.copy)
    assert after.get(EXCEPTIONS_KEY) == before.get(EXCEPTIONS_KEY)
    assert after["change_number"] == before["change_number"]
    assert who.mails_to_bob("REPLY") == []


async def test_editing_or_deleting_a_made_up_occurrence_is_refused_too(
    make_web: WebFactory,
) -> None:
    web = await calendar_web(make_web)
    fid = default_fid_of(web)
    made = save(
        web.harness.factory,
        web.account,
        timed("Weekly", START, time(9), time(10), fid=fid, repeat=RepeatInput(kind="weekly")),
    )
    before = stored(web.harness.factory, web.account, made.mid)
    for occ in ("20310311TXXXXXXZ", "20310312T090000Z"):
        deleted = await web.post(
            f"/calendar/event/{made.mid}/delete",
            {"change_number": before["change_number"], "scope": "this", "occ": occ},
        )
        assert deleted.status == 404
        edited = await web.post(
            f"/calendar/event/{made.mid}",
            event_form(
                fid,
                title="Renamed",
                scope="this",
                occ=occ,
                change_number=before["change_number"],
                start_date="2031-03-04",
                end_date="2031-03-04",
                repeat="weekly",
            ),
        )
        assert edited.status == 404
    after = stored(web.harness.factory, web.account, made.mid)
    assert (after.get(EXCEPTIONS_KEY), after["change_number"]) == (
        before.get(EXCEPTIONS_KEY),
        before["change_number"],
    )


def default_fid_of(web: CalendarWeb) -> int:
    with session_scope(web.harness.factory) as session:
        return default_fid(session, web.account)


def file_the_request_in(
    who: Invited, *, role: SpecialFolder | None, name: str = "Meetings"
) -> None:
    """Move the request out of the Inbox: into the folder of a role, or one of the user's own."""
    with session_scope(who.web.harness.factory) as session:
        mailbox_id = who.web.account.mailbox_id
        request = session.scalar(
            select(Item).where(Item.mailbox_id == mailbox_id, Item.mid == who.request)
        )
        assert request is not None
        if role is not None:
            folder = folder_by_role(session, mailbox_id, role)
        else:
            root = folder_by_role(session, mailbox_id, SpecialFolder.ROOT)
            assert root is not None
            folder = create_folder(
                session, mailbox_id=mailbox_id, parent_fid=root.fid, display_name=name
            )
        assert folder is not None
        move_item(session, request, folder)


async def test_a_request_a_rule_filed_in_a_folder_of_its_own_can_be_answered(
    make_web: WebFactory,
) -> None:
    """EAS MeetingResponse takes the request from whatever folder the client names; Mail's bar
    offers the answer wherever the request is read."""
    who = await invited(make_web)
    file_the_request_in(who, role=None)
    response = await answer(who, who.request, "accept", send_reply="1")
    assert response.status == 303
    assert who.where_is(who.request) == SpecialFolder.DELETED.value  # retired as ever
    assert len(who.mails_to_bob("REPLY")) == 1
    assert (
        stored(who.web.harness.factory, who.web.account, who.copy)["eas:Calendar:ResponseType"]
        == "3"
    )


@pytest.mark.parametrize("role", [SpecialFolder.JUNK, SpecialFolder.DELETED])
async def test_a_request_in_junk_or_deleted_items_can_be_answered(
    make_web: WebFactory, role: SpecialFolder
) -> None:
    who = await invited(make_web)
    file_the_request_in(who, role=role)
    assert (await answer(who, who.request, "decline", send_reply="0")).status == 303


@pytest.mark.parametrize("role", [SpecialFolder.SENT, SpecialFolder.DRAFTS, SpecialFolder.OUTBOX])
async def test_a_request_among_the_users_own_outgoing_mail_is_not_an_invitation(
    make_web: WebFactory, role: SpecialFolder
) -> None:
    who = await invited(make_web)
    file_the_request_in(who, role=role)
    response = await answer(who, who.request, "accept", send_reply="1")
    assert response.status == 404
    assert who.mails_to_bob("REPLY") == []


async def test_a_request_a_newer_version_replaced_is_refused_and_changes_nothing(
    make_web: WebFactory,
) -> None:
    who = await invited(make_web)
    with session_scope(who.web.harness.factory) as session:
        copy = session.scalar(
            select(Item).where(Item.mailbox_id == who.web.account.mailbox_id, Item.mid == who.copy)
        )
        assert copy is not None
        apply_changes(copy, {"eas:Calendar:Sequence": "5"})  # the meeting moved on
    response = await who.web.post(
        f"/calendar/invitations/{who.request}/answer",
        {"response": "accept", "send_reply": "1"},
        htmx=True,
    )
    assert response.status == 422 and "newer version" in await response.text()
    assert who.mails_to_bob("REPLY") == []
    assert who.where_is(who.request) == SpecialFolder.INBOX.value


async def test_what_is_not_an_invitation_is_not_answered(make_web: WebFactory) -> None:
    who = await invited(make_web)
    web = who.web
    with session_scope(web.harness.factory) as session:
        mine = default_fid(session, web.account)
    own = save(web.harness.factory, web.account, timed("Mine", START, time(9), time(10), fid=mine))
    refused = await web.post(
        f"/calendar/invitations/{own.mid}/answer", {"response": "accept"}, htmx=True
    )
    # a plain appointment of one's own: nothing to answer (a plain form gets the page back)
    assert refused.status == 422
    plain = await web.post(f"/calendar/invitations/{own.mid}/answer", {"response": "accept"})
    assert plain.status == 422 and "not an invitation you can answer" in await plain.text()
    bad = await answer(who, who.request, "maybe-later")
    assert bad.status == 422
    assert who.where_is(who.request) == SpecialFolder.INBOX.value


async def test_another_mailboxs_invitation_is_a_plain_404(make_web: WebFactory) -> None:
    who = await invited(make_web)
    web = who.web
    with session_scope(web.harness.factory) as session:
        bob_fid = default_fid(session, who.bob)
    for n in range(6):  # Bob's ids run past any the user's mailbox has
        last = save(
            web.harness.factory, who.bob, timed(f"Bob {n}", START, time(9), time(10), fid=bob_fid)
        )
    other = await web.post(f"/calendar/invitations/{last.mid}/answer", {"response": "accept"})
    assert other.status == 404
    nothing = await web.post("/calendar/invitations/999999/answer", {"response": "accept"})
    assert nothing.status == 404
    unsigned = await web.client.post(
        f"/calendar/invitations/{who.request}/answer",
        data={"response": "accept"},
        headers={"Origin": "http://127.0.0.1:18444"},
        allow_redirects=False,
    )
    assert unsigned.status in (403, 400)  # no CSRF token
    assert who.mails_to_bob("REPLY") == []
