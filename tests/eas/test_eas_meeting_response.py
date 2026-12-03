"""Inbound iMIP -> MeetingRequest surfacing and the MeetingResponse command."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.email import serialize_email
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.meetings import make_meeting
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import create_item, folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _child(element: Element, *tags: str) -> Element:
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _text(element: Element, tag: str) -> str:
    value = _child(element, tag).text
    assert value is not None
    return value


def _fid(factory: sessionmaker[Session], role: SpecialFolder) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == role.value
            )
        )
        assert fid is not None
        return str(fid)


#: The invite's notes (DESCRIPTION): what the calendar copy shows. The mail body around the .ics
#: ("Meeting request: Design review") is a notification, not the notes
#: ([MS-OXCICAL] 2.1.3.1.1.20.11).
INVITE_NOTES = "Agenda: design review"


def _invite_mime(uid: str = "ext-uid-1", *, sequence: int = 0, method: str = "REQUEST") -> bytes:
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email="alice@example.com", name="Alice")
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Design review",
        organizer=organizer,
        attendees=[alice],
        location="Zoom",
        description=INVITE_NOTES,
        sequence=sequence,
        method=method,
    )
    return build_meeting_email(
        organizer=organizer,
        attendees=[alice],
        subject="Design review",
        vcalendar=vcalendar,
        method=method,
    )


def _invite_mime_with_body(uid: str, body_text: str) -> bytes:
    """Like :func:`_invite_mime`/``build_meeting_email`` but with a caller-chosen
    body: the invite's DESCRIPTION (what the calendar copy shows) and the same text as the plain
    mail body. This tiny local builder exists only to give a re-sent invite a body
    distinguishable from the original, for the body-refresh test below.
    """
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email="alice@example.com", name="Alice")
    vcalendar = build_vcalendar(
        uid=uid,
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Design review",
        organizer=organizer,
        attendees=[alice],
        location="Zoom",
        description=body_text,
        method="REQUEST",
    )
    message = EmailMessage()
    message["From"] = f"{organizer.name} <{organizer.email}>"
    message["To"] = alice.email
    message["Subject"] = "Design review"
    message.set_content(body_text)
    message.add_alternative(vcalendar, subtype="calendar", params={"method": "REQUEST"})
    return message.as_bytes()


def _deliver_invite(
    factory: sessionmaker[Session],
    uid: str = "ext-uid-1",
    *,
    sequence: int = 0,
    method: str = "REQUEST",
) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _invite_mime(uid, sequence=sequence, method=method))


def _deliver_invite_with_body(factory: sessionmaker[Session], uid: str, body_text: str) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _invite_mime_with_body(uid, body_text))


async def test_inbound_invite_becomes_meeting_request(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory)

    # Stored as a meeting request with the calendar fields stashed for the response.
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.subject == "Design review"))
        assert item is not None
        assert item.message_class == "IPM.Schedule.Meeting.Request"
        props = {p.prop_key: p.value_text for p in item.properties}
        assert props["eas:Calendar:StartTime"] == "20260720T160000Z"
        assert props["eas:Calendar:OrganizerEmail"] == "carol@remote.example"
        assert props["eas:Calendar:UID"] == "ext-uid-1"

    # EAS surfaces email:MeetingRequest so the client shows accept/decline.
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    key0 = _text(await eas_client.sync(inbox, "0"), "SyncKey")
    read = await eas_client.sync(inbox, key0, body_type=1)
    app = _child(read, "Commands", "Add", "ApplicationData")
    assert _text(app, "MessageClass") == "IPM.Schedule.Meeting.Request"
    mr = _child(app, "MeetingRequest")
    # Email.xsd types StartTime/DtStamp/EndTime as xs:dateTime (extended form),
    # unlike the compact calendar property they are derived from; and the
    # sequence order is StartTime, DtStamp, EndTime.
    assert _text(mr, "StartTime") == "2026-07-20T16:00:00.000Z"
    # Full Email.xsd MeetingRequest sequence order must be respected (the suite
    # XSD-validates the whole response): the emitted children must appear in
    # this relative order.
    child_tags = [c.tag for c in mr.children]
    xsd_order = [
        "AllDayEvent",
        "StartTime",
        "DtStamp",
        "EndTime",
        "InstanceType",
        "Location",
        "Organizer",
        "ResponseRequested",
        "Sensitivity",
        "BusyStatus",
        "TimeZone",
        "DisallowNewTimeProposal",
        "MeetingMessageType",
        "UID",
    ]
    present = [t for t in xsd_order if t in child_tags]
    assert [t for t in child_tags if t in xsd_order] == present
    # the organizer as the [MS-ASEMAIL] 4.1.5 samples name them: "Name <address>"
    assert _text(mr, "Organizer") == "Carol <carol@remote.example>"
    assert mr.find("GlobalObjId") is None  # 16.x: calendar:UID is used instead
    assert _child(mr, "TimeZone").text  # required MeetingRequest child
    # 16.x correlation fields are children of MeetingRequest ([MS-ASEMAIL] 2.2.2.48).
    assert _text(mr, "MeetingMessageType") == "1"
    assert _text(mr, "UID") == "ext-uid-1"
    assert app.find("MeetingMessageType") is None and app.find("UID") is None


async def test_inbound_cancellation_serializes_meeting_request_block(eas: Fixture) -> None:
    """A delivered cancellation carries email:MeetingRequest so iOS renders a cancel.

    Without this the Canceled item serializes as a plain email and the iPhone shows a
    bare message instead of striking the meeting. The MeetingRequest block's GlobalObjId
    (UID-gated, guaranteed present by delivery's CANCEL branch) is what lets iOS correlate
    the cancellation to its calendar copy ([MS-ASEMAIL] 2.2.2.48); MeetingMessageType is
    "0" (2.2.2.47 defines no cancellation value) and calendar:UID accompanies it.
    """
    factory, _client = eas
    _deliver_invite(factory)  # REQUEST first so the CANCEL correlates by UID
    _deliver_invite(factory, method="CANCEL", sequence=1)

    with session_scope(factory) as session:
        cancel = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Canceled")
        )
        assert cancel is not None
        app = serialize_email(cancel, [])
        assert _text(app, "MessageClass") == "IPM.Schedule.Meeting.Canceled"
        mr = _child(app, "MeetingRequest")
        # The UID iOS strikes the meeting by, inside the block at 16.x; MeetingMessageType "0".
        assert _text(mr, "UID") == "ext-uid-1"
        assert _text(mr, "MeetingMessageType") == "0"


async def test_meeting_response_class_carries_no_meeting_request_block(eas: Fixture) -> None:
    """The two-class guard must not sweep IPM.Schedule.Meeting.Resp.* into a request block.

    A response class shares the ``IPM.Schedule.Meeting`` prefix but is not a request or a
    cancellation, so it must serialize without an email:MeetingRequest child.
    """
    factory, _client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        item = create_item(
            session,
            folder=inbox,
            message_class="IPM.Schedule.Meeting.Resp.Pos",
            subject="Accepted: Design review",
        )
        app = serialize_email(item, [])
        assert app.find("MeetingRequest") is None


async def test_redelivered_same_uid_invite_reads_as_full_update(eas: Fixture) -> None:
    """A second invite for a UID already on the calendar is a full update, not initial.

    The first delivery auto-places a tentative appointment; the second invite's UID
    now matches it, so MeetingMessageType is "2" (full update) rather than "1"
    (initial request) ([MS-ASEMAIL] 2.2.2.47). The value is derived at delivery
    before the tentative placement is refreshed.
    """
    factory, _client = eas
    _deliver_invite(factory)  # initial: auto-places the tentative appointment
    _deliver_invite(factory)  # same UID, already on the calendar -> full update

    with session_scope(factory) as session:
        requests = list(
            session.scalars(
                select(Item)
                .where(Item.message_class == "IPM.Schedule.Meeting.Request")
                .order_by(Item.mid)
            )
        )
        assert len(requests) == 2
        types = [
            _text(_child(serialize_email(item, []), "MeetingRequest"), "MeetingMessageType")
            for item in requests
        ]
        assert types == ["1", "2"]


async def test_organizer_sent_copy_meeting_message_type_stays_initial(eas: Fixture) -> None:
    """A meeting saved to Sent (the organizer's own copy) never derives as an update.

    Only genuine inbound delivery derives MeetingMessageType — a Sent copy must not
    self-match its own calendar and read as an update. No value is stored off-inbox,
    so the serializer falls back to "1".
    """
    factory, _client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _invite_mime(), folder_role=SpecialFolder.SENT)

    with session_scope(factory) as session:
        item = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert item is not None
        stored = {p.prop_key for p in item.properties}
        assert "eas:Email2:MeetingMessageType" not in stored  # never derived off-inbox
        block = _child(serialize_email(item, []), "MeetingRequest")
        assert _text(block, "MeetingMessageType") == "1"  # fallback


async def test_inbound_tzid_invite_normalized_to_utc(eas: Fixture) -> None:
    factory, client = eas
    # An external sender using a TZID local time (the common Google/Outlook case).
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email="alice@example.com", name="Alice")
    ical = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "METHOD:REQUEST",
            "BEGIN:VEVENT",
            "UID:tz-uid",
            "DTSTART;TZID=America/New_York:20260720T090000",  # 09:00 EDT = 13:00 UTC
            "DTEND;TZID=America/New_York:20260720T100000",
            "SUMMARY:Design review",
            f"ORGANIZER;CN=Carol:mailto:{organizer.email}",
            f"ATTENDEE;CN=Alice;RSVP=TRUE:mailto:{alice.email}",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )
    raw = build_meeting_email(
        organizer=organizer, attendees=[alice], subject="Design review", vcalendar=ical
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, raw)
        item = session.scalar(select(Item).where(Item.subject == "Design review"))
        assert item is not None
        props = {p.prop_key: p.value_text for p in item.properties}
        assert props["eas:Calendar:StartTime"] == "20260720T130000Z"
        assert props["eas:Calendar:EndTime"] == "20260720T140000Z"


async def test_responding_to_non_meeting_request_is_status_2(eas: Fixture) -> None:
    factory, client = eas
    # A plain email in the inbox is not a meeting request.
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, b"From: x@y\r\nTo: alice@example.com\r\nSubject: hi\r\n\r\nplain")
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id = await _request_server_id(eas_client, inbox)

    response = await eas_client.meeting_response(inbox, server_id, 1)
    result = _child(response, "Result")
    assert _text(result, "Status") == "2"
    assert result.find("CalendarId") is None


async def _request_server_id(eas_client: EasClient, inbox: str) -> str:
    key0 = _text(await eas_client.sync(inbox, "0"), "SyncKey")
    read = await eas_client.sync(inbox, key0, body_type=1)
    return _text(_child(read, "Commands", "Add"), "ServerId")


async def test_accepting_creates_appointment(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory)
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id = await _request_server_id(eas_client, inbox)

    response = await eas_client.meeting_response(inbox, server_id, 1, send_response=True)
    result = _child(response, "Result")
    assert _text(result, "Status") == "1"
    assert _text(result, "RequestId") == server_id
    calendar_id = _text(result, "CalendarId")

    # The appointment lands in the Calendar with the invite's details + accepted status.
    with session_scope(factory) as session:
        appt = session.scalar(
            select(Item).where(
                Item.mid == int(calendar_id), Item.message_class == "IPM.Appointment"
            )
        )
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        assert props["eas:Calendar:StartTime"] == "20260720T160000Z"
        assert props["eas:Calendar:UID"] == "ext-uid-1"
        assert props["eas:Calendar:ResponseType"] == "3"  # accepted
        assert props["eas:Calendar:MeetingStatus"] == "3"  # meeting, attendee copy

        # SendResponse queued an iMIP REPLY (PARTSTAT=ACCEPTED) to the organizer.
        reply = session.scalar(select(OutboundMessage))
        assert reply is not None
        assert reply.envelope_from == "alice@example.com"
        from email import message_from_bytes
        from email.policy import default as default_policy

        message = message_from_bytes(bytes(reply.mime_blob), policy=default_policy)
        part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
        assert part.get_param("method") == "REPLY"
        ical = part.get_content()
        assert "METHOD:REPLY" in ical
        assert "PARTSTAT=ACCEPTED" in ical and "mailto:alice@example.com" in ical


async def test_declining_creates_no_appointment(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory)
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id = await _request_server_id(eas_client, inbox)

    response = await eas_client.meeting_response(inbox, server_id, 3)
    result = _child(response, "Result")
    assert _text(result, "Status") == "1"
    assert result.find("CalendarId") is None  # declined: no calendar item

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is None


async def test_responding_twice_updates_the_same_appointment(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory)
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id = await _request_server_id(eas_client, inbox)

    first = await eas_client.meeting_response(inbox, server_id, 2)  # tentative
    second = await eas_client.meeting_response(inbox, server_id, 1)  # then accept
    first_id = _text(_child(first, "Result"), "CalendarId")
    second_id = _text(_child(second, "Result"), "CalendarId")
    assert first_id == second_id  # same appointment, not a duplicate

    with session_scope(factory) as session:
        appts = session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")).all()
        assert len(appts) == 1
        response_type = session.scalar(
            select(ItemProperty.value_text).where(
                ItemProperty.item_id == appts[0].id,
                ItemProperty.prop_key == "eas:Calendar:ResponseType",
            )
        )
        assert response_type == "3"  # upgraded tentative -> accepted


# --------------------------------------------------------------------------- #
# Auto-placement: the invite lands on the attendee's calendar before the RSVP
# (real Exchange behaviour; MS-ASCMD S09/S18 Sync the Calendar folder for it).
# --------------------------------------------------------------------------- #


async def _calendar_add(eas_client: EasClient, calendar: str) -> tuple[str, Element]:
    """(ServerId, ApplicationData) of the sole Add in the Calendar collection."""
    key0 = _text(await eas_client.sync(calendar, "0"), "SyncKey")
    read = await eas_client.sync(calendar, key0, body_type=1)
    add = _child(read, "Commands", "Add")
    return _text(add, "ServerId"), _child(add, "ApplicationData")


async def test_inbound_invite_auto_places_tentative_calendar_item(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory)  # UID "ext-uid-1", Design review, 16:00-17:00 UTC
    eas_client = EasClient(client, username="alice@example.com", password="pw")

    # Sync-visible in the Calendar folder as a tentative appointment carrying the
    # invite's UID/subject/times, before any MeetingResponse.
    calendar = _fid(factory, SpecialFolder.CALENDAR)
    _server_id, app = await _calendar_add(eas_client, calendar)
    assert _text(app, "Subject") == "Design review"
    assert _text(app, "UID") == "ext-uid-1"  # same UID -> MeetingResponse correlates
    assert _text(app, "StartTime") == "20260720T160000Z"
    assert _text(app, "EndTime") == "20260720T170000Z"
    assert _text(app, "BusyStatus") == "1"  # Tentative
    assert _text(app, "MeetingStatus") == "3"  # meeting, attendee copy
    assert _text(app, "ResponseType") == "5"  # NotResponded
    # calendar:ClientUid is server-owned and forbidden in a Sync response (XSD).
    assert app.find("ClientUid") is None
    # The invite's notes (its DESCRIPTION: the Join link, the agenda) are carried onto the placed
    # appointment too, like real Exchange, so they are visible before any RSVP. (Not the mail
    # body around the .ics: "Meeting request: Design review" is a notification.)
    assert _child(app, "Body", "Data").text == INVITE_NOTES

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        assert appt.body == INVITE_NOTES
        assert appt.native_body_type == 1
        assert appt.body_preview


async def test_resent_invite_with_new_body_refreshes_appointment_body(eas: Fixture) -> None:
    factory, _client = eas
    _deliver_invite_with_body(factory, "ext-uid-1", "Join: https://meet.example/old")
    _deliver_invite_with_body(factory, "ext-uid-1", "Join: https://meet.example/new")

    with session_scope(factory) as session:
        appts = session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")).all()
        assert len(appts) == 1  # refreshed in place, not duplicated
        assert appts[0].body == "Join: https://meet.example/new"


async def test_inbound_sequence_stored_and_carried_to_appointment(eas: Fixture) -> None:
    factory, _client = eas
    # A rescheduled invite (SEQUENCE:2) delivered to the attendee.
    _deliver_invite(factory, sequence=2)

    with session_scope(factory) as session:
        # Stored on the request item so an outbound REPLY echoes it (12(e)).
        request = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert request is not None
        request_props = {p.prop_key: p.value_text for p in request.properties}
        assert request_props["eas:Calendar:Sequence"] == "2"
        # And carried onto the auto-placed tentative appointment (_APPOINTMENT_CARRY).
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        appt_props = {p.prop_key: p.value_text for p in appt.properties}
        assert appt_props["eas:Calendar:Sequence"] == "2"


async def test_sequence_survives_response_refresh(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory, sequence=2)
    eas_client = EasClient(client, username="alice@example.com", password="pw")

    # Accept refreshes the auto-placed appointment via meetings.appointment_properties
    # (_CARRIED). The stored SEQUENCE must survive that rebuild (RFC 5546: the REPLY
    # carries the request's SEQUENCE).
    inbox = _fid(factory, SpecialFolder.INBOX)
    server_id = await _request_server_id(eas_client, inbox)
    await eas_client.meeting_response(inbox, server_id, 1)

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        assert props["eas:Calendar:Sequence"] == "2"


async def test_accept_transitions_the_auto_placed_item(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")

    calendar = _fid(factory, SpecialFolder.CALENDAR)
    placed_id, _app = await _calendar_add(eas_client, calendar)

    # Accept against the Inbox request updates that same calendar item, not a new
    # one, and returns its server id ([MS-ASCMD] R5071 / S09_TC01).
    inbox = _fid(factory, SpecialFolder.INBOX)
    server_id = await _request_server_id(eas_client, inbox)
    response = await eas_client.meeting_response(inbox, server_id, 1)
    result = _child(response, "Result")
    assert _text(result, "Status") == "1"
    assert _text(result, "CalendarId") == placed_id

    with session_scope(factory) as session:
        appts = session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")).all()
        assert len(appts) == 1  # transitioned in place, not duplicated
        props = {p.prop_key: p.value_text for p in appts[0].properties}
        assert props["eas:Calendar:BusyStatus"] == "2"  # Tentative -> Busy
        assert props["eas:Calendar:ResponseType"] == "3"  # NotResponded -> Accepted
        # refresh_appointment's body-column carry (meetings.py) must survive the
        # accept, not just the initial auto-placement.
        assert appts[0].body == INVITE_NOTES


async def test_meeting_response_on_calendar_folder_item(eas: Fixture) -> None:
    # [MS-ASCMD] 2.2.1.11 / S09_TC11: MeetingResponse also works when the client
    # targets the attendee's Calendar copy rather than the Inbox request.
    factory, client = eas
    _deliver_invite(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")

    calendar = _fid(factory, SpecialFolder.CALENDAR)
    placed_id, _app = await _calendar_add(eas_client, calendar)

    response = await eas_client.meeting_response(calendar, placed_id, 1)
    result = _child(response, "Result")
    assert _text(result, "Status") == "1"
    assert _text(result, "CalendarId") == placed_id

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        props = {p.prop_key: p.value_text for p in appt.properties}
        assert props["eas:Calendar:ResponseType"] == "3"  # accepted in place
        assert props["eas:Calendar:UID"] == "ext-uid-1"  # UID preserved on refresh


def _request_homes(factory: sessionmaker[Session]) -> list[tuple[str, str, bool]]:
    """``(UID, folder role, is_read)`` of every meeting-request message, oldest first."""
    with session_scope(factory) as session:
        rows = session.execute(
            select(ItemProperty.value_text, Folder.special_role, Item.is_read)
            .join(Item, Item.id == ItemProperty.item_id)
            .join(Folder, Folder.id == Item.folder_id)
            .where(
                Item.message_class == "IPM.Schedule.Meeting.Request",
                ItemProperty.prop_key == "eas:Calendar:UID",
            )
            .order_by(Item.id)
        ).all()
        return [(str(uid), str(role), bool(read)) for uid, role, read in rows]


async def test_answering_from_the_calendar_copy_retires_the_invitation(eas: Fixture) -> None:
    # The iPhone's Calendar app answers on the event, not the request email. It is the
    # same answer to the same meeting, so the invitation(s) still in the Inbox for that UID leave
    # it (read, moved to Deleted Items) -- the original and the update alike -- and nothing else.
    factory, client = eas
    _deliver_invite(factory)
    _deliver_invite(factory, sequence=1)  # the organizer's update, a second message
    _deliver_invite(factory, uid="other-uid")  # another meeting's invitation
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    calendar = _fid(factory, SpecialFolder.CALENDAR)
    key0 = _text(await eas_client.sync(calendar, "0"), "SyncKey")
    read = await eas_client.sync(calendar, key0, body_type=1)
    placed = {
        _text(_child(add, "ApplicationData"), "UID"): _text(add, "ServerId")
        for add in _child(read, "Commands").children
        if add.tag == "Add"
    }
    # (the update replaced the original in the Inbox when it arrived)
    assert [role for _uid, role, _read in _request_homes(factory)] == ["deleted", "inbox", "inbox"]

    response = await eas_client.meeting_response(calendar, placed["ext-uid-1"], 1)

    assert _text(_child(response, "Result"), "Status") == "1"
    assert _request_homes(factory) == [
        ("ext-uid-1", "deleted", True),
        ("ext-uid-1", "deleted", True),
        ("other-uid", "inbox", False),
    ]


async def test_declining_from_the_calendar_copy_also_retires_the_invitation(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    calendar = _fid(factory, SpecialFolder.CALENDAR)
    placed_id, _app = await _calendar_add(eas_client, calendar)

    response = await eas_client.meeting_response(calendar, placed_id, 3)

    assert _text(_child(response, "Result"), "Status") == "1"
    assert _request_homes(factory) == [("ext-uid-1", "deleted", True)]
    with session_scope(factory) as session:  # the declined copy left the calendar
        assert session.scalar(select(Item).where(Item.message_class == "IPM.Appointment")) is None


async def test_a_refused_answer_from_the_calendar_copy_retires_nothing(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    calendar = _fid(factory, SpecialFolder.CALENDAR)
    placed_id, _app = await _calendar_add(eas_client, calendar)
    with session_scope(factory) as session:  # a copy that lost its times cannot be accepted
        appointment = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appointment is not None
        appointment.properties[:] = [
            p for p in appointment.properties if p.prop_key != "eas:Calendar:StartTime"
        ]

    response = await eas_client.meeting_response(calendar, placed_id, 1)

    assert _text(_child(response, "Result"), "Status") == "2"
    assert _request_homes(factory) == [("ext-uid-1", "inbox", False)]


async def test_non_meeting_mail_places_no_calendar_item(eas: Fixture) -> None:
    factory, client = eas
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, b"From: x@y\r\nTo: alice@example.com\r\nSubject: hi\r\n\r\nplain")
    with session_scope(factory) as session:
        assert session.scalar(select(Item).where(Item.message_class == "IPM.Appointment")) is None


async def test_reinvite_same_uid_refreshes_not_duplicates(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory)
    _deliver_invite(factory)  # organizer re-sends the same UID
    with session_scope(factory) as session:
        appts = session.scalars(select(Item).where(Item.message_class == "IPM.Appointment")).all()
        assert len(appts) == 1  # updated in place, no duplicate


# --------------------------------------------------------------------------- #
# Organizer fan-out: a local attendee is delivered directly (no smarthost),
# which also auto-places their calendar item; a remote attendee is queued.
# --------------------------------------------------------------------------- #


def _make_meeting(factory: sessionmaker[Session], organizer: str, attendee: str) -> None:
    with session_scope(factory) as session:
        owner = user_by_address(session, organizer)
        assert owner is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == owner.id))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        item = create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="Sprint sync",
            properties=[
                ItemProperty(
                    prop_key="eas:Calendar:StartTime", prop_type=0x1F, value_text="20260720T160000Z"
                ),
                ItemProperty(
                    prop_key="eas:Calendar:EndTime", prop_type=0x1F, value_text="20260720T170000Z"
                ),
            ],
            recipients=[
                Recipient(recipient_type=RecipientType.TO, email_address=attendee, display_name="")
            ],
        )
        make_meeting(session, mailbox, item)


def _mailbox_folder(factory: sessionmaker[Session], address: str, role: SpecialFolder) -> Folder:
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        folder = folder_by_role(session, mailbox.id, role)
        assert folder is not None
        return folder


async def test_fanout_delivers_to_local_attendee_and_auto_places(eas: Fixture) -> None:
    factory, _client = eas
    with session_scope(factory) as session:
        create_user(session, "bob@example.com", "pw")  # a second local mailbox
    _make_meeting(factory, "alice@example.com", "bob@example.com")

    inbox = _mailbox_folder(factory, "bob@example.com", SpecialFolder.INBOX)
    calendar = _mailbox_folder(factory, "bob@example.com", SpecialFolder.CALENDAR)
    with session_scope(factory) as session:
        request = session.scalar(select(Item).where(Item.folder_id == inbox.id))
        assert request is not None and request.message_class == "IPM.Schedule.Meeting.Request"
        appt = session.scalar(select(Item).where(Item.folder_id == calendar.id))
        assert appt is not None and appt.message_class == "IPM.Appointment"
        # Same UID on the request and the auto-placed appointment -> correlation.
        req_uid = next(p.value_text for p in request.properties if p.prop_key == "eas:Calendar:UID")
        appt_uid = next(p.value_text for p in appt.properties if p.prop_key == "eas:Calendar:UID")
        assert req_uid == appt_uid
        # Delivered locally, not queued for the relay.
        assert session.scalars(select(OutboundMessage)).all() == []


async def test_fanout_queues_remote_attendee(eas: Fixture) -> None:
    factory, _client = eas
    _make_meeting(factory, "alice@example.com", "carol@remote.example")  # not a local mailbox
    with session_scope(factory) as session:
        import json

        queued = session.scalar(select(OutboundMessage))
        assert queued is not None
        assert json.loads(queued.envelope_to) == ["carol@remote.example"]


# --------------------------------------------------------------------------- #
# Field-captured iOS regression: an iPhone accept carries no SendResponse
# --------------------------------------------------------------------------- #


def _set_response_requested(factory: sessionmaker[Session], value: str) -> None:
    """Force the stored invite's eas:Calendar:ResponseRequested."""
    with session_scope(factory) as session:
        item = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert item is not None
        row = next(
            (p for p in item.properties if p.prop_key == "eas:Calendar:ResponseRequested"), None
        )
        if row is None:
            item.properties.append(
                ItemProperty(
                    prop_key="eas:Calendar:ResponseRequested", prop_type=0x1F, value_text=value
                )
            )
        else:
            row.value_text = value


async def test_accept_without_send_response_still_notifies_organizer(eas: Fixture) -> None:
    """A real iPhone (iOS 26.5.2, EAS 16.1) sends ONLY UserResponse/CollectionId/
    RequestId — never SendResponse (field-captured). Gating the organizer
    notification solely on SendResponse stranded every iPhone accept; the invite
    asked for a response (ATTENDEE;RSVP=TRUE), so the reply must still go out."""
    factory, client = eas
    _deliver_invite(factory)
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id = await _request_server_id(eas_client, inbox)

    # send_response=False reproduces the captured iPhone request exactly.
    response = await eas_client.meeting_response(inbox, server_id, 1, send_response=False)
    assert _text(_child(response, "Result"), "Status") == "1"

    with session_scope(factory) as session:
        reply = session.scalar(select(OutboundMessage))
        assert reply is not None, "organizer was never notified of the accept"
        assert reply.envelope_from == "alice@example.com"
        assert json.loads(reply.envelope_to) == ["carol@remote.example"]
        from email import message_from_bytes
        from email.policy import default as default_policy

        message = message_from_bytes(bytes(reply.mime_blob), policy=default_policy)
        part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
        ical = part.get_content()
        assert "METHOD:REPLY" in ical
        assert "PARTSTAT=ACCEPTED" in ical and "mailto:alice@example.com" in ical


async def test_accept_marks_the_request_email_read(eas: Fixture) -> None:
    """Responding to an invite IS reading it — the request must not keep showing
    unread (field-reported: an accepted invite stayed bold on iOS and macOS)."""
    factory, client = eas
    _deliver_invite(factory)
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id = await _request_server_id(eas_client, inbox)

    with session_scope(factory) as session:
        request = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert request is not None and request.is_read is False  # unread on arrival

    await eas_client.meeting_response(inbox, server_id, 1, send_response=False)

    with session_scope(factory) as session:
        request = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert request is not None
        assert request.is_read is True


async def test_invite_requesting_no_response_is_not_answered(eas: Fixture) -> None:
    """An organizer who cleared "request responses" (RSVP absent / IS-RESPONSE-
    REQUESTED:FALSE) gets no reply — we honor the invite, we do not spam."""
    factory, client = eas
    _deliver_invite(factory)
    _set_response_requested(factory, "0")
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id = await _request_server_id(eas_client, inbox)

    await eas_client.meeting_response(inbox, server_id, 1, send_response=False)

    with session_scope(factory) as session:
        assert session.scalar(select(OutboundMessage)) is None
        # ...but it is still marked read: the user did act on it.
        request = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert request is not None and request.is_read is True


async def test_explicit_send_response_does_not_notify_when_invite_asked_for_none(
    eas: Fixture,
) -> None:
    """[MS-OXOCAL] 3.1.4.8.4: the client SHOULD NOT send a Meeting Response when the organizer
    asked for none. A SendResponse does not override that: the answer is recorded
    locally, the organizer is mailed nothing."""
    factory, client = eas
    _deliver_invite(factory)
    _set_response_requested(factory, "0")
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id = await _request_server_id(eas_client, inbox)

    response = await eas_client.meeting_response(inbox, server_id, 1, send_response=True)

    assert _text(_child(response, "Result"), "Status") == "1"
    with session_scope(factory) as session:
        assert session.scalar(select(OutboundMessage)) is None


async def test_delivered_invite_stores_response_requested(eas: Fixture) -> None:
    """Delivery persists the parsed RSVP so MeetingResponse can consult it."""
    factory, _client = eas
    _deliver_invite(factory)
    with session_scope(factory) as session:
        request = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert request is not None
        props = {p.prop_key: p.value_text for p in request.properties}
        assert props["eas:Calendar:ResponseRequested"] == "1"


async def test_f13_an_accept_of_a_request_without_times_changes_nothing(eas: Fixture) -> None:
    """An invitation that lost its StartTime cannot be accepted ([MS-ASCAL] needs
    both times), and the refusal (Status 2) comes before anything is written: the organizer is
    not mailed "Accepted:", and the request stays in the Inbox, unread."""
    factory, client = eas
    _deliver_invite(factory)
    with session_scope(factory) as session:
        request = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert request is not None
        request.properties[:] = [
            p for p in request.properties if p.prop_key != "eas:Calendar:StartTime"
        ]
    inbox = _fid(factory, SpecialFolder.INBOX)
    eas_client = EasClient(client, username="alice@example.com", password="pw")
    server_id = await _request_server_id(eas_client, inbox)

    response = await eas_client.meeting_response(inbox, server_id, 1)

    result = _child(response, "Result")
    assert _text(result, "Status") == "2"
    assert result.find("CalendarId") is None
    with session_scope(factory) as session:
        assert session.scalars(select(OutboundMessage)).all() == []
        # (the tentative copy placed when the invitation arrived is not turned into an accept)
        placed = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert placed is not None
        props = {p.prop_key: p.value_text for p in placed.properties}
        assert props["eas:Calendar:ResponseType"] != "3"
    assert _request_homes(factory) == [("ext-uid-1", "inbox", False)]
