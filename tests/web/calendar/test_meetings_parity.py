"""Parity for meetings: what the web stores and mails for a meeting is what the
iPhone's EAS Sync stores and mails for the same change from the same start.

Each test makes the change twice on one server, once as the iPhone does (a Sync Add / Change /
Delete, the whole item resent as iOS sends it) and once through the web's write layer, then
compares the stored bag, the attendee rows and the iMIP the server queued (method, SEQUENCE,
recipients, and the VEVENT lines that say when and what). The recipients are ``@example.invalid``
addresses with no mailbox, so everything is queued for the outside world and nothing is relayed.

Ignored, each for a stated reason: ``eas:Calendar:UID`` / ``DtStamp`` / ``AppointmentReplyTime``
and the iMIP lines made from them (the server makes them), and ``eas:Calendar:Sensitivity`` (the
phone states "0", the web states nothing; both serve Normal), and the scalar
``eas:Calendar:Location`` (the web writes both spellings of a location as EWS does, the phone's
structured one writes ``_location`` only; both read back as the same location)."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from datetime import date, time
from pathlib import Path
from typing import NamedTuple

import pytest
import pytest_asyncio
from sqlalchemy import select

from apple_clients import iphone_eas, mac_ews
from inprocess_server import Account as ServerAccount
from inprocess_server import InProcessServer
from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.store import (
    Item,
    ItemTombstone,
    Mailbox,
    SpecialFolder,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.calendar.answers import answer_meeting
from pyexchangeserver.web.apps.calendar.model import EventInput, InviteeInput, event_detail
from pyexchangeserver.web.apps.calendar.repeat import RepeatInput
from pyexchangeserver.web.apps.calendar.writes import create_event, delete_event, update_event
from scenarios.devices import (
    DEFAULT_ADDRESS,
    IPhone,
    Mac,
    Mail,
    World,
    mac_occurrence,
    meeting,
    occurrence_edit,
    occurrence_item,
)

from .support import LONDON

ANN, BEN = "ann@example.invalid", "ben@example.invalid"
#: Mondays at 9:00 London (winter time = UTC), a year well ahead of the real clock.
FIRST = "20310303T090000Z"
LAST = "20310303T100000Z"
_LONDON = zone_for_iana("Europe/London", 2031)
assert _LONDON is not None
LONDON_BLOB = _LONDON

#: Keys the server makes or only the phone states (module docstring).
IGNORED = {
    "eas:Calendar:UID",
    "eas:Calendar:DtStamp",
    "eas:Calendar:Sensitivity",
    "eas:Calendar:Location",
    "eas:Calendar:AppointmentReplyTime",  # the second the answer was given
}
#: iMIP lines made from server-made values.
IGNORED_LINES = ("UID:", "DTSTAMP:", "CREATED:", "LAST-MODIFIED:")


class Meetings:
    """One server: the iPhone and the web's write layer on the same mailbox."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.server, self.iphone = world.server, world.iphone
        with session_scope(self.server.factory) as session:
            user = user_by_address(session, DEFAULT_ADDRESS)
            assert user is not None and user.mailbox is not None
            self.user_id, self.mailbox_id = user.id, user.mailbox.id

    # -- the web's side ----------------------------------------------------------------------

    def web_create(self, title: str, **changes: object) -> int:
        from pyexchangeserver.web.apps.calendar.model import calendars_of

        with session_scope(self.server.factory) as session:
            fid = next(
                c.fid for c in calendars_of(session, self.mailbox_id, self.user_id) if c.is_default
            )
            mailbox = session.get(Mailbox, self.mailbox_id)
            assert mailbox is not None
            data = EventInput(
                title=title,
                calendar_fid=fid,
                start_date=date(2031, 3, 3),
                start_time=time(9),
                end_date=date(2031, 3, 3),
                end_time=time(10),
                zone="Europe/London",
                invitees=(InviteeInput(ANN, "ann"), InviteeInput(BEN, "ben")),
                send_update=True,
            )
            for name, value in changes.items():
                setattr(data, name, value)
            result = create_event(session, mailbox, data, viewer=LONDON, week_start=1)
            assert result.ok and result.mid is not None, result
            return result.mid

    def web_edit(self, mid: int, change: dict[str, object], *, instance: str = "") -> None:
        with session_scope(self.server.factory) as session:
            detail = event_detail(session, self.mailbox_id, self.user_id, mid, instance, LONDON)
            assert detail is not None
            form = detail.form
            for name, value in change.items():
                setattr(form, name, value)
            form.send_update = True
            result = update_event(
                session, self.mailbox_id, self.user_id, mid, form, viewer=LONDON, week_start=1
            )
            assert result.ok, result

    def web_delete(self, mid: int, *, scope: str = "all", instance: str = "") -> None:
        with session_scope(self.server.factory) as session:
            detail = event_detail(session, self.mailbox_id, self.user_id, mid, instance, LONDON)
            assert detail is not None
            result = delete_event(
                session,
                self.mailbox_id,
                self.user_id,
                mid,
                change_number=detail.change_number,
                scope=scope,
                occurrence=instance,
                viewer=LONDON,
                send_update=True,
            )
            assert result.ok, result

    # -- reading ---------------------------------------------------------------------------------

    def items(self, subject: str, *, folder: SpecialFolder | None = None) -> list[Item]:
        with session_scope(self.server.factory) as session:
            query = select(Item).where(Item.subject == subject, Item.mailbox_id == self.mailbox_id)
            if folder is not None:
                where = folder_by_role(session, self.mailbox_id, folder)
                assert where is not None
                query = query.where(Item.folder_id == where.id)
            found = list(session.scalars(query))
            for item in found:
                item.properties, item.recipients  # noqa: B018 - load before the session closes
            session.expunge_all()
            return found

    def bag(self, subject: str) -> dict[str, str]:
        (item,) = self.items(subject)
        return {
            p.prop_key: p.value_text or "" for p in item.properties if p.prop_key not in IGNORED
        }

    def bag_in(self, subject: str, folder: SpecialFolder) -> dict[str, str]:
        (item,) = self.items(subject, folder=folder)
        return {
            p.prop_key: p.value_text or "" for p in item.properties if p.prop_key not in IGNORED
        }

    def attendees(self, subject: str) -> list[tuple[str, str, int | None, int | None]]:
        (item,) = self.items(subject)
        return sorted(
            (r.email_address, r.display_name, r.attendee_status, r.attendee_type)
            for r in item.recipients
        )

    def mid(self, subject: str) -> int:
        (item,) = self.items(subject)
        return item.mid


