"""Meetings in the browser: invite, change, cancel, one occurrence -- each asks "Send update to N
invitees?" first and then mails what the phone's Sync would have mailed."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time
from urllib.parse import urlencode

import pytest
from sqlalchemy import select

from pyexchangeserver import meetings
from pyexchangeserver.meetings import EXCEPTIONS_KEY, RECURRENCE_KEY
from pyexchangeserver.store import Item, RecipientType, SpecialFolder, session_scope
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.calendar import routes as calendar_routes
from pyexchangeserver.web.apps.calendar.model import event_item

from ..harness import WebFactory
from .imip import delivered, queued, summary
from .support import (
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
#: A meeting is "over" by the real clock (``meetings.meeting_has_ended``): these are far ahead.
DAY = "2031-03-04"
CAROL = "carol@example.invalid"


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(calendar_routes, "utc_now", lambda: NOW)
    # "has this meeting already happened?" reads the clock of the meetings module
    monkeypatch.setattr(meetings, "_now", lambda: NOW)


async def start(make_web: WebFactory) -> tuple[CalendarWeb, int, Account]:
    web = await calendar_web(make_web)
    with session_scope(web.harness.factory) as session:
        fid = default_fid(session, web.account)
    bob = add_user(web.harness.factory, "bob@example.invalid", "Bob")
    return web, fid, bob


def form(fid: int, *people: str, **fields: str) -> list[tuple[str, str]]:
    """The editor's fields for a meeting on ``DAY`` (9:00-10:00 London) with these invitees kept
    as chips (an address is posted as ``Name <address>`` or bare)."""
    base = event_form(
        fid, **{"title": "Planning", "start_date": DAY, "end_date": DAY, "date": DAY, **fields}
    )
    return [*base.items(), *(("invitee", person) for person in people)]


def mid_of(location: str) -> int:
    return int(location.split("event=")[1].split("&")[0].split(":")[0])


async def create_meeting(web: CalendarWeb, fid: int, *people: str, **fields: str) -> int:
    response = await web.post(
        "/calendar/event/new", [*form(fid, *people, **fields), ("send_update", "1")]
    )
    assert response.status == 303, await response.text()
    return mid_of(response.headers["Location"])


def recipients_of(web: CalendarWeb, mid: int) -> list[tuple[str, int | None]]:
    with session_scope(web.harness.factory) as session:
        item = event_item(session, web.account.mailbox_id, mid)
        assert item is not None
        return [
            (r.email_address, r.attendee_status)
            for r in item.recipients
            if r.recipient_type == RecipientType.TO
        ]


def inbox_count(web: CalendarWeb, who: Account) -> int:
    return len(delivered(web.harness.factory, who))


# --------------------------------------------------------------------------------------------
# A new meeting
# --------------------------------------------------------------------------------------------


async def test_a_new_meeting_asks_first_and_sends_nothing_until_told_to(
    make_web: WebFactory,
) -> None:
    web, fid, bob = await start(make_web)
    asked = await web.post(
        "/calendar/event/new",
        form(fid, "Bob <bob@example.invalid>", CAROL),
        htmx=True,
    )
    text = await asked.text()
    assert asked.status == 200 and "Send update to 2 invitees?" in text
    assert asked.headers["HX-Retarget"] == "#event-panel"
    page = (await asked.text(),)  # the editor again, with everything typed still in it
    assert 'value="Planning"' in text and "Bob &lt;bob@example.invalid&gt;" in text
    del page
    # nothing was saved, nothing was mailed
    with session_scope(web.harness.factory) as session:
        assert session.scalar(select(Item.id).where(Item.subject == "Planning")) is None
    assert inbox_count(web, bob) == 0 and queued(web.harness.factory) == []


async def test_saying_send_makes_the_meeting_and_mails_every_invitee(make_web: WebFactory) -> None:
    web, fid, bob = await start(make_web)
    mid = await create_meeting(web, fid, "Bob <bob@example.invalid>", CAROL)
    bag = stored(web.harness.factory, web.account, mid)
    assert bag["eas:Calendar:MeetingStatus"] == "1"  # a meeting, organized here
    assert bag["eas:Calendar:OrganizerEmail"] == web.account.address
    assert recipients_of(web, mid) == [("bob@example.invalid", None), (CAROL, None)]
    # Bob (a local user) has the invitation in his Inbox; Carol's went to the outbound queue
    (to_bob,) = delivered(web.harness.factory, bob)
    assert summary(to_bob) == ("REQUEST", 0, ["bob@example.invalid", CAROL])
    (to_carol,) = queued(web.harness.factory)
    assert summary(to_carol) == ("REQUEST", 0, ["bob@example.invalid", CAROL])
    assert to_carol.to == [CAROL]
    # the saved event shows the invitees, each with "No reply"
    page = await web.page(f"/calendar/event/{mid}")
    assert texts(page, "cal-answer") == ["No reply", "No reply"]


async def test_the_address_field_alone_invites_too(make_web: WebFactory) -> None:
    web, fid, bob = await start(make_web)
    response = await web.post(
        "/calendar/event/new",
        {
            **event_form(fid, title="Typed", start_date=DAY, end_date=DAY),
            "invitee_add": f'bob@example.invalid, "Carol, C" <{CAROL}>',
            "send_update": "1",
        },
    )
    assert response.status == 303
    mid = mid_of(response.headers["Location"])
    assert [r[0] for r in recipients_of(web, mid)] == ["bob@example.invalid", CAROL]
    assert inbox_count(web, bob) == 1


async def test_a_bad_address_is_named_and_nothing_is_saved(make_web: WebFactory) -> None:
    web, fid, _bob = await start(make_web)
    response = await web.post(
        "/calendar/event/new", [*form(fid), ("invitee_add", "not-an-address")], htmx=True
    )
    assert response.status == 422 and "is not an e-mail address" in await response.text()
    assert queued(web.harness.factory) == []


async def test_the_organizers_own_address_is_no_guest(make_web: WebFactory) -> None:
    web, fid, _bob = await start(make_web)
    response = await web.post("/calendar/event/new", form(fid, web.account.address), htmx=True)
    # nobody else is invited: a plain event, saved at once (no question, no meeting)
    assert response.status == 200 or response.status == 303
    with session_scope(web.harness.factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "Planning"))
        assert item is not None
        assert not [r for r in item.recipients if r.recipient_type == RecipientType.TO]


# --------------------------------------------------------------------------------------------
# Changing a meeting
# --------------------------------------------------------------------------------------------


async def test_a_change_the_attendees_would_see_asks_first_then_mails_an_update(
    make_web: WebFactory,
) -> None:
    web, fid, bob = await start(make_web)
    mid = await create_meeting(web, fid, "bob@example.invalid")
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    change = form(
        fid,
        "bob@example.invalid",
        title="Planning (moved)",
        start_time="11:00",
        end_time="12:00",
        change_number=cn,
    )
    asked = await web.post(f"/calendar/event/{mid}", change, htmx=True)
    assert asked.status == 200 and "Send update to 1 invitee?" in await asked.text()
    assert stored(web.harness.factory, web.account, mid)["subject"] == "Planning"
    assert inbox_count(web, bob) == 1  # still only the first invitation
    sent = await web.post(f"/calendar/event/{mid}", [*change, ("send_update", "1")])
    assert sent.status == 303
    bag = stored(web.harness.factory, web.account, mid)
    assert bag["subject"] == "Planning (moved)" and bag["eas:Calendar:Sequence"] == "1"
    mails = delivered(web.harness.factory, bob)
    assert [summary(m)[:2] for m in mails] == [("REQUEST", 0), ("REQUEST", 1)]
    # the time moved, so Bob's answer (none yet) starts over: "not responded"
    assert recipients_of(web, mid) == [("bob@example.invalid", 5)]


async def test_a_change_the_attendees_do_not_see_is_saved_without_a_question(
    make_web: WebFactory,
) -> None:
    web, fid, bob = await start(make_web)
    mid = await create_meeting(web, fid, "bob@example.invalid")
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    response = await web.post(
        f"/calendar/event/{mid}",
        form(fid, "bob@example.invalid", alert="30", busy="1", change_number=cn),
    )
    assert response.status == 303
    bag = stored(web.harness.factory, web.account, mid)
    assert bag["eas:Calendar:Reminder"] == "30" and "eas:Calendar:Sequence" not in bag
    assert inbox_count(web, bob) == 1


async def test_adding_an_invitee_to_a_plain_event_makes_it_a_meeting(make_web: WebFactory) -> None:
    web, fid, bob = await start(make_web)
    plain = save(
        web.harness.factory,
        web.account,
        timed("Lunch", date(2031, 3, 4), time(12), time(13), fid=fid),
    )
    cn = stored(web.harness.factory, web.account, plain.mid)["change_number"]
    change = form(
        fid,
        "bob@example.invalid",
        title="Lunch",
        start_time="12:00",
        end_time="13:00",
        change_number=cn,
    )
    asked = await web.post(f"/calendar/event/{plain.mid}", change, htmx=True)
    assert "Send update to 1 invitee?" in await asked.text()
    assert "eas:Calendar:MeetingStatus" in stored(web.harness.factory, web.account, plain.mid)
    assert stored(web.harness.factory, web.account, plain.mid)["eas:Calendar:MeetingStatus"] == "0"
    sent = await web.post(f"/calendar/event/{plain.mid}", [*change, ("send_update", "1")])
    assert sent.status == 303
    bag = stored(web.harness.factory, web.account, plain.mid)
    assert bag["eas:Calendar:MeetingStatus"] == "1"
    (mail,) = delivered(web.harness.factory, bob)
    assert summary(mail) == ("REQUEST", 0, ["bob@example.invalid"])


async def test_taking_an_invitee_off_cancels_the_meeting_for_that_person(
    make_web: WebFactory,
) -> None:
    web, fid, bob = await start(make_web)
    mid = await create_meeting(web, fid, "bob@example.invalid", CAROL)
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    change = [*form(fid, CAROL, change_number=cn), ("send_update", "1")]  # Bob unchecked
    assert (await web.post(f"/calendar/event/{mid}", change)).status == 303
    assert [r[0] for r in recipients_of(web, mid)] == [CAROL]
    assert [summary(m)[:2] for m in delivered(web.harness.factory, bob)] == [
        ("REQUEST", 0),
        ("CANCEL", 1),
    ]
    carol_mail = [summary(m) for m in queued(web.harness.factory)]
    assert ("REQUEST", 1, [CAROL]) in carol_mail  # the update goes to who is left


async def test_an_answer_survives_a_change_that_does_not_move_the_meeting(
    make_web: WebFactory,
) -> None:
    web, fid, bob = await start(make_web)
    mid = await create_meeting(web, fid, "bob@example.invalid")
    with session_scope(web.harness.factory) as session:
        item = event_item(session, web.account.mailbox_id, mid)
        assert item is not None
        item.recipients[0].attendee_status = 3  # Bob accepted
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    change = form(fid, "bob@example.invalid", title="Planning: agenda", change_number=cn)
    assert (await web.post(f"/calendar/event/{mid}", [*change, ("send_update", "1")])).status == 303
    assert recipients_of(web, mid) == [("bob@example.invalid", 3)]


async def test_cancel_in_the_question_changes_nothing(make_web: WebFactory) -> None:
    """The Cancel of the question posts ``cancel_update`` and the editor comes back with the typed
    values (``test_writing``); asking and cancelling write nothing."""
    web, fid, _bob = await start(make_web)
    mid = await create_meeting(web, fid, "bob@example.invalid")
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    asked = await web.post(
        f"/calendar/event/{mid}",
        form(fid, "bob@example.invalid", title="Other", change_number=cn, view="week"),
        htmx=True,
    )
    from ..helpers import parse

    root = parse(await asked.text())
    (cancel,) = root.xpath("//button[@data-cancel][@name='cancel_update']")
    assert cancel.get("value") == "1" and cancel.get("type") == "submit"
    back = await web.post(
        f"/calendar/event/{mid}",
        [
            *form(fid, "bob@example.invalid", title="Other", change_number=cn, view="week"),
            ("cancel_update", "1"),
        ],
        htmx=True,
    )
    assert back.status == 200
    assert parse(await back.text()).xpath("//input[@name='title'][@value='Other']")
    assert stored(web.harness.factory, web.account, mid)["subject"] == "Planning"
    assert stored(web.harness.factory, web.account, mid)["change_number"] == cn


async def test_a_meeting_that_changed_elsewhere_is_a_conflict_before_any_question(
    make_web: WebFactory,
) -> None:
    web, fid, _bob = await start(make_web)
    mid = await create_meeting(web, fid, "bob@example.invalid")
    response = await web.post(
        f"/calendar/event/{mid}",
        [*form(fid, "bob@example.invalid", title="Late", change_number="1"), ("send_update", "1")],
        htmx=True,
    )
    assert response.status == 409
    assert stored(web.harness.factory, web.account, mid)["subject"] == "Planning"


# --------------------------------------------------------------------------------------------
# Deleting a meeting
# --------------------------------------------------------------------------------------------


async def test_deleting_a_meeting_asks_then_cancels_it_for_everyone(make_web: WebFactory) -> None:
    web, fid, bob = await start(make_web)
    mid = await create_meeting(web, fid, "bob@example.invalid", CAROL)
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    panel = await web.page(f"/calendar/event/{mid}/delete")
    assert "Send update to 2 invitees?" in " ".join(panel.text_content().split())
    asked = await web.post(
        f"/calendar/event/{mid}/delete", {"change_number": cn, "scope": "all"}, htmx=True
    )
    assert asked.status == 200 and "Send update to 2 invitees?" in await asked.text()
    assert (await web.get(f"/calendar/event/{mid}")).status == 200  # still there
    sent = await web.post(
        f"/calendar/event/{mid}/delete",
        {"change_number": cn, "scope": "all", "send_update": "1"},
    )
    assert sent.status == 303
    assert (await web.get(f"/calendar/event/{mid}")).status == 404
    with session_scope(web.harness.factory) as session:
        trash = folder_by_role(session, web.account.mailbox_id, SpecialFolder.DELETED)
        assert trash is not None
        (gone,) = session.scalars(select(Item).where(Item.folder_id == trash.id)).all()
        status = next(
            p.value_text for p in gone.properties if p.prop_key == "eas:Calendar:MeetingStatus"
        )
        assert status == "5"  # stamped cancelled, as a Sync Delete does
    assert [summary(m)[:2] for m in delivered(web.harness.factory, bob)] == [
        ("REQUEST", 0),
        ("CANCEL", 1),
    ]
    assert summary(queued(web.harness.factory)[-1])[:2] == ("CANCEL", 1)


async def test_a_meeting_already_over_is_deleted_without_telling_anyone(
    make_web: WebFactory,
) -> None:
    web, fid, bob = await start(make_web)
    invited = save(
        web.harness.factory,
        web.account,
        timed("Last year", date(2025, 3, 4), time(9), time(10), fid=fid),
    )
    invite(web.harness.factory, web.account, invited.mid, bob)
    cn = stored(web.harness.factory, web.account, invited.mid)["change_number"]
    response = await web.post(
        f"/calendar/event/{invited.mid}/delete", {"change_number": cn, "scope": "all"}
    )
    assert response.status == 303  # no question: there is nobody left to tell
    assert [summary(m)[0] for m in delivered(web.harness.factory, bob)] == ["REQUEST"]


# --------------------------------------------------------------------------------------------
# One occurrence of a repeating meeting
# --------------------------------------------------------------------------------------------


async def weekly_meeting(web: CalendarWeb, fid: int) -> tuple[int, str]:
    mid = await create_meeting(web, fid, "bob@example.invalid", repeat="weekly")
    instance = "20310311T090000Z"  # the second Tuesday-less week: 4 March + 7 days, London = UTC
    return mid, instance


async def test_changing_one_occurrence_asks_then_mails_that_occurrence(
    make_web: WebFactory,
) -> None:
    web, fid, bob = await start(make_web)
    mid, instance = await weekly_meeting(web, fid)
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    change = form(
        fid,
        "bob@example.invalid",
        title="Planning (second week)",
        start_date="2031-03-11",
        end_date="2031-03-11",
        date="2031-03-11",
        repeat="weekly",
        scope="this",
        occ=instance,
        change_number=cn,
    )
    asked = await web.post(f"/calendar/event/{mid}", change, htmx=True)
    assert asked.status == 200 and "Send update to 1 invitee?" in await asked.text()
    assert EXCEPTIONS_KEY not in stored(web.harness.factory, web.account, mid)
    sent = await web.post(f"/calendar/event/{mid}", [*change, ("send_update", "1")])
    assert sent.status == 303
    exceptions = json.loads(stored(web.harness.factory, web.account, mid)[EXCEPTIONS_KEY])
    assert exceptions[instance]["Subject"] == "Planning (second week)"
    last = delivered(web.harness.factory, bob)[-1]
    assert last.method == "REQUEST"
    # the RECURRENCE-ID is spelled as the series is (its own zone, here London)
    (recurrence_id,) = last.lines("RECURRENCE-ID")
    assert recurrence_id.endswith("20310311T090000")
    assert summary(last)[1] == 1


async def test_deleting_one_occurrence_asks_then_cancels_just_that_one(
    make_web: WebFactory,
) -> None:
    web, fid, bob = await start(make_web)
    mid, instance = await weekly_meeting(web, fid)
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    fields = {"change_number": cn, "scope": "this", "occ": instance}
    asked = await web.post(f"/calendar/event/{mid}/delete", fields, htmx=True)
    assert asked.status == 200 and "Send update to 1 invitee?" in await asked.text()
    assert EXCEPTIONS_KEY not in stored(web.harness.factory, web.account, mid)
    sent = await web.post(f"/calendar/event/{mid}/delete", {**fields, "send_update": "1"})
    assert sent.status == 303
    bag = stored(web.harness.factory, web.account, mid)
    assert json.loads(bag[EXCEPTIONS_KEY])[instance] == {"Deleted": True}
    assert RECURRENCE_KEY in bag  # the series stays
    last = delivered(web.harness.factory, bob)[-1]
    assert last.method == "CANCEL" and last.lines("RECURRENCE-ID")


# --------------------------------------------------------------------------------------------
# The editor
# --------------------------------------------------------------------------------------------


async def test_the_editor_lists_the_organizer_the_invitees_and_their_answers(
    make_web: WebFactory,
) -> None:
    web, fid, bob = await start(make_web)
    mid = await create_meeting(web, fid, "Bob <bob@example.invalid>")
    page = await web.page(f"/calendar/event/{mid}/edit")
    (organizer,) = texts(page, "cal-organizer")
    assert organizer.startswith("Organizer: ")
    (chip,) = by_class(page, "cal-invitee-chip")
    assert "Bob" in chip.text_content() and "No reply" in chip.text_content()
    (box,) = chip.xpath(".//input[@type='checkbox'][@name='invitee']")
    assert box.get("value") == "Bob <bob@example.invalid>" and box.get("checked") is not None
    # the address field asks the server for suggestions as you type
    (field,) = page.xpath("//input[@name='invitee_add']")
    assert (
        field.get("hx-get") == "/calendar/invitees"
        and field.get("list") == "ev-invitee-suggestions"
    )
    assert page.xpath("//datalist[@id='ev-invitee-suggestions']")


async def test_an_attendees_copy_has_no_editor(make_web: WebFactory) -> None:
    web, fid, bob = await start(make_web)
    theirs = save(
        web.harness.factory,
        bob,
        timed("Bob's meeting", date(2031, 3, 4), time(14), time(15), fid=_fid(web, bob)),
    )
    invite(web.harness.factory, bob, theirs.mid, web.account)
    with session_scope(web.harness.factory) as session:
        mine = session.scalar(
            select(Item).where(
                Item.subject == "Bob's meeting",
                Item.mailbox_id == web.account.mailbox_id,
                Item.message_class == "IPM.Appointment",
            )
        )
        assert mine is not None
        mid = mine.mid
    page = await web.page(f"/calendar/event/{mid}/edit")
    assert not page.xpath("//form[contains(@class,'event-form')]")
    assert "Only the organizer can change this meeting." in texts(page, "cal-locked")


def _fid(web: CalendarWeb, who: Account) -> int:
    with session_scope(web.harness.factory) as session:
        return default_fid(session, who)


# --------------------------------------------------------------------------------------------
# Suggestions
# --------------------------------------------------------------------------------------------


async def test_suggestions_come_from_contacts_and_the_directory(make_web: WebFactory) -> None:
    web, fid, _bob = await start(make_web)
    from pyexchangeserver.store import ItemProperty, create_item

    with session_scope(web.harness.factory) as session:
        contacts = folder_by_role(session, web.account.mailbox_id, SpecialFolder.CONTACTS)
        assert contacts is not None
        create_item(
            session,
            folder=contacts,
            message_class="IPM.Contact",
            subject="Dana Scully",
            properties=[
                ItemProperty(prop_key="eas:Contacts:FirstName", prop_type=31, value_text="Dana"),
                ItemProperty(prop_key="eas:Contacts:LastName", prop_type=31, value_text="Scully"),
                ItemProperty(
                    prop_key="eas:Contacts:Email1Address",
                    prop_type=31,
                    value_text="dana@fbi.invalid",
                ),
            ],
        )
    by_name = await web.get("/calendar/invitees?invitee_add=scul", htmx=True)
    text = await by_name.text()
    assert by_name.status == 200
    assert 'value="Dana Scully &lt;dana@fbi.invalid&gt;"' in text
    by_gal = await web.get("/calendar/invitees?invitee_add=bob", htmx=True)
    assert "bob@example.invalid" in await by_gal.text()
    # only the last address of a comma list is searched; an empty field suggests nothing
    again = await web.get("/calendar/invitees?invitee_add=dana@fbi.invalid,+bo", htmx=True)
    assert "bob@example.invalid" in await again.text()
    assert (await (await web.get("/calendar/invitees?invitee_add=", htmx=True)).text()) == ""


async def test_a_guest_is_found_by_the_whole_name(make_web: WebFactory) -> None:
    """As in the recipient fields of Mail: by first and last name together, in either case also with
    an accent, and before those who only have the text in an address."""
    web, _fid, _bob = await start(make_web)
    from pyexchangeserver.store import ItemProperty, create_item

    people = [("Colleague", f"No{n}", f"c{n}@skull.example") for n in range(30)]
    people += [("Élodie", "Scully", "elodie@fbi.example")]
    with session_scope(web.harness.factory) as session:
        contacts = folder_by_role(session, web.account.mailbox_id, SpecialFolder.CONTACTS)
        assert contacts is not None
        for first, last, address in people:
            values = {"FirstName": first, "LastName": last, "Email1Address": address}
            create_item(
                session,
                folder=contacts,
                message_class="IPM.Contact",
                properties=[
                    ItemProperty(prop_key=f"eas:Contacts:{k}", prop_type=31, value_text=v)
                    for k, v in values.items()
                ],
            )
    wanted = '<option value="Élodie Scully &lt;elodie@fbi.example&gt;">'
    for typed in ("scu", "élodie", "élodie sc", "Scully Élodie", "bob@example.invalid, élodie s"):
        found = await web.get(f"/calendar/invitees?{urlencode({'invitee_add': typed})}", htmx=True)
        text = await found.text()
        assert text.startswith(wanted), typed
        assert text.count("<option") == 1, typed
    # "ull" is in all of them: eight are offered
    found = await web.get("/calendar/invitees?invitee_add=ull", htmx=True)
    assert (await found.text()).count("<option") == 8


def test_a_name_survives_the_trip_through_the_form() -> None:
    """The editor puts each invitee into a checkbox value; reading it back must give the same
    person (accents, commas and quotes included)."""
    from pyexchangeserver.web.apps.calendar.forms import invitee_of
    from pyexchangeserver.web.apps.calendar.model import InviteeInput

    for name in ("", "Bob", "José Á", "Smith, John", 'Say "hi" <x>', "O'Brien-Lee"):
        person = InviteeInput("a@b.invalid", name)
        assert invitee_of(person.text) == person


async def test_a_kept_invitee_with_an_accent_and_a_comma_is_not_changed_by_a_save(
    make_web: WebFactory,
) -> None:
    web, fid, bob = await start(make_web)
    mid = await create_meeting(web, fid, '"Smith, José" <bob@example.invalid>')
    with session_scope(web.harness.factory) as session:
        item = event_item(session, web.account.mailbox_id, mid)
        assert item is not None
        assert [r.display_name for r in item.recipients] == ["Smith, José"]
    page = await web.page(f"/calendar/event/{mid}/edit")
    (box,) = page.xpath("//input[@name='invitee']")
    cn = stored(web.harness.factory, web.account, mid)["change_number"]
    # saving the editor as it came: the same guest list, nothing to mail, no question
    response = await web.post(
        f"/calendar/event/{mid}", [*form(fid, box.get("value"), change_number=cn)]
    )
    assert response.status == 303
    assert inbox_count(web, bob) == 1
