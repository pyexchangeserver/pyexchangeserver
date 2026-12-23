"""EAS SmartForward / SmartReply / SendMail request handling.

* SmartForward of a calendar item: the 16.x ``Forwardees`` + ``airsyncbase:Body`` form (no
  MIME) is composed by the server (it used to be Status 103); the classic Mime form gets the
  appointment attached ([MS-ASCMD] 2.2.1.19); an InstanceId that names nothing is 146 / 150; the
  invalid combinations are 178 / 179.
* Request-validation codes: 106 (an id that cannot be parsed), 105 (a combination of ids that
  cannot be), 107 (MIME that is no message), 103 (a ClientId over the schema's 40 characters).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from email import message_from_bytes
from email.message import EmailMessage
from email.policy import default as default_policy
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

CAROL = "carol@remote.example"
DAVE = "dave@remote.example"
BOB = "bob@remote.example"
SERIES_START, SERIES_END = "20260713T090000Z", "20260713T093000Z"  # a Monday
SECOND_MONDAY = "2026-07-20T09:00:00.000Z"
NOT_AN_OCCURRENCE = "2026-07-21T09:00:00.000Z"  # a Tuesday


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _phone(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _text(element: Element | None, *tags: str) -> str:
    assert element is not None
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    assert node.text is not None
    return node.text


def _status_of(response: Element | None) -> str | None:
    """The Status of a ComposeMail answer; None for the empty 200 of a success."""
    return None if response is None else _text(response, "Status")


def _folder_fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
    with session_scope(factory) as session:
        fid = session.scalar(select(Folder.fid).where(Folder.special_role == role.value))
        assert fid is not None
        return str(fid)


def _mail(subject: str = "Original") -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob <bob@example.net>"
    msg["To"] = "alice@example.com"
    msg["Subject"] = subject
    msg.set_content("the original")
    return msg.as_bytes()


def _deliver_mail(factory: sessionmaker[Session], subject: str = "Original") -> tuple[str, str]:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, _mail(subject))
        return str(item.folder.fid), str(item.mid)


async def _add_event(
    factory: sessionmaker[Session],
    client: TestClient,
    subject: str,
    *,
    recurring: bool = False,
    attendee: str | None = None,
    all_day: bool = False,
    client_id: str = "cli-ev",
) -> tuple[str, str]:
    """A phone adds an appointment to its Calendar; return ``(Calendar fid, mid)``."""
    fid = _folder_fid(factory, SpecialFolder.CALENDAR)
    phone = _phone(client)
    key = _text(await phone.sync(fid, "0"), "SyncKey")
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text=subject))
    app.add(Element("Calendar", "StartTime", text="20260713T000000Z" if all_day else SERIES_START))
    app.add(Element("Calendar", "EndTime", text="20260714T000000Z" if all_day else SERIES_END))
    app.add(Element("Calendar", "AllDayEvent", text="1" if all_day else "0"))
    app.add(Element("Calendar", "Location", text="Room 1"))
    app.add(Element("Calendar", "UID", text=f"uid-{client_id}"))
    if attendee is not None:
        people = app.add(Element("Calendar", "Attendees"))
        one = people.add(Element("Calendar", "Attendee"))
        one.add(Element("Calendar", "Email", text=attendee))
        one.add(Element("Calendar", "Name", text="Guest"))
        one.add(Element("Calendar", "AttendeeType", text="1"))
    if recurring:
        rec = app.add(Element("Calendar", "Recurrence"))
        rec.add(Element("Calendar", "Type", text="1"))  # weekly
        rec.add(Element("Calendar", "Interval", text="1"))
        rec.add(Element("Calendar", "DayOfWeek", text="2"))  # Monday
        rec.add(Element("Calendar", "Occurrences", text="10"))
    added = await phone.sync_add(fid, key, client_id, app)
    return fid, _text(added, "Responses", "Add", "ServerId")


def _smart_forward(
    *,
    folder_id: str,
    item_id: str | None,
    client_id: str,
    instance_id: str | None = None,
    long_id: str | None = None,
    mime: bytes | None = None,
    forwardees: list[tuple[str, str]] | None = None,
    body: tuple[str, str] | None = None,
    extras: tuple[Element, ...] = (),
) -> Element:
    request = Element("ComposeMail", "SmartForward")
    request.add(Element("ComposeMail", "ClientId", text=client_id))
    source = request.add(Element("ComposeMail", "Source"))
    if folder_id:
        source.add(Element("ComposeMail", "FolderId", text=folder_id))
    if item_id is not None:
        source.add(Element("ComposeMail", "ItemId", text=item_id))
    if long_id is not None:
        source.add(Element("ComposeMail", "LongId", text=long_id))
    if instance_id is not None:
        source.add(Element("ComposeMail", "InstanceId", text=instance_id))
    for extra in extras:
        request.add(extra)
    if mime is not None:
        request.add(Element("ComposeMail", "Mime", data=mime))
    if forwardees is not None:
        container = request.add(Element("ComposeMail", "Forwardees"))
        for name, email in forwardees:
            person = container.add(Element("ComposeMail", "Forwardee"))
            person.add(Element("ComposeMail", "Email", text=email))
            if name:
                person.add(Element("ComposeMail", "Name", text=name))
    if body is not None:
        node = request.add(Element("AirSyncBase", "Body"))
        node.add(Element("AirSyncBase", "Type", text=body[0]))
        node.add(Element("AirSyncBase", "Data", text=body[1]))
    return request


def _sent_to(factory: sessionmaker[Session], address: str):  # noqa: ANN202
    """The parsed outbound message addressed to ``address`` (queued for the relay)."""
    with session_scope(factory) as session:
        for row in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)):
            if address in json.loads(row.envelope_to) and row.client_id is not None:
                return message_from_bytes(row.mime_blob, policy=default_policy)
    return None


def _ics_props(text: str) -> dict[str, str]:
    """A VCALENDAR's first VEVENT as ``{NAME: value}`` (parameters dropped from the name, repeated
    names joined with a newline) -- raw enough to see exactly what was written."""
    unfolded = text.replace("\r\n ", "").replace("\r\n", "\n")
    props: dict[str, str] = {}
    inside = False
    for line in unfolded.split("\n"):
        if line == "BEGIN:VEVENT":
            inside = True
        elif line == "END:VEVENT":
            break
        elif inside and ":" in line:
            head, value = line.split(":", 1)
            name = head.split(";", 1)[0]
            props[name] = f"{props[name]}\n{value}" if name in props else value
    return props


def _ics_of(message) -> tuple[str, dict[str, str]]:  # noqa: ANN001
    """``(METHOD, VEVENT properties)`` of the invite.ics attachment of a message."""
    for part in message.walk():
        if part.get_filename() == "invite.ics":
            assert part.get_content_type() == "text/calendar"
            assert part.get_content_disposition() == "attachment"
            return part.get_param("method"), _ics_props(part.get_content())
    raise AssertionError("no invite.ics attached")


def _has_ics(message) -> bool:  # noqa: ANN001
    return any(part.get_filename() == "invite.ics" for part in message.walk())


# --------------------------------------------------------------------------- #
# The Forwardees + Body form
# --------------------------------------------------------------------------- #


async def test_forwardees_form_forwards_a_plain_appointment(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(
        folder_id=fid,
        item_id=mid,
        client_id="fw-1",
        forwardees=[("Carol C", CAROL), ("", DAVE)],
        body=("1", "Please come along."),
    )

    response = await _phone(client).send("SmartForward", request)

    assert response is None  # an empty 200: sent
    message = _sent_to(factory, CAROL)
    assert message is not None
    assert [a.addr_spec for a in message["To"].addresses] == [CAROL, DAVE]
    assert message["To"].addresses[0].display_name == "Carol C"
    assert message["From"].addresses[0].addr_spec == "alice@example.com"
    assert message["Subject"] == "FW: Planning"
    assert message.get_body(preferencelist=("plain",)).get_content().strip() == "Please come along."
    method, event = _ics_of(message)
    assert method == "PUBLISH"  # not a meeting: nobody to answer
    assert event["SUMMARY"] == "Planning"
    assert event["DTSTART"] == SERIES_START and event["DTEND"] == SERIES_END
    assert event["LOCATION"] == "Room 1"
    assert event["ORGANIZER"].endswith("alice@example.com")  # the forwarder is not forging anyone
    with session_scope(factory) as session:  # ... and a copy is filed in Sent Items
        sent = session.scalar(select(Folder).where(Folder.special_role == SpecialFolder.SENT.value))
        assert sent is not None
        copies = session.scalars(select(Item).where(Item.folder_id == sent.id)).all()
        assert [c.subject for c in copies] == ["FW: Planning"]


async def test_forwardees_form_forwards_a_meeting_as_a_request(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Review", attendee=BOB)
    request = _smart_forward(folder_id=fid, item_id=mid, client_id="fw-2", forwardees=[("", CAROL)])
    assert await _phone(client).send("SmartForward", request) is None

    message = _sent_to(factory, CAROL)
    assert message is not None
    method, event = _ics_of(message)
    assert method == "REQUEST"
    assert event["ORGANIZER"].endswith("alice@example.com")
    assert BOB in event["ATTENDEE"]  # the invitees it already had


async def test_forwardees_form_forwards_one_occurrence(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Weekly sync", recurring=True)
    request = _smart_forward(
        folder_id=fid,
        item_id=mid,
        client_id="fw-3",
        instance_id=SECOND_MONDAY,
        forwardees=[("", CAROL)],
        body=("2", "<html><body><p>Join <b>us</b></p></body></html>"),
    )
    assert await _phone(client).send("SmartForward", request) is None

    message = _sent_to(factory, CAROL)
    assert message is not None
    method, event = _ics_of(message)
    assert event["RECURRENCE-ID"] == "20260720T090000Z"  # this occurrence, not the series
    assert event["DTSTART"] == "20260720T090000Z"
    assert "RRULE" not in event
    assert "Join" in message.get_body(preferencelist=("plain",)).get_content()
    assert "<b>" not in message.get_body(preferencelist=("plain",)).get_content()


async def test_forwardees_form_forwards_the_whole_series_without_an_instance(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Weekly sync", recurring=True)
    request = _smart_forward(folder_id=fid, item_id=mid, client_id="fw-4", forwardees=[("", CAROL)])
    assert await _phone(client).send("SmartForward", request) is None
    method, event = _ics_of(_sent_to(factory, CAROL))
    assert "FREQ=WEEKLY" in event["RRULE"]
    assert "RECURRENCE-ID" not in event


@pytest.mark.parametrize("instance_id", [SECOND_MONDAY, None], ids=["by its day", "as an item"])
async def test_forwarding_a_single_day_of_a_series_says_which_day_it_is(
    eas: Fixture, instance_id: str | None
) -> None:
    """Alice is invited to one Monday of Bob's series. Without the day's name, Carol would be
    invited to, and would answer for, all of it."""
    factory, client = eas
    day, bob = "20260720T090000Z", Party(email=BOB, name="Bob")
    vcalendar = build_vcalendar(
        uid="weekly@remote.example",
        dtstamp="20260701T090000Z",
        dtstart="20260720T140000Z",
        dtend="20260720T150000Z",
        summary="Weekly sync",
        organizer=bob,
        attendees=[Party(email="alice@example.com", name="Alice")],
        recurrence_id=day,
    )
    invitation = build_meeting_email(
        organizer=bob,
        attendees=[Party(email="alice@example.com", name="Alice")],
        subject="Weekly sync",
        vcalendar=vcalendar,
        method="REQUEST",
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, invitation)
        held = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert held is not None
        fid, mid = str(held.folder.fid), str(held.mid)
    request = _smart_forward(
        folder_id=fid,
        item_id=mid,
        client_id="fw-6",
        instance_id=instance_id,
        forwardees=[("", CAROL)],
    )
    assert await _phone(client).send("SmartForward", request) is None
    method, event = _ics_of(_sent_to(factory, CAROL))
    assert (method, event["UID"]) == ("REQUEST", "weekly@remote.example")
    assert event["RECURRENCE-ID"] == day
    assert event["DTSTART"] == "20260720T140000Z"


async def test_forwardees_form_forwards_an_all_day_event_as_dates(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Holiday", all_day=True)
    request = _smart_forward(folder_id=fid, item_id=mid, client_id="fw-5", forwardees=[("", CAROL)])
    assert await _phone(client).send("SmartForward", request) is None
    message = _sent_to(factory, CAROL)
    for part in message.walk():
        if part.get_filename() == "invite.ics":
            text = part.get_content()
            assert "DTSTART;VALUE=DATE:20260713" in text
            assert "DTEND;VALUE=DATE:20260714" in text


async def test_forwardees_resolve_by_long_id(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(
        folder_id="",
        item_id=None,
        long_id=f"{fid}:{mid}",
        client_id="fw-6",
        forwardees=[("", CAROL)],
    )
    assert await _phone(client).send("SmartForward", request) is None
    assert _has_ics(_sent_to(factory, CAROL))


async def test_repeating_a_forwardees_client_id_is_message_previously_sent(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(folder_id=fid, item_id=mid, client_id="fw-7", forwardees=[("", CAROL)])
    assert await _phone(client).send("SmartForward", request) is None
    again = await _phone(client).send("SmartForward", request)
    assert _status_of(again) == "118"


async def test_an_invalid_account_id_still_sends_and_then_says_166(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(
        folder_id=fid,
        item_id=mid,
        client_id="fw-8",
        forwardees=[("", CAROL)],
        extras=(Element("ComposeMail", "AccountId", text="elsewhere"),),
    )
    assert _status_of(await _phone(client).send("SmartForward", request)) == "166"
    assert _sent_to(factory, CAROL) is not None


# --------------------------------------------------------------------------- #
# 178 / 179 and the other statuses of the Forwardees form
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "extra",
    [
        Element("ComposeMail", "SaveInSentItems"),
        Element("ComposeMail", "ReplaceMime"),
        Element("RightsManagement", "TemplateID", text="t"),
    ],
)
async def test_forwardees_with_another_forbidden_element_is_178(
    eas: Fixture, extra: Element
) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(
        folder_id=fid, item_id=mid, client_id="x1", forwardees=[("", CAROL)], extras=(extra,)
    )
    assert _status_of(await _phone(client).send("SmartForward", request)) == "178"
    assert _sent_to(factory, CAROL) is None


async def test_forwardees_with_mime_is_178(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(
        folder_id=fid, item_id=mid, client_id="x2", forwardees=[("", CAROL)], mime=_mail("fw")
    )
    assert _status_of(await _phone(client).send("SmartForward", request)) == "178"


async def test_body_with_mime_is_178(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(
        folder_id=fid, item_id=mid, client_id="x3", body=("1", "hi"), mime=_mail("fw")
    )
    assert _status_of(await _phone(client).send("SmartForward", request)) == "178"


async def test_forwardees_aimed_at_a_mail_is_179(eas: Fixture) -> None:
    """Valid "only when forwarding a calendar item" ([MS-ASCMD] 2.2.3.169)."""
    factory, client = eas
    fid, mid = _deliver_mail(factory)
    request = _smart_forward(folder_id=fid, item_id=mid, client_id="x4", forwardees=[("", CAROL)])
    assert _status_of(await _phone(client).send("SmartForward", request)) == "179"
    assert _sent_to(factory, CAROL) is None


@pytest.mark.parametrize(
    "forwardees",
    [
        [],  # a Forwardees element holding no Forwardee
        [("", "")],  # a Forwardee without an address
        [("", "not an address")],
        [("", "a@b"), ("", "two words@x.example")],
    ],
)
async def test_unreadable_forwardees_are_179(
    eas: Fixture, forwardees: list[tuple[str, str]]
) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(folder_id=fid, item_id=mid, client_id="x5", forwardees=forwardees)
    assert _status_of(await _phone(client).send("SmartForward", request)) == "179"


async def test_a_body_that_is_not_text_or_html_is_179(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(
        folder_id=fid, item_id=mid, client_id="x6", forwardees=[("", CAROL)], body=("4", "MIME")
    )
    assert _status_of(await _phone(client).send("SmartForward", request)) == "179"


async def test_a_body_with_nobody_to_send_it_to_is_119(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(folder_id=fid, item_id=mid, client_id="x7", body=("1", "hello?"))
    assert _status_of(await _phone(client).send("SmartForward", request)) == "119"


async def test_forwardees_of_an_item_that_is_gone_is_150(eas: Fixture) -> None:
    factory, client = eas
    fid, _mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(
        folder_id=fid, item_id="987654", client_id="x8", forwardees=[("", CAROL)]
    )
    assert _status_of(await _phone(client).send("SmartForward", request)) == "150"


# --------------------------------------------------------------------------- #
# The classic Mime form: the appointment goes along (S17_TC03)
# --------------------------------------------------------------------------- #


def _forward_mime(subject: str = "FW: Planning") -> bytes:
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["To"] = CAROL
    msg["Subject"] = subject
    msg.set_content("FYI")
    return msg.as_bytes()


async def test_smart_forward_of_an_appointment_attaches_it(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(folder_id=fid, item_id=mid, client_id="m1", mime=_forward_mime())
    assert await _phone(client).send("SmartForward", request) is None
    message = _sent_to(factory, CAROL)
    assert message is not None
    method, event = _ics_of(message)
    assert event["SUMMARY"] == "Planning"
    assert message.get_body(preferencelist=("plain",)).get_content().strip() == "FYI"


async def test_replace_mime_leaves_the_clients_message_alone(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(
        folder_id=fid,
        item_id=mid,
        client_id="m2",
        mime=_forward_mime(),
        extras=(Element("ComposeMail", "ReplaceMime"),),
    )
    assert await _phone(client).send("SmartForward", request) is None
    assert not _has_ics(_sent_to(factory, CAROL))


async def test_smart_forward_of_a_mail_attaches_no_calendar_item(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = _deliver_mail(factory)
    request = _smart_forward(folder_id=fid, item_id=mid, client_id="m3", mime=_forward_mime())
    assert await _phone(client).send("SmartForward", request) is None
    assert not _has_ics(_sent_to(factory, CAROL))


async def test_a_calendar_part_the_client_already_sent_is_not_duplicated(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    mine = EmailMessage()
    mine["From"] = "alice@example.com"
    mine["To"] = CAROL
    mine["Subject"] = "FW: Planning"
    mine.set_content("see invite")
    mine.add_attachment(
        b"BEGIN:VCALENDAR\r\nEND:VCALENDAR\r\n",
        maintype="text",
        subtype="calendar",
        filename="mine.ics",
    )
    request = _smart_forward(folder_id=fid, item_id=mid, client_id="m4", mime=mine.as_bytes())
    assert await _phone(client).send("SmartForward", request) is None
    names = [p.get_filename() for p in _sent_to(factory, CAROL).walk() if p.get_filename()]
    assert names == ["mine.ics"]


async def test_smart_forward_of_one_occurrence_attaches_that_occurrence(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Weekly sync", recurring=True)
    request = _smart_forward(
        folder_id=fid, item_id=mid, client_id="m5", instance_id=SECOND_MONDAY, mime=_forward_mime()
    )
    assert await _phone(client).send("SmartForward", request) is None
    _method, event = _ics_of(_sent_to(factory, CAROL))
    assert event["RECURRENCE-ID"] == "20260720T090000Z"


# --------------------------------------------------------------------------- #
# InstanceId against the item: 146 / 150
# --------------------------------------------------------------------------- #


async def test_forwarding_an_occurrence_of_something_that_does_not_recur_is_146(
    eas: Fixture,
) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Planning")
    request = _smart_forward(
        folder_id=fid, item_id=mid, client_id="i1", instance_id=SECOND_MONDAY, mime=_forward_mime()
    )
    assert _status_of(await _phone(client).send("SmartForward", request)) == "146"
    assert _sent_to(factory, CAROL) is None


async def test_forwarding_an_instance_that_is_no_occurrence_is_150(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Weekly sync", recurring=True)
    for instance in (NOT_AN_OCCURRENCE, "2026-07-27T09:30:00.000Z", "2027-07-19T09:00:00.000Z"):
        request = _smart_forward(
            folder_id=fid, item_id=mid, client_id="i2", instance_id=instance, mime=_forward_mime()
        )
        assert _status_of(await _phone(client).send("SmartForward", request)) == "150", instance
    assert _sent_to(factory, CAROL) is None


async def test_a_real_occurrence_is_forwarded(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = await _add_event(factory, client, "Weekly sync", recurring=True)
    request = _smart_forward(
        folder_id=fid, item_id=mid, client_id="i3", instance_id=SECOND_MONDAY, mime=_forward_mime()
    )
    assert await _phone(client).send("SmartForward", request) is None


async def test_smart_reply_leaves_an_instance_of_a_mail_alone(eas: Fixture) -> None:
    """The spec gives SmartReply no 146; an InstanceId on a reply to a plain mail still relays."""
    factory, client = eas
    fid, mid = _deliver_mail(factory)
    reply = Element("ComposeMail", "SmartReply")
    reply.add(Element("ComposeMail", "ClientId", text="r1"))
    source = reply.add(Element("ComposeMail", "Source"))
    source.add(Element("ComposeMail", "FolderId", text=fid))
    source.add(Element("ComposeMail", "ItemId", text=mid))
    source.add(Element("ComposeMail", "InstanceId", text=SECOND_MONDAY))
    reply.add(Element("ComposeMail", "Mime", data=_forward_mime("RE: Original")))
    assert await _phone(client).send("SmartReply", reply) is None


# --------------------------------------------------------------------------- #
# Codes 106 / 105 / 107 / 103
# --------------------------------------------------------------------------- #


async def test_an_item_id_that_is_no_id_is_106_not_150(eas: Fixture) -> None:
    factory, client = eas
    fid, _mid = _deliver_mail(factory)
    for bad in ("not-an-id", "12:34", "1.5"):
        request = _smart_forward(folder_id=fid, item_id=bad, client_id="v1", mime=_forward_mime())
        assert _status_of(await _phone(client).send("SmartForward", request)) == "106", bad
    # ... while a well-formed id that names nothing stays 150.
    request = _smart_forward(folder_id=fid, item_id="987654", client_id="v1", mime=_forward_mime())
    assert _status_of(await _phone(client).send("SmartForward", request)) == "150"


async def test_a_long_id_that_is_no_id_is_106_and_one_that_names_nothing_150(eas: Fixture) -> None:
    factory, client = eas
    for bad in ("garbage", "1:", ":2", "a:b"):
        request = _smart_forward(
            folder_id="", item_id=None, long_id=bad, client_id="v2", mime=_forward_mime()
        )
        assert _status_of(await _phone(client).send("SmartForward", request)) == "106", bad
    request = _smart_forward(
        folder_id="", item_id=None, long_id="1:987654", client_id="v2", mime=_forward_mime()
    )
    assert _status_of(await _phone(client).send("SmartForward", request)) == "150"


async def test_a_long_id_source_resolves_for_a_reply_too(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = _deliver_mail(factory)
    request = _smart_forward(
        folder_id="", item_id=None, long_id=f"{fid}:{mid}", client_id="v3", mime=_forward_mime()
    )
    assert await _phone(client).send("SmartForward", request) is None


async def test_long_id_with_item_id_or_folder_id_is_105(eas: Fixture) -> None:
    factory, client = eas
    fid, mid = _deliver_mail(factory)
    both = _smart_forward(
        folder_id="", item_id=mid, long_id=f"{fid}:{mid}", client_id="v4", mime=_forward_mime()
    )
    assert _status_of(await _phone(client).send("SmartForward", both)) == "105"
    with_folder = _smart_forward(
        folder_id=fid, item_id=None, long_id=f"{fid}:{mid}", client_id="v4", mime=_forward_mime()
    )
    assert _status_of(await _phone(client).send("SmartForward", with_folder)) == "105"


async def test_an_instance_id_with_nothing_to_apply_it_to_is_105(eas: Fixture) -> None:
    factory, client = eas
    fid, _mid = _deliver_mail(factory)
    request = _smart_forward(
        folder_id=fid, item_id=None, instance_id=SECOND_MONDAY, client_id="v5", mime=_forward_mime()
    )
    assert _status_of(await _phone(client).send("SmartForward", request)) == "105"
    # ... but a malformed InstanceId is still 104 first (S18_TC03).
    bad = _smart_forward(
        folder_id=fid, item_id=None, instance_id="yesterday", client_id="v5", mime=_forward_mime()
    )
    assert _status_of(await _phone(client).send("SmartForward", bad)) == "104"


@pytest.mark.parametrize(
    "junk", [b"this is not a mail at all", b"\r\n\r\njust a body", b"\x00\x01\x02"]
)
async def test_mime_with_no_header_at_all_is_107(eas: Fixture, junk: bytes) -> None:
    _factory, client = eas
    request = Element("ComposeMail", "SendMail")
    request.add(Element("ComposeMail", "ClientId", text="j1"))
    request.add(Element("ComposeMail", "Mime", data=junk))
    assert _status_of(await _phone(client).send("SendMail", request)) == "107"


async def test_a_real_message_with_no_recipient_is_still_119(eas: Fixture) -> None:
    _factory, client = eas
    msg = EmailMessage()
    msg["From"] = "alice@example.com"
    msg["Subject"] = "to nobody"
    msg.set_content("x")
    request = Element("ComposeMail", "SendMail")
    request.add(Element("ComposeMail", "ClientId", text="j2"))
    request.add(Element("ComposeMail", "Mime", data=msg.as_bytes()))
    assert _status_of(await _phone(client).send("SendMail", request)) == "119"


async def test_a_client_id_over_forty_characters_is_103(eas: Fixture) -> None:
    factory, client = eas
    for command in ("SendMail", "SmartForward"):
        request = Element("ComposeMail", command)
        request.add(Element("ComposeMail", "ClientId", text="c" * 41))
        if command == "SmartForward":
            fid, mid = _deliver_mail(factory)
            source = request.add(Element("ComposeMail", "Source"))
            source.add(Element("ComposeMail", "FolderId", text=fid))
            source.add(Element("ComposeMail", "ItemId", text=mid))
        request.add(Element("ComposeMail", "Mime", data=_forward_mime()))
        assert _status_of(await _phone(client).send(command, request)) == "103", command
    assert _sent_to(factory, CAROL) is None


async def test_a_client_id_of_exactly_forty_characters_is_fine(eas: Fixture) -> None:
    factory, client = eas
    request = Element("ComposeMail", "SendMail")
    request.add(Element("ComposeMail", "ClientId", text="c" * 40))
    request.add(Element("ComposeMail", "Mime", data=_forward_mime()))
    assert await _phone(client).send("SendMail", request) is None
    assert _sent_to(factory, CAROL) is not None