class Sent(NamedTuple):
    method: str
    to: tuple[str, ...]
    sequence: int
    lines: tuple[str, ...]


def shape(mail: Mail) -> Sent:
    """What a message tells: METHOD, SEQUENCE, who it goes to, and the VEVENT lines that say what
    and when (all but the ones made from server-made values)."""
    lines = [
        line
        for line in mail.ical.split("\n")
        if line.strip() and not line.startswith(IGNORED_LINES) and not line.startswith("PRODID")
    ]
    return Sent(mail.method, tuple(sorted(mail.to)), mail.sequence, tuple(lines))


def sent_for(parity: Meetings, summary: str) -> list[Sent]:
    """The queued messages whose SUMMARY is ``summary``, as :func:`shape`."""
    return [shape(m) for m in parity.world.relayed() if m.line("SUMMARY").endswith(summary)]


def phone_meeting(subject: str, *, start: str = FIRST, end: str = LAST, weekly: bool = False):
    return meeting(
        subject,
        start,
        end,
        attendees=[ANN, BEN],
        timezone=LONDON_BLOB.blob,
        weekly=weekly,
        location="Room A",
    )


@pytest_asyncio.fixture
async def parity(tmp_path: Path) -> AsyncIterator[Meetings]:
    async with InProcessServer(
        tmp_path / "server", [ServerAccount(DEFAULT_ADDRESS)], web=True
    ) as server:
        iphone = IPhone(iphone_eas(server, DEFAULT_ADDRESS))
        await iphone.bring_up()
        mac = Mac(mac_ews(server, DEFAULT_ADDRESS))
        yield Meetings(World(server, DEFAULT_ADDRESS, iphone, mac, mac))


def same_mail(parity: Meetings, web_title: str, phone_title: str) -> None:
    """The messages sent about the web's meeting are those sent about the phone's (the title is
    the only thing that differs, so it is made the same before comparing)."""
    phone = [
        Sent(
            m.method,
            m.to,
            m.sequence,
            tuple(line.replace(phone_title, web_title) for line in m.lines),
        )
        for m in sent_for(parity, phone_title)
    ]
    web = sent_for(parity, web_title)
    assert web == phone and web, (web, phone)


async def test_a_new_meeting_is_stored_and_mailed_as_the_iphone_does(parity: Meetings) -> None:
    await parity.iphone.add("Calendar", phone_meeting("Phone meeting"))
    parity.web_create("Web meeting", location="Room A")
    assert parity.bag("Web meeting") == parity.bag("Phone meeting")
    assert parity.attendees("Web meeting") == parity.attendees("Phone meeting")
    same_mail(parity, "Web meeting", "Phone meeting")
    (request,) = sent_for(parity, "Web meeting")
    assert request.method == "REQUEST" and request.sequence == 0
    assert request.to == (ANN, BEN)  # one message to both, as the phone's


async def test_changing_a_meeting_mails_the_update_the_iphone_would(parity: Meetings) -> None:
    phone_id = await parity.iphone.add("Calendar", phone_meeting("Phone meeting"))
    parity.web_create("Web meeting", location="Room A")
    # the same change: two hours later and a new title (iOS resends the whole item)
    await parity.iphone.change(
        "Calendar",
        phone_id,
        phone_meeting("Phone meeting (moved)", start="20310303T110000Z", end="20310303T120000Z"),
    )
    parity.web_edit(
        parity.mid("Web meeting"),
        {"title": "Web meeting (moved)", "start_time": time(11), "end_time": time(12)},
    )
    assert parity.bag("Web meeting (moved)") == parity.bag("Phone meeting (moved)")
    assert parity.attendees("Web meeting (moved)") == parity.attendees("Phone meeting (moved)")
    # the first REQUEST (SEQUENCE 0) and the update (SEQUENCE 1, a moved time)
    updates = sent_for(parity, "Web meeting (moved)")
    assert [(m.method, m.sequence) for m in updates] == [("REQUEST", 1)]
    same_mail(parity, "Web meeting (moved)", "Phone meeting (moved)")


async def test_a_change_the_attendees_cannot_see_mails_nobody_on_either(parity: Meetings) -> None:
    phone_id = await parity.iphone.add("Calendar", phone_meeting("Phone meeting"))
    parity.web_create("Web meeting", location="Room A")
    before = len(parity.world.relayed())
    changed = phone_meeting("Phone meeting")
    changed.add(Element("Calendar", "Reminder", text="30"))
    await parity.iphone.change("Calendar", phone_id, changed)
    parity.web_edit(parity.mid("Web meeting"), {"alert": 30})
    assert len(parity.world.relayed()) == before  # an alarm is nothing the attendees see
    assert parity.bag("Web meeting") == parity.bag("Phone meeting")


async def test_deleting_a_meeting_cancels_it_as_the_iphone_does(parity: Meetings) -> None:
    phone_id = await parity.iphone.add("Calendar", phone_meeting("Phone meeting"))
    parity.web_create("Web meeting", location="Room A")
    await parity.iphone.delete("Calendar", phone_id)
    parity.web_delete(parity.mid("Web meeting"))
    for title in ("Phone meeting", "Web meeting"):
        (gone,) = parity.items(title, folder=SpecialFolder.DELETED)
        status = next(
            p.value_text for p in gone.properties if p.prop_key == "eas:Calendar:MeetingStatus"
        )
        assert status == "5"  # stamped cancelled
    cancelled = [m for m in sent_for(parity, "Web meeting") if m.method == "CANCEL"]
    assert [m.sequence for m in cancelled] == [1]
    same_mail(parity, "Web meeting", "Phone meeting")


async def test_one_occurrence_of_a_meeting_is_changed_and_cancelled_as_the_iphone_does(
    parity: Meetings,
) -> None:
    phone_id = await parity.iphone.add("Calendar", phone_meeting("Phone series", weekly=True))
    parity.web_create("Web series", location="Room A", repeat=RepeatInput(kind="weekly"))
    # the Monday 10 March occurrence: a new title and an hour later
    await parity.iphone.change(
        "Calendar",
        phone_id,
        occurrence_edit(
            "2031-03-10T09:00:00.000Z",
            Subject="Special",
            StartTime="20310310T100000Z",
            EndTime="20310310T110000Z",
        ),
    )
    parity.web_edit(
        parity.mid("Web series"),
        {
            "title": "Special",
            "scope": "this",
            "start_time": time(10),
            "end_time": time(11),
            "occurrence": "20310310T090000Z",
        },
        instance="20310310T090000Z",
    )
    assert json.loads(parity.bag("Web series")["eas:Calendar:_exceptions"]) == json.loads(
        parity.bag("Phone series")["eas:Calendar:_exceptions"]
    )
    # the 17th is cancelled
    await parity.iphone.delete("Calendar", phone_id, instance_id="2031-03-17T09:00:00.000Z")
    parity.web_delete(parity.mid("Web series"), scope="this", instance="20310317T090000Z")
    # the web states the week's first day in the pattern (the phone sends none); nothing else does
    web_bag, phone_bag = parity.bag("Web series"), parity.bag("Phone series")
    for bag in (web_bag, phone_bag):
        rule = json.loads(bag["eas:Calendar:_recurrence"])
        rule.pop("first_day_of_week", None)
        bag["eas:Calendar:_recurrence"] = json.dumps(rule, sort_keys=True)
    assert web_bag == phone_bag
    phone = [m for m in sent_for(parity, "Phone series") if m.method == "CANCEL" or m.sequence > 0]
    web = [m for m in sent_for(parity, "Web series") if m.method == "CANCEL" or m.sequence > 0]
    assert web and [m[:3] for m in web] == [m[:3] for m in phone]
    recurrence_ids = lambda found: [  # noqa: E731
        line for m in found for line in m.lines if line.startswith("RECURRENCE-ID")
    ]
    assert recurrence_ids(web) == recurrence_ids(phone) and recurrence_ids(web)


@pytest.mark.parametrize(
    ("phone_response", "web_response", "partstat"),
    [(1, "accept", "ACCEPTED"), (2, "tentative", "TENTATIVE"), (3, "decline", "DECLINED")],
)
async def test_an_answer_is_stored_and_replied_as_the_iphones_meeting_response(
    parity: Meetings, phone_response: int, web_response: str, partstat: str
) -> None:
    """Two invitations from the same outside organizer: the iPhone answers one with a
    MeetingResponse (as iOS sends it), the web the other. The calendar copy, the request leaving the
    Inbox and the REPLY to the organizer are the same."""
    for uid, title in (("uid-phone-answer", "Phone invite"), ("uid-web-answer", "Web invite")):
        parity.world.deliver_request(
            uid=uid, summary=title, start="20310304T090000Z", end="20310304T100000Z"
        )
    inbox = {i.subject: i for i in (await parity.iphone.resync("Inbox")).added}
    await parity.iphone.respond(inbox["Phone invite"].server_id, phone_response)
    with session_scope(parity.server.factory) as session:
        (request,) = session.scalars(
            select(Item).where(
                Item.subject == "Web invite",
                Item.mailbox_id == parity.mailbox_id,
                Item.message_class.startswith("IPM.Schedule.Meeting"),
            )
        ).all()
        mid = request.mid
        result = answer_meeting(session, parity.mailbox_id, mid, web_response, send_reply=True)
        assert result.ok, result
    # the calendar copy: the same stored values (the title and the UID differ by construction)
    if web_response == "decline":
        assert parity.items("Phone invite", folder=SpecialFolder.CALENDAR) == []
        assert parity.items("Web invite", folder=SpecialFolder.CALENDAR) == []
    else:
        phone_copy = parity.bag_in("Phone invite", SpecialFolder.CALENDAR)
        web_copy = parity.bag_in("Web invite", SpecialFolder.CALENDAR)
        assert web_copy == phone_copy
    # the request has left the Inbox for Deleted Items, on both
    for title in ("Phone invite", "Web invite"):
        assert parity.items(title, folder=SpecialFolder.INBOX) == []
        (moved,) = [
            i
            for i in parity.items(title, folder=SpecialFolder.DELETED)
            if i.message_class.startswith("IPM.Schedule.Meeting")
        ]
        assert moved.is_read

    # the REPLY to the organizer: method, PARTSTAT, SEQUENCE, recipient and the VEVENT's lines
    def replies(title: str) -> list[Sent]:
        return [
            Sent(
                m.method, m.to, m.sequence, tuple(line.replace(title, "Invite") for line in m.lines)
            )
            for m in (shape(r) for r in parity.world.relayed() if r.method == "REPLY")
            if any(title in line for line in m.lines)
        ]

    assert replies("Web invite") == replies("Phone invite")
    (reply,) = replies("Web invite")
    assert reply.method == "REPLY" and any(f"PARTSTAT={partstat}" in line for line in reply.lines)


# --------------------------------------------------------------------------- #
# Answering an invitation, three ways: the iPhone's MeetingResponse, the Mac's
# AcceptItem / TentativelyAcceptItem / DeclineItem (MessageDisposition SendOnly) and the web's
# ``answer_meeting``, on three copies of one invitation. What is compared is what the three
# front-ends share: the calendar copy, the request leaving the Inbox (read, in Deleted Items),
# and the REPLY queued for the organizer. Left out, each because it is a difference that stays:
# the return value (CalendarId / ItemId / AnswerResult), what each front-end refuses and in which
# order, the targets each accepts, the comment's tidying (the tests here use a comment with
# nothing to tidy), the Mac's own copy of the answer (filed only when its disposition asks, and
# SendOnly asks for none), and a proposed new time (none here).
# --------------------------------------------------------------------------- #

PHONE, MAC, WEB = "Phone invite", "Mac invite", "Web invite"
_ANSWER_ELEMENTS = {
    "accept": "AcceptItem",
    "tentative": "TentativelyAcceptItem",
    "decline": "DeclineItem",
}
_PHONE_RESPONSE = {"accept": 1, "tentative": 2, "decline": 3}
_PARTSTAT = {"accept": "ACCEPTED", "tentative": "TENTATIVE", "decline": "DECLINED"}
#: The words an attendee sends with an answer: nothing in it for any front-end to tidy.
COMMENT = "Running ten minutes late, sorry"


def _deliver_three(*, parity: Meetings, rrule: str | None = None) -> None:
    for title in (PHONE, MAC, WEB):
        parity.world.deliver_request(
            uid=f"uid-{title.split()[0].lower()}-answer",
            summary=title,
            start="20310304T090000Z",
            end="20310304T100000Z",
            rrule=rrule,
        )


async def _mac_answer(parity: Meetings, item_id: str, response: str, *, comment: str = "") -> None:
    """The Mac's answer: CreateItem of the response object, SendOnly (no copy of the answer)."""
    element = _ANSWER_ELEMENTS[response]
    body = f'<t:Body BodyType="Text">{comment}</t:Body>' if comment else ""
    reply = await parity.world.mac.ews.call(
        f'<m:CreateItem MessageDisposition="SendOnly"><m:Items><t:{element}>'
        f'<t:ReferenceItemId Id="{item_id}"/>{body}</t:{element}></m:Items></m:CreateItem>'
    )
    (message,) = reply.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}CreateItemResponseMessage")
    assert message.get("ResponseClass") == "Success", message.findtext(f"{{{NS_M}}}ResponseCode")


async def _mac_request_id(parity: Meetings, title: str) -> str:
    (found,) = [
        i
        for i in await parity.world.mac.items("inbox")
        if i.subject == title and i.item_class.startswith("IPM.Schedule.Meeting")
    ]
    return found.item_id


def _web_answer(
    parity: Meetings, title: str, response: str, *, comment: str = "", instance: str = ""
) -> None:
    with session_scope(parity.server.factory) as session:
        (request,) = session.scalars(
            select(Item).where(
                Item.subject == title,
                Item.mailbox_id == parity.mailbox_id,
                Item.message_class.startswith("IPM.Schedule.Meeting"),
            )
        ).all()
        result = answer_meeting(
            session,
            parity.mailbox_id,
            request.mid,
            response,
            send_reply=True,
            comment=comment,
            instance=instance,
        )
        assert result.ok, result


async def _phone_answer(
    parity: Meetings,
    server_id: str,
    response: str,
    *,
    comment: str = "",
    folder: str = "Inbox",
    instance_id: str | None = None,
) -> None:
    """The iPhone's MeetingResponse; with a ``comment`` the XSD's SendResponse > Body, as a client
    that sends one writes it, and with ``instance_id`` (16.x) one occurrence."""
    request = Element("MeetingResponse", "MeetingResponse")
    entry = request.add(Element("MeetingResponse", "Request"))
    entry.add(Element("MeetingResponse", "UserResponse", text=str(_PHONE_RESPONSE[response])))
    entry.add(Element("MeetingResponse", "CollectionId", text=parity.iphone.folder_id(folder)))
    entry.add(Element("MeetingResponse", "RequestId", text=server_id))
    if instance_id is not None:
        entry.add(Element("MeetingResponse", "InstanceId", text=instance_id))
    if comment:
        send = entry.add(Element("MeetingResponse", "SendResponse"))
        body = send.add(Element("AirSyncBase", "Body"))
        body.add(Element("AirSyncBase", "Type", text="1"))
        body.add(Element("AirSyncBase", "Data", text=comment))
    answer = await parity.iphone.eas.send("MeetingResponse", request)
    result = answer.find("Result") if answer is not None else None
    status = result.find("Status") if result is not None else None
    assert status is not None and status.text == "1"


def _replies(parity: Meetings, title: str) -> list[tuple[Sent, str]]:
    """The REPLYs queued about ``title`` (title replaced by "Invite"), each with the plain text
    of the mail that carries it."""
    found = []
    for mail in parity.world.relayed():
        if mail.method != "REPLY" or not any(title in line for line in mail.lines("SUMMARY")):
            continue
        part = next(p for p in mail.headers.walk() if p.get_content_type() == "text/plain")
        payload = part.get_payload(decode=True)
        assert isinstance(payload, bytes)
        text = payload.decode().replace(title, "Invite")
        found.append(
            (
                Sent(
                    mail.method,
                    tuple(sorted(mail.to)),
                    mail.sequence,
                    tuple(line.replace(title, "Invite") for line in shape(mail).lines),
                ),
                text,
            )
        )
    return found


def _request_left_the_inbox(parity: Meetings, title: str) -> None:
    assert parity.items(title, folder=SpecialFolder.INBOX) == []
    (moved,) = [
        i
        for i in parity.items(title, folder=SpecialFolder.DELETED)
        if i.message_class.startswith("IPM.Schedule.Meeting")
    ]
    assert moved.is_read


@pytest.mark.parametrize("response", ["accept", "tentative", "decline"])
@pytest.mark.parametrize("comment", ["", COMMENT])
async def test_the_mac_and_the_web_answer_as_the_iphones_meeting_response_does(
    parity: Meetings, response: str, comment: str
) -> None:
    _deliver_three(parity=parity)
    inbox = {i.subject: i for i in (await parity.iphone.resync("Inbox")).added}
    await _phone_answer(parity, inbox[PHONE].server_id, response, comment=comment)
    await _mac_answer(parity, await _mac_request_id(parity, MAC), response, comment=comment)
    _web_answer(parity, WEB, response, comment=comment)

    for title in (PHONE, MAC, WEB):
        _request_left_the_inbox(parity, title)
    if response == "decline":
        for title in (PHONE, MAC, WEB):
            assert parity.items(title, folder=SpecialFolder.CALENDAR) == []
    else:
        phone_copy = parity.bag_in(PHONE, SpecialFolder.CALENDAR)
        assert parity.bag_in(MAC, SpecialFolder.CALENDAR) == phone_copy
        assert parity.bag_in(WEB, SpecialFolder.CALENDAR) == phone_copy
    (phone_reply,) = _replies(parity, PHONE)
    assert _replies(parity, MAC) == [phone_reply]
    assert _replies(parity, WEB) == [phone_reply]
    lines = phone_reply[0].lines
    assert any(f"PARTSTAT={_PARTSTAT[response]}" in line for line in lines)
    if comment:
        assert f"COMMENT:{COMMENT}".replace(",", "\\,") in lines
        assert phone_reply[1].rstrip().endswith(COMMENT)
    else:
        assert not any(line.startswith("COMMENT") for line in lines)


@pytest.mark.parametrize("response", ["accept", "tentative", "decline"])
@pytest.mark.parametrize("comment", ["", COMMENT])
async def test_an_occurrence_is_answered_by_the_mac_and_the_web_as_by_the_iphone(
    parity: Meetings, response: str, comment: str
) -> None:
    """The same series on three copies; each is accepted as a whole (by the phone, so the setup is
    one thing), then ONE occurrence (Tuesday 11 March) is answered by a different front-end."""
    _deliver_three(parity=parity, rrule="FREQ=WEEKLY;COUNT=4")
    inbox = {i.subject: i for i in (await parity.iphone.resync("Inbox")).added}
    copies = {}
    for title in (PHONE, MAC, WEB):
        copies[title] = await parity.iphone.respond(inbox[title].server_id, 1)
        assert copies[title]["Status"] == "1"
    before = {title: len(_replies(parity, title)) for title in (PHONE, MAC, WEB)}
    assert set(before.values()) == {1}

    # the iPhone: a MeetingResponse on the calendar copy naming the occurrence (16.x)
    await _phone_answer(
        parity,
        copies[PHONE]["CalendarId"],
        response,
        comment=comment,
        folder="Calendar",
        instance_id="2031-03-11T09:00:00.000Z",
    )
    # the Mac: the occurrence's own ItemId (GetItem of the second occurrence)
    series = await parity.world.mac.item("calendar", MAC)
    occurrence = occurrence_item(await mac_occurrence(parity.world.mac, series, 2))
    await _mac_answer(parity, occurrence.item_id, response, comment=comment)
    # the web: the calendar copy and the occurrence's key
    with session_scope(parity.server.factory) as session:
        (web_copy,) = [
            i
            for i in session.scalars(
                select(Item).where(Item.subject == WEB, Item.mailbox_id == parity.mailbox_id)
            )
            if i.message_class.startswith("IPM.Appointment")
        ]
        result = answer_meeting(
            session,
            parity.mailbox_id,
            web_copy.mid,
            response,
            send_reply=True,
            comment=comment,
            instance="20310311T090000Z",
        )
        assert result.ok, result

    # the stored series: the same exception (the answer on that occurrence), nothing else moved
    phone_bag = parity.bag_in(PHONE, SpecialFolder.CALENDAR)
    assert json.loads(phone_bag["eas:Calendar:_exceptions"])  # the answer is on the occurrence
    for title in (MAC, WEB):
        assert parity.bag_in(title, SpecialFolder.CALENDAR) == phone_bag
    # the REPLY for the occurrence (the series' own answer came before it)
    phone_replies = _replies(parity, PHONE)
    assert len(phone_replies) == 2
    for title in (MAC, WEB):
        assert _replies(parity, title) == phone_replies
    lines = phone_replies[1][0].lines
    assert any(line.startswith("RECURRENCE-ID") and "20310311T090000" in line for line in lines)
    assert any(f"PARTSTAT={_PARTSTAT[response]}" in line for line in lines)


def _change_numbers(parity: Meetings, title: str, copy_mid: int) -> tuple[int, int]:
    """``(the request's, the calendar copy's)`` change number after an answer; for a declined
    meeting the copy is gone, and its number is that of the tombstone its removal left."""
    with session_scope(parity.server.factory) as session:
        (request,) = session.scalars(
            select(Item).where(
                Item.subject == title,
                Item.mailbox_id == parity.mailbox_id,
                Item.message_class.startswith("IPM.Schedule.Meeting"),
            )
        ).all()
        copy = session.scalar(select(Item).where(Item.mid == copy_mid))
        if copy is not None:
            return request.change_number, copy.change_number
        tombstone = session.scalar(
            select(ItemTombstone).where(
                ItemTombstone.mailbox_id == parity.mailbox_id, ItemTombstone.mid == copy_mid
            )
        )
        assert tombstone is not None
        return request.change_number, tombstone.change_number


@pytest.mark.parametrize("response", ["accept", "tentative", "decline"])
async def test_every_answer_moves_the_request_before_it_writes_the_calendar(
    parity: Meetings, response: str
) -> None:
    """Share1-10 Q6: whichever front-end answers (the iPhone, the Mac, the web), the request is
    moved to Deleted Items FIRST and the calendar copy written after, so the request's change
    number is the lower of the two. (Only the order of two internal change counters; no client
    depends on it. The Mac used to write the calendar first.)"""
    _deliver_three(parity=parity)
    inbox = {i.subject: i for i in (await parity.iphone.resync("Inbox")).added}
    # the copy each invitation placed on arrival: an answer refreshes it, or (decline) removes it
    mids = {
        title: parity.items(title, folder=SpecialFolder.CALENDAR)[0].mid
        for title in (PHONE, MAC, WEB)
    }
    await _phone_answer(parity, inbox[PHONE].server_id, response)
    await _mac_answer(parity, await _mac_request_id(parity, MAC), response)
    _web_answer(parity, WEB, response)
    for title in (PHONE, MAC, WEB):
        request_cn, copy_cn = _change_numbers(parity, title, mids[title])
        assert request_cn < copy_cn, (title, request_cn, copy_cn)
