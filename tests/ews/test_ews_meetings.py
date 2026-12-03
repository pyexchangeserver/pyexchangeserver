"""End-to-end EWS meeting tests: organizer fan-out, response objects, timezones.

Driven by the Layer-2 synthetic EwsClient over an in-process aiohttp server:
real SOAP envelopes, Basic auth, and the CreateItem meeting paths over the
protocol-shared :mod:`pyexchangeserver.meetings` helpers. Inbound invitations
are seeded through the real iMIP delivery path (the same one the EAS
MeetingResponse tests use), so the two front-ends are exercised over the
identical stored meeting request.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from email import message_from_bytes
from email.policy import default as default_policy
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.ews.operations.getservertimezones import (
    KNOWN_TIMEZONE_IDS,
    _definition_xml,
)
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.meetings import apply_attendee_response, calendar_prop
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


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _single_item(message: Element) -> Element:
    """The single ``t:*`` item child of a response message's ``m:Items``."""
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    return item


def _item_id_attrs(item: Element) -> tuple[str, str]:
    """The ``(Id, ChangeKey)`` of an item element's ``t:ItemId``."""
    item_id = item.find(_t("ItemId"))
    assert item_id is not None, "missing <t:ItemId>"
    opaque = item_id.get("Id")
    change_key = item_id.get("ChangeKey")
    assert opaque and change_key
    return opaque, change_key


def _db_item(session: Session, item_id: str) -> Item:
    """The store row behind an opaque ItemId Id."""
    decoded = decode_item_id(item_id)
    assert decoded is not None
    item = session.scalar(select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1]))
    assert item is not None
    return item


def _item_folder_role(factory: sessionmaker[Session], item_id: str) -> str | None:
    """The special role of the folder currently holding the item."""
    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        folder = session.scalar(select(Folder).where(Folder.id == item.folder_id))
        assert folder is not None
        return folder.special_role


def _props(item: Item) -> dict[str, str | None]:
    return {p.prop_key: p.value_text for p in item.properties}


def _calendar_part(blob: bytes) -> tuple[str, str]:
    """The ``(method param, iCalendar text)`` of a MIME blob's text/calendar part."""
    message = message_from_bytes(blob, policy=default_policy)
    part = next(p for p in message.walk() if p.get_content_type() == "text/calendar")
    method = part.get_param("method")
    assert isinstance(method, str)
    return method, part.get_content()


def _queued_calendars(session: Session) -> list[tuple[str, str]]:
    """Every queued OutboundMessage's ``(method, iCalendar text)``, oldest id first."""
    return [
        _calendar_part(bytes(m.mime_blob))
        for m in session.scalars(select(OutboundMessage).order_by(OutboundMessage.id)).all()
    ]


def _sequence_line(ical: str) -> str:
    """The ``SEQUENCE:n`` line of an iCalendar body."""
    return next(line for line in ical.splitlines() if line.startswith("SEQUENCE:"))


def _invite_mime(uid: str = "ext-uid-1") -> bytes:
    """An external organizer's iMIP REQUEST addressed to alice (the EAS test shape)."""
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
        description="Agenda: design review",
    )
    return build_meeting_email(
        organizer=organizer, attendees=[alice], subject="Design review", vcalendar=vcalendar
    )


def _deliver_invite(factory: sessionmaker[Session], uid: str = "ext-uid-1") -> str:
    """Deliver an inbound invite into the inbox; return its opaque ItemId Id."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, _invite_mime(uid))
        assert item.message_class == "IPM.Schedule.Meeting.Request"
        return encode_item_id(mailbox.id, item.mid)


# --------------------------------------------------------------------------- #
# Organizer side: CreateItem CalendarItem-with-attendees -> iMIP REQUEST
# --------------------------------------------------------------------------- #


async def test_create_meeting_saves_appointment_and_queues_imip_request(ews: Fixture) -> None:
    factory, client = ews
    (message,) = await _make_client(client).create_calendar_meeting(
        "Design sync",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net"],
        location="Room 1",
        send_meeting_invitations="SendToAllAndSaveCopy",
    )
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    item = _single_item(message)
    assert item.tag == _t("CalendarItem")
    item_id = _item_id_attrs(item)[0]
    assert _item_folder_role(factory, item_id) == SpecialFolder.CALENDAR.value

    with session_scope(factory) as session:
        appointment = _db_item(session, item_id)
        assert appointment.message_class == "IPM.Appointment"
        props = _props(appointment)
        assert props["eas:Calendar:MeetingStatus"] == "1"  # meeting, organizer
        assert props["eas:Calendar:OrganizerEmail"] == "alice@example.com"
        assert props["eas:Calendar:UID"]  # server-minted
        rows = [
            (r.email_address, r.attendee_type, r.attendee_status) for r in appointment.recipients
        ]
        assert rows == [("bob@example.net", 1, None)]  # required, no answer yet (reads Unknown)

        # The fan-out queued one iMIP REQUEST from alice to the attendee.
        invite = session.scalar(select(OutboundMessage))
        assert invite is not None
        assert invite.envelope_from == "alice@example.com"
        assert json.loads(invite.envelope_to) == ["bob@example.net"]
        method, ical = _calendar_part(bytes(invite.mime_blob))
        # (the ATTENDEE line is longer than 75 octets: folded, as RFC 5545 section 3.1 says)
        ical = re.sub(r"\r?\n[ \t]", "", ical)
        assert method == "REQUEST"
        assert "METHOD:REQUEST" in ical
        assert "mailto:bob@example.net" in ical
        assert "DTSTART:20260720T160000Z" in ical


async def test_initial_invite_ships_sequence_zero(ews: Fixture) -> None:
    # The first REQUEST must carry SEQUENCE:0 (no organizer change has happened
    # yet) and no cancellation status — the baseline the reschedule bumps from.
    factory, client = ews
    await _make_client(client).create_calendar_meeting(
        "Design sync",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net"],
        send_meeting_invitations="SendToAllAndSaveCopy",
    )
    with session_scope(factory) as session:
        (invite,) = _queued_calendars(session)
        assert invite[0] == "REQUEST"
        assert _sequence_line(invite[1]) == "SEQUENCE:0"
        assert "STATUS:CANCELLED" not in invite[1]


async def test_organizer_update_fanout_bumps_sequence(ews: Fixture) -> None:
    # Each organizer UpdateItem fan-out advances SEQUENCE so an external attendee
    # applies the reschedule rather than discarding it as a duplicate (RFC 5546).
    factory, client = ews
    caller = _make_client(client)
    (created,) = await caller.create_calendar_meeting(
        "Design sync",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net"],
        send_meeting_invitations="SendToAllAndSaveCopy",
    )
    item_id = _item_id_attrs(_single_item(created))[0]
    for subject in ("Design sync (moved)", "Design sync (moved again)"):
        (message,) = await caller.update_item(
            item_id,
            {"item:Subject": subject},
            send_meeting_invitations_or_cancellations="SendToAllAndSaveCopy",
        )
        assert message.get("ResponseClass") == "Success"
    with session_scope(factory) as session:
        sequences = [_sequence_line(ical) for _method, ical in _queued_calendars(session)]
    assert sequences == ["SEQUENCE:0", "SEQUENCE:1", "SEQUENCE:2"]


def _attendee_answers(item: Element) -> dict[str, str | None]:
    """Attendee address -> the t:ResponseType the item shows for them (None: none served)."""
    answers: dict[str, str | None] = {}
    for attendee in item.iter(_t("Attendee")):
        address = attendee.findtext(f"{_t('Mailbox')}/{_t('EmailAddress')}")
        assert address is not None
        answers[address] = attendee.findtext(_t("ResponseType"))
    return answers


async def _answered_meeting(
    factory: sessionmaker[Session], client: TestClient
) -> tuple[EwsClient, str]:
    """Alice organizes a meeting with Bob and Carol; Bob accepts, Carol declines (iMIP REPLYs)."""
    caller = _make_client(client)
    (created,) = await caller.create_calendar_meeting(
        "Design sync",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net", "carol@remote.example"],
        send_meeting_invitations="SendToAllAndSaveCopy",
    )
    item_id = _item_id_attrs(_single_item(created))[0]
    with session_scope(factory) as session:
        meeting = _db_item(session, item_id)
        mailbox = session.scalar(select(Mailbox).where(Mailbox.id == meeting.mailbox_id))
        assert mailbox is not None
        for attendee, partstat in (
            ("bob@example.net", "ACCEPTED"),
            ("carol@remote.example", "DECLINED"),
        ):
            assert (
                apply_attendee_response(
                    session,
                    mailbox,
                    uid=calendar_prop(meeting, "UID") or "",
                    attendee=attendee,
                    partstat=partstat,
                    sender=attendee,
                )
                is not None
            )
    return caller, item_id


async def test_a_rescheduling_resend_asks_the_attendees_again(ews: Fixture) -> None:
    # The re-sent REQUEST moves the meeting, so the answers recorded for the old time
    # go back to NoResponseReceived (and the reply times with them).
    factory, client = ews
    caller, item_id = await _answered_meeting(factory, client)
    item = await _get_single_calendar_item(client, item_id)
    assert _attendee_answers(item) == {
        "bob@example.net": "Accept",
        "carol@remote.example": "Decline",
    }
    assert item.find(f".//{_t('LastResponseTime')}") is not None

    (message,) = await caller.update_item(
        item_id,
        {"calendar:Start": "2026-07-21T16:00:00Z", "calendar:End": "2026-07-21T17:00:00Z"},
        send_meeting_invitations_or_cancellations="SendToAllAndSaveCopy",
    )

    assert message.get("ResponseClass") == "Success"
    shown = await _get_single_calendar_item(client, item_id)
    assert _attendee_answers(shown) == {
        "bob@example.net": "NoResponseReceived",
        "carol@remote.example": "NoResponseReceived",
    }
    assert shown.find(f".//{_t('LastResponseTime')}") is None
    with session_scope(factory) as session:
        assert [method for method, _ical in _queued_calendars(session)] == ["REQUEST", "REQUEST"]


async def test_a_resend_that_does_not_move_it_keeps_the_answers(ews: Fixture) -> None:
    factory, client = ews
    caller, item_id = await _answered_meeting(factory, client)

    (message,) = await caller.update_item(
        item_id,
        {"item:Subject": "Design sync (renamed)", "calendar:Location": "Cafe"},
        send_meeting_invitations_or_cancellations="SendToAllAndSaveCopy",
    )

    assert message.get("ResponseClass") == "Success"
    assert _attendee_answers(await _get_single_calendar_item(client, item_id)) == {
        "bob@example.net": "Accept",
        "carol@remote.example": "Decline",
    }
    with session_scope(factory) as session:
        assert len(_queued_calendars(session)) == 2  # it was re-sent; nobody was asked again


async def test_a_move_that_is_not_sent_keeps_the_answers(ews: Fixture) -> None:
    # SendToNone: no updated REQUEST goes out, so nobody has been asked to answer again.
    factory, client = ews
    caller, item_id = await _answered_meeting(factory, client)

    (message,) = await caller.update_item(
        item_id,
        {"calendar:Start": "2026-07-21T16:00:00Z", "calendar:End": "2026-07-21T17:00:00Z"},
        send_meeting_invitations_or_cancellations="SendToNone",
    )

    assert message.get("ResponseClass") == "Success"
    assert _attendee_answers(await _get_single_calendar_item(client, item_id)) == {
        "bob@example.net": "Accept",
        "carol@remote.example": "Decline",
    }
    with session_scope(factory) as session:
        assert len(_queued_calendars(session)) == 1


async def test_delete_cancel_bumps_sequence_and_marks_status_cancelled(ews: Fixture) -> None:
    # A DeleteItem cancel ships one past the last reschedule's SEQUENCE and the
    # RFC 5546 §3.2.5 STATUS:CANCELLED so the attendee's client removes it.
    factory, client = ews
    caller = _make_client(client)
    (created,) = await caller.create_calendar_meeting(
        "Design sync",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net"],
        send_meeting_invitations="SendToAllAndSaveCopy",
    )
    item_id = _item_id_attrs(_single_item(created))[0]
    (message,) = await caller.delete_item(
        item_id, send_meeting_cancellations="SendToAllAndSaveCopy"
    )
    assert message.get("ResponseClass") == "Success"
    with session_scope(factory) as session:
        method, cancel = _queued_calendars(session)[-1]
    assert method == "CANCEL"
    assert "METHOD:CANCEL" in cancel
    assert _sequence_line(cancel) == "SEQUENCE:1"  # initial 0 -> cancel 1
    assert "STATUS:CANCELLED" in cancel


async def test_ews_created_invite_and_cancel_carry_location_and_description(
    ews: Fixture,
) -> None:
    # LOCATION / DESCRIPTION ride every REQUEST and CANCEL built from an appointment,
    # whichever protocol created it. EWS stores the scalar t:Location and the (HTML) t:Body.
    factory, client = ews
    caller = _make_client(client)
    response = await caller.call(
        '<m:CreateItem SendMeetingInvitations="SendToAllAndSaveCopy"><m:Items><t:CalendarItem>'
        "<t:Subject>Design sync</t:Subject>"
        '<t:Body BodyType="HTML">&lt;p&gt;Agenda &amp;amp; goals&lt;/p&gt;</t:Body>'
        "<t:Start>2026-07-20T16:00:00Z</t:Start><t:End>2026-07-20T17:00:00Z</t:End>"
        "<t:Location>Room 1, Floor 2</t:Location>"
        "<t:RequiredAttendees><t:Attendee><t:Mailbox>"
        "<t:EmailAddress>bob@example.net</t:EmailAddress>"
        "</t:Mailbox></t:Attendee></t:RequiredAttendees>"
        "</t:CalendarItem></m:Items></m:CreateItem>"
    )
    (created,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert created.get("ResponseClass") == "Success"
    item_id = _item_id_attrs(_single_item(created))[0]
    await caller.delete_item(item_id, send_meeting_cancellations="SendToAllAndSaveCopy")
    with session_scope(factory) as session:
        request, cancel = _queued_calendars(session)
    for method, ical in (request, cancel):
        assert "LOCATION:Room 1\\, Floor 2" in ical, method
        assert "DESCRIPTION:Agenda & goals" in ical, method
    assert (request[0], cancel[0]) == ("REQUEST", "CANCEL")


# --------------------------------------------------------------------------- #
# Attendee side: AcceptItem / DeclineItem response objects
# --------------------------------------------------------------------------- #


async def test_accept_item_materialises_appointment_and_queues_reply(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver_invite(factory)

    (message,) = await _make_client(client).accept_item(request_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    appointment = _single_item(message)
    assert appointment.tag == _t("CalendarItem")
    calendar_id = _item_id_attrs(appointment)[0]
    assert _item_folder_role(factory, calendar_id) == SpecialFolder.CALENDAR.value

    with session_scope(factory) as session:
        appt = _db_item(session, calendar_id)
        assert appt.message_class == "IPM.Appointment"
        props = _props(appt)
        assert props["eas:Calendar:ResponseType"] == "3"  # accepted
        assert props["eas:Calendar:MeetingStatus"] == "3"  # meeting, attendee copy
        assert props["eas:Calendar:UID"] == "ext-uid-1"
        assert props["eas:Calendar:StartTime"] == "20260720T160000Z"
        # The invite body (Join link / description) is carried onto the
        # materialised appointment, not just left on the Inbox request.
        assert appt.body == "Agenda: design review"
        assert appt.native_body_type == 1

        # The iMIP REPLY (PARTSTAT=ACCEPTED) is queued to the organizer.
        reply = session.scalar(select(OutboundMessage))
        assert reply is not None
        assert reply.envelope_from == "alice@example.com"
        assert json.loads(reply.envelope_to) == ["carol@remote.example"]
        method, ical = _calendar_part(bytes(reply.mime_blob))
        assert method == "REPLY"
        assert "METHOD:REPLY" in ical
        assert "PARTSTAT=ACCEPTED" in ical and "mailto:alice@example.com" in ical


def _placed_copy_id(factory: sessionmaker[Session]) -> str:
    """The ItemId Id of the attendee's auto-placed Calendar copy (what Outlook answers from)."""
    with session_scope(factory) as session:
        appointment = session.scalar(
            select(Item).where(Item.message_class == "IPM.Appointment").order_by(Item.id)
        )
        assert appointment is not None
        return encode_item_id(appointment.mailbox_id, appointment.mid)


def _request_roles(factory: sessionmaker[Session]) -> list[tuple[str | None, bool]]:
    """``(folder role, is_read)`` of every meeting-request message, oldest first."""
    with session_scope(factory) as session:
        rows = session.execute(
            select(Folder.special_role, Item.is_read)
            .join(Item, Item.folder_id == Folder.id)
            .where(Item.message_class == "IPM.Schedule.Meeting.Request")
            .order_by(Item.id)
        ).all()
        return [(role, bool(read)) for role, read in rows]


async def test_accept_item_on_the_calendar_copy_retires_the_invitation(ews: Fixture) -> None:
    # AcceptItem may reference the Calendar item (Outlook answers from the event). It
    # accepts the meeting in place, and the request message(s) still in the Inbox for that UID --
    # the original and the update -- leave it, read, for Deleted Items.
    factory, client = ews
    _deliver_invite(factory)
    _deliver_invite(factory)  # the same invitation re-sent: a second message for the UID
    _deliver_invite(factory, uid="ext-uid-2")
    calendar_id = _placed_copy_id(factory)  # (the two ext-uid-1 requests share one copy)
    assert _request_roles(factory) == [("inbox", False)] * 3

    (message,) = await _make_client(client).accept_item(calendar_id)

    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    assert _single_item(message).tag == _t("CalendarItem")
    assert _request_roles(factory) == [("deleted", True), ("deleted", True), ("inbox", False)]
    with session_scope(factory) as session:
        appointments = session.scalars(select(Item).where(Item.message_class == "IPM.Appointment"))
        responses = {
            _props(a)["eas:Calendar:UID"]: _props(a)["eas:Calendar:ResponseType"]
            for a in appointments
        }
        assert responses == {"ext-uid-1": "3", "ext-uid-2": "5"}  # only that meeting was accepted
        method, ical = next(pair for pair in _queued_calendars(session) if pair[0] == "REPLY")
        assert "PARTSTAT=ACCEPTED" in ical


async def test_decline_item_on_the_calendar_copy_removes_it_and_retires_the_invitation(
    ews: Fixture,
) -> None:
    factory, client = ews
    _deliver_invite(factory)
    calendar_id = _placed_copy_id(factory)

    (message,) = await _make_client(client).decline_item(calendar_id)

    assert message.get("ResponseClass") == "Success"
    assert _request_roles(factory) == [("deleted", True)]
    with session_scope(factory) as session:
        assert session.scalar(select(Item).where(Item.message_class == "IPM.Appointment")) is None


async def test_answering_an_organizers_own_appointment_is_still_invalid(ews: Fixture) -> None:
    # Only the ATTENDEE's copy (or the request message) can be answered: a meeting this mailbox
    # organizes, or a personal appointment, is not a reference AcceptItem can take.
    factory, client = ews
    caller = _make_client(client)
    (created,) = await caller.create_calendar_meeting(
        "Design sync",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net"],
        send_meeting_invitations="SendToAllAndSaveCopy",
    )
    (message,) = await caller.accept_item(_item_id_attrs(_single_item(created))[0])
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidReferenceItem"


async def test_reply_echoes_stored_request_sequence(ews: Fixture) -> None:
    # RFC 5546: a REPLY carries the request's SEQUENCE. Item 13 stores the inbound
    # value under eas:Calendar:Sequence; the echo (this sub-item) reads it back —
    # override the stored value directly so the test is independent of the parse.
    factory, client = ews
    request_id = _deliver_invite(factory)
    with session_scope(factory) as session:
        request = _db_item(session, request_id)
        seq = next(p for p in request.properties if p.prop_key == "eas:Calendar:Sequence")
        seq.value_text = "4"

    (message,) = await _make_client(client).accept_item(request_id)
    assert message.get("ResponseClass") == "Success"
    with session_scope(factory) as session:
        method, ical = next(pair for pair in _queued_calendars(session) if pair[0] == "REPLY")
    assert _sequence_line(ical) == "SEQUENCE:4"


async def test_decline_item_creates_no_appointment(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver_invite(factory)

    (message,) = await _make_client(client).decline_item(request_id)
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    items = message.find(_m("Items"))
    assert items is not None and list(items) == []  # decline returns no item

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is None  # nothing materialised on the calendar
        reply = session.scalar(select(OutboundMessage))
        assert reply is not None  # but the REPLY still goes to the organizer
        method, ical = _calendar_part(bytes(reply.mime_blob))
        assert method == "REPLY"
        assert "PARTSTAT=DECLINED" in ical


# --------------------------------------------------------------------------- #
# AllowNewTimeProposal + ProposeNewTime (new-time proposal / iMIP COUNTER)
# --------------------------------------------------------------------------- #


def _child_text(item: Element, local: str) -> str | None:
    """The text of an item's first ``t:{local}`` child, or None if absent."""
    node = item.find(_t(local))
    return node.text if node is not None else None


def _response_object_tags(item: Element) -> list[str]:
    """The local names of the verbs offered in an item's t:ResponseObjects."""
    node = item.find(_t("ResponseObjects"))
    if node is None:
        return []
    return [child.tag.rsplit("}", 1)[-1] for child in node]


def _child_local_names(item: Element) -> list[str]:
    """The local names of an item element's direct children, in document order."""
    return [child.tag.rsplit("}", 1)[-1] for child in item]


async def _create_and_get_appointment(
    ews: Fixture, *, allow_new_time_proposal: bool | None
) -> Element:
    """Create a personal appointment (optionally with the flag) and GetItem it back."""
    _, client = ews
    c = _make_client(client)
    (created,) = await c.create_calendar_meeting(
        "Planning",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        allow_new_time_proposal=allow_new_time_proposal,
        send_meeting_invitations="SendToNone",
    )
    assert _response_code(created) == "NoError"
    item_id = _item_id_attrs(_single_item(created))[0]
    (fetched,) = await c.get_item(item_id)
    assert _response_code(fetched) == "NoError"
    item = _single_item(fetched)
    assert item.tag == _t("CalendarItem")
    return item


async def test_allow_new_time_proposal_defaults_to_true(ews: Fixture) -> None:
    # Absent on create -> the [MS-OXWSMTGS] default: attendee proposals allowed.
    item = await _create_and_get_appointment(ews, allow_new_time_proposal=None)
    assert _child_text(item, "AllowNewTimeProposal") == "true"


async def test_allow_new_time_proposal_false_round_trips(ews: Fixture) -> None:
    item = await _create_and_get_appointment(ews, allow_new_time_proposal=False)
    assert _child_text(item, "AllowNewTimeProposal") == "false"


async def test_allow_new_time_proposal_true_round_trips(ews: Fixture) -> None:
    item = await _create_and_get_appointment(ews, allow_new_time_proposal=True)
    assert _child_text(item, "AllowNewTimeProposal") == "true"


async def test_propose_new_time_threads_counter_to_organizer(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver_invite(factory)

    (message,) = await _make_client(client).propose_new_time(
        request_id, "2026-07-21T18:00:00Z", "2026-07-21T19:00:00Z"
    )
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    items = message.find(_m("Items"))
    assert items is not None and list(items) == []  # a proposal materialises no item

    with session_scope(factory) as session:
        # The remote organizer's COUNTER is queued for relay, carrying the proposed
        # (not the original) times and a TENTATIVE responder.
        counter = session.scalar(select(OutboundMessage))
        assert counter is not None
        assert counter.envelope_from == "alice@example.com"
        assert json.loads(counter.envelope_to) == ["carol@remote.example"]
        method, ical = _calendar_part(bytes(counter.mime_blob))
        assert method == "COUNTER"
        assert "METHOD:COUNTER" in ical
        assert "DTSTART:20260721T180000Z" in ical
        assert "DTEND:20260721T190000Z" in ical
        assert "PARTSTAT=TENTATIVE" in ical and "mailto:alice@example.com" in ical


async def test_propose_new_time_on_non_meeting_is_rejected(ews: Fixture) -> None:
    _, client = ews
    c = _make_client(client)
    (created,) = await c.create_calendar_meeting(
        "Solo",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        send_meeting_invitations="SendToNone",
    )
    appointment_id = _item_id_attrs(_single_item(created))[0]
    (message,) = await c.propose_new_time(
        appointment_id, "2026-07-21T18:00:00Z", "2026-07-21T19:00:00Z"
    )
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidReferenceItem"


async def test_propose_new_time_without_times_is_rejected(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver_invite(factory)
    body_xml = (
        '<m:CreateItem MessageDisposition="SendAndSaveCopy">'
        "<m:Items><t:ProposeNewTime>"
        f'<t:ReferenceItemId Id="{request_id}"/>'
        "</t:ProposeNewTime></m:Items>"
        "</m:CreateItem>"
    )
    response = await _make_client(client).call(body_xml)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidValueForProperty"


async def test_meeting_request_offers_propose_new_time(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver_invite(factory)
    (message,) = await _make_client(client).get_item(request_id)
    assert _response_code(message) == "NoError"
    request = _single_item(message)
    assert request.tag == _t("MeetingRequest")
    tags = _response_object_tags(request)
    # An invite that allows proposals offers ProposeNewTime alongside the RSVPs.
    assert "ProposeNewTime" in tags
    assert {"AcceptItem", "TentativelyAcceptItem", "DeclineItem"} <= set(tags)


async def test_disallow_counter_suppresses_propose_new_time(ews: Fixture) -> None:
    factory, client = ews
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email="alice@example.com", name="Alice")
    vcalendar = build_vcalendar(
        uid="no-counter-uid",
        dtstamp="20260709T120000Z",
        dtstart="20260720T160000Z",
        dtend="20260720T170000Z",
        summary="Locked meeting",
        organizer=organizer,
        attendees=[alice],
        disallow_counter=True,
    )
    mime = build_meeting_email(
        organizer=organizer, attendees=[alice], subject="Locked meeting", vcalendar=vcalendar
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, mime)
        assert item.message_class == "IPM.Schedule.Meeting.Request"
        # The organizer's disallow flag round-trips through the invite (X-MICROSOFT-
        # DISALLOW-COUNTER) into the stored request.
        assert _props(item)["eas:Calendar:DisallowNewTimeProposal"] == "1"
        request_id = encode_item_id(mailbox.id, item.mid)

    (message,) = await _make_client(client).get_item(request_id)
    request = _single_item(message)
    tags = _response_object_tags(request)
    assert "ProposeNewTime" not in tags  # suppressed
    assert {"AcceptItem", "TentativelyAcceptItem", "DeclineItem"} <= set(tags)


async def test_counter_delivery_files_meeting_response_with_proposed_times(ews: Fixture) -> None:
    factory, client = ews
    # A COUNTER addressed to alice (the organizer) files as a MeetingResponse
    # carrying the proposed new times.
    proposer = Party(email="bob@example.net", name="Bob", partstat="TENTATIVE")
    alice = Party(email="alice@example.com", name="Alice")
    vcalendar = build_vcalendar(
        uid="counter-uid-1",
        dtstamp="20260709T120000Z",
        dtstart="20260722T210000Z",
        dtend="20260722T220000Z",
        summary="Design review",
        organizer=alice,
        attendees=[proposer],
        method="COUNTER",
    )
    mime = build_meeting_email(
        organizer=proposer,
        attendees=[alice],
        subject="New Time Proposed: Design review",
        vcalendar=vcalendar,
        method="COUNTER",
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, mime)
        assert item.message_class == "IPM.Schedule.Meeting.Resp.Tent"
        props = _props(item)
        assert props["eas:Calendar:ProposedStart"] == "20260722T210000Z"
        assert props["eas:Calendar:ProposedEnd"] == "20260722T220000Z"
        response_id = encode_item_id(mailbox.id, item.mid)

    (message,) = await _make_client(client).get_item(response_id)
    assert _response_code(message) == "NoError"
    response = _single_item(message)
    assert response.tag == _t("MeetingResponse")
    assert _child_text(response, "ResponseType") == "Tentative"
    assert _child_text(response, "ProposedStart") == "2026-07-22T21:00:00Z"
    assert _child_text(response, "ProposedEnd") == "2026-07-22T22:00:00Z"


async def test_accept_with_proposed_times_threads_reply_and_counter(ews: Fixture) -> None:
    factory, client = ews
    request_id = _deliver_invite(factory)

    # The real Outlook flow: AcceptItem carrying ProposedStart/ProposedEnd.
    (message,) = await _make_client(client).accept_item(
        request_id, proposed_start="2026-07-21T18:00:00Z", proposed_end="2026-07-21T19:00:00Z"
    )
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    # Accept still materialises the calendar appointment.
    assert _single_item(message).tag == _t("CalendarItem")

    with session_scope(factory) as session:
        by_method = {
            _calendar_part(bytes(msg.mime_blob))[0]: _calendar_part(bytes(msg.mime_blob))[1]
            for msg in session.scalars(select(OutboundMessage)).all()
        }
        # Both the normal accept REPLY *and* the new-time COUNTER reach the organizer.
        assert set(by_method) == {"REPLY", "COUNTER"}
        assert "PARTSTAT=ACCEPTED" in by_method["REPLY"]
        assert "METHOD:COUNTER" in by_method["COUNTER"]
        assert "DTSTART:20260721T180000Z" in by_method["COUNTER"]  # the proposed start
        assert "DTEND:20260721T190000Z" in by_method["COUNTER"]  # the proposed end


# --------------------------------------------------------------------------- #
# MeetingCancellation serialization (inbound iMIP CANCEL -> t:MeetingCancellation)
# --------------------------------------------------------------------------- #


def _cancel_mime(uid: str) -> bytes:
    """An external organizer's iMIP CANCEL for ``uid`` addressed to alice."""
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
        method="CANCEL",
        sequence=1,
    )
    return build_meeting_email(
        organizer=organizer,
        attendees=[alice],
        subject="Canceled: Design review",
        vcalendar=vcalendar,
        method="CANCEL",
    )


async def test_get_item_serializes_meeting_cancellation(ews: Fixture) -> None:
    factory, client = ews
    # A REQUEST first places the tentative calendar copy; the CANCEL (same UID)
    # then files as IPM.Schedule.Meeting.Canceled and marks that copy.
    _deliver_invite(factory, uid="cancel-uid")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, _cancel_mime("cancel-uid"))
        assert item.message_class == "IPM.Schedule.Meeting.Canceled"
        cancel_id = encode_item_id(mailbox.id, item.mid)

    (message,) = await _make_client(client).get_item(cancel_id)
    assert _response_code(message) == "NoError"
    cancel = _single_item(message)
    assert cancel.tag == _t("MeetingCancellation")
    assert _child_text(cancel, "UID") == "cancel-uid"
    # The §2.2.4.11 cancellation tail carries the meeting window.
    assert _child_text(cancel, "Start") == "2026-07-20T16:00:00Z"
    assert _child_text(cancel, "End") == "2026-07-20T17:00:00Z"
    # The REQUEST's tentative copy is still on the calendar (marked, not deleted),
    # so the cancellation links it via AssociatedCalendarItemId.
    assert cancel.find(_t("AssociatedCalendarItemId")) is not None
    # t:Organizer is a MeetingRequestMessageType child, never a cancellation child.
    assert cancel.find(_t("Organizer")) is None
    # A received cancellation is cleared with RemoveItem (built in b7-05; it was "deferred" when
    # this test said it offered no response objects), and answers as a message like any other.
    assert _response_object_tags(cancel) == [
        "RemoveItem",
        "ReplyToItem",
        "ReplyAllToItem",
        "ForwardItem",
    ]


async def test_meeting_cancellation_without_appointment_omits_associated_id(
    ews: Fixture,
) -> None:
    factory, client = ews
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        # A CANCEL for a UID never seen still files as a cancellation,
        # but there is no calendar copy to associate.
        item = deliver(session, mailbox, _cancel_mime("never-seen-uid"))
        assert item.message_class == "IPM.Schedule.Meeting.Canceled"
        cancel_id = encode_item_id(mailbox.id, item.mid)

    (message,) = await _make_client(client).get_item(cancel_id)
    cancel = _single_item(message)
    assert cancel.tag == _t("MeetingCancellation")
    assert _child_text(cancel, "UID") == "never-seen-uid"
    assert cancel.find(_t("AssociatedCalendarItemId")) is None


# --------------------------------------------------------------------------- #
# CalendarItem meeting truth: IsMeeting/IsCancelled/AppointmentState/
# MeetingRequestWasSent ([MS-OXWSMTGS] §2.2.4.6)
# --------------------------------------------------------------------------- #


async def _get_single_calendar_item(client: TestClient, item_id: str) -> Element:
    """GetItem ``item_id`` and return its single serialized item element."""
    (message,) = await _make_client(client).get_item(item_id)
    assert _response_code(message) == "NoError"
    return _single_item(message)


async def test_calendar_truth_organizer_meeting(ews: Fixture) -> None:
    # An organizer's own meeting (MeetingStatus 1) with a TO recipient reads
    # IsMeeting=true, not cancelled, AppointmentState 1, request-was-sent=true.
    _, client = ews
    (created,) = await _make_client(client).create_calendar_meeting(
        "Design sync",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        required=["bob@example.net"],
        send_meeting_invitations="SendToAllAndSaveCopy",
    )
    item = await _get_single_calendar_item(client, _item_id_attrs(_single_item(created))[0])
    assert item.tag == _t("CalendarItem")
    # [MS-OXWSMTGS] §2.2.4.6 element order.
    names = _child_local_names(item)
    order = [names.index(n) for n in ("IsMeeting", "IsCancelled", "IsRecurring")]
    order += [names.index(n) for n in ("MeetingRequestWasSent", "AppointmentState")]
    assert order == sorted(order)
    assert _child_text(item, "IsMeeting") == "true"
    assert _child_text(item, "IsCancelled") == "false"
    assert _child_text(item, "MeetingRequestWasSent") == "true"
    assert _child_text(item, "AppointmentState") == "1"


async def test_calendar_truth_attendee_copy(ews: Fixture) -> None:
    # An accepted attendee copy (MeetingStatus 3) is a meeting the mailbox did
    # not organize: request-was-sent stays false, AppointmentState is 3.
    factory, client = ews
    request_id = _deliver_invite(factory)
    (message,) = await _make_client(client).accept_item(request_id)
    calendar_id = _item_id_attrs(_single_item(message))[0]
    item = await _get_single_calendar_item(client, calendar_id)
    assert _child_text(item, "IsMeeting") == "true"
    assert _child_text(item, "IsCancelled") == "false"
    assert _child_text(item, "MeetingRequestWasSent") == "false"
    assert _child_text(item, "AppointmentState") == "3"


async def test_calendar_truth_cancelled_attendee_copy(ews: Fixture) -> None:
    # An inbound CANCEL marks the tentative copy MeetingStatus 7: the
    # appointment reads IsCancelled=true, AppointmentState 7, still IsMeeting.
    factory, client = ews
    _deliver_invite(factory, uid="cancel-uid")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, _cancel_mime("cancel-uid"))
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        appt_id = encode_item_id(mailbox.id, appt.mid)
    item = await _get_single_calendar_item(client, appt_id)
    assert _child_text(item, "IsMeeting") == "true"
    assert _child_text(item, "IsCancelled") == "true"
    assert _child_text(item, "MeetingRequestWasSent") == "false"
    assert _child_text(item, "AppointmentState") == "7"


async def test_calendar_truth_personal_appointment(ews: Fixture) -> None:
    # A personal appointment (MeetingStatus 0) is not a meeting at all.
    _, client = ews
    (created,) = await _make_client(client).create_calendar_meeting(
        "Solo",
        "2026-07-20T16:00:00Z",
        "2026-07-20T17:00:00Z",
        send_meeting_invitations="SendToNone",
    )
    item = await _get_single_calendar_item(client, _item_id_attrs(_single_item(created))[0])
    assert _child_text(item, "IsMeeting") == "false"
    assert _child_text(item, "IsCancelled") == "false"
    assert _child_text(item, "MeetingRequestWasSent") == "false"
    assert _child_text(item, "AppointmentState") == "0"


# --------------------------------------------------------------------------- #
# GetServerTimeZones
# --------------------------------------------------------------------------- #


async def test_get_server_timezones_returns_definitions(ews: Fixture) -> None:
    _, client = ews
    (message,) = await _make_client(client).get_server_timezones()
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    definitions = message.find(_m("TimeZoneDefinitions"))
    assert definitions is not None, "missing <m:TimeZoneDefinitions>"
    zones = definitions.findall(_t("TimeZoneDefinition"))
    assert zones, "no <t:TimeZoneDefinition> returned"
    for zone in zones:
        assert zone.get("Id") and zone.get("Name")


async def test_get_server_timezones_full_definition_has_rules(ews: Fixture) -> None:
    _, client = ews
    (message,) = await _make_client(client).get_server_timezones("America/New_York", full=True)
    definitions = message.find(_m("TimeZoneDefinitions"))
    assert definitions is not None
    (zone,) = definitions.findall(_t("TimeZoneDefinition"))
    assert zone.get("Id") == "America/New_York"
    periods = zone.find(_t("Periods"))
    assert periods is not None and len(periods.findall(_t("Period"))) == 2  # Std + Dlt
    groups = zone.find(_t("TransitionsGroups"))
    assert groups is not None
    transitions = groups.findall(f"{_t('TransitionsGroup')}/{_t('RecurringDayTransition')}")
    assert len(transitions) == 2  # into Dlt and back into Std


_GSTZ_LOGGER = "pyexchangeserver.ews.operations.getservertimezones"


async def test_get_server_timezones_unknown_id_logs_warning(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """An unresolvable requested id is still skipped (no fault, no element) but
    now fires one WARNING naming exactly the skipped ids (r4c-item-01)."""
    _, client = ews
    with caplog.at_level(logging.WARNING, logger=_GSTZ_LOGGER):
        (message,) = await _make_client(client).get_server_timezones(
            "America/New_York", "Bogus/Zone"
        )
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    definitions = message.find(_m("TimeZoneDefinitions"))
    assert definitions is not None
    (zone,) = definitions.findall(_t("TimeZoneDefinition"))  # exactly one: the known id
    assert zone.get("Id") == "America/New_York"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    text = warnings[0].getMessage()
    assert "GetServerTimeZones skipped unresolvable timezone id(s)" in text
    assert "Bogus/Zone" in text
    assert "America/New_York" not in text  # resolvable ids are never named


async def test_get_server_timezones_known_ids_no_warning(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """Byte-identity pin: the curated-set response embeds exactly the pre-change
    concatenation of _definition_xml over KNOWN_TIMEZONE_IDS — the WARNING is
    log-only and changes zero response bytes — and emits no WARNING record."""
    _, client = ews
    envelope = build_request_envelope(
        '<m:GetServerTimeZones ReturnFullTimeZoneData="false"></m:GetServerTimeZones>',
        version="Exchange2013_SP1",
    )
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    with caplog.at_level(logging.WARNING, logger=_GSTZ_LOGGER):
        response = await client.post(
            EWS_PATH,
            data=envelope.encode("utf-8"),
            headers={
                "Authorization": f"Basic {token}",
                "Content-Type": 'text/xml; charset="utf-8"',
            },
        )
        payload = await response.read()
    assert response.status == 200
    year = datetime.now(UTC).year
    expected = "".join(_definition_xml(zone_id, year, False) for zone_id in KNOWN_TIMEZONE_IDS)
    assert f"<m:TimeZoneDefinitions>{expected}</m:TimeZoneDefinitions>".encode() in payload
    assert b"<t:TimeZoneDefinition/>" not in payload  # no empty definition emitted
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_get_server_timezones_newline_id_logs_single_line(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A client-controlled id containing a newline yields ONE single-line log
    record — the %r guard (the forged-line convention), no sanitizer."""
    _, client = ews
    with caplog.at_level(logging.WARNING, logger=_GSTZ_LOGGER):
        (message,) = await _make_client(client).get_server_timezones("Bogus\nZone")
    definitions = message.find(_m("TimeZoneDefinitions"))
    assert definitions is not None
    assert definitions.findall(_t("TimeZoneDefinition")) == []  # skipped, not faulted
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    text = warnings[0].getMessage()
    assert "\n" not in text  # newline-safe: exactly one log line
    assert r"Bogus\nZone" in text  # repr renders the newline escaped


async def test_get_server_timezones_windows_id_resolves(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A recognized Windows display Id in m:Ids is accepted (r5d-item-05): no
    WARNING, and the response echoes back the Windows Id/display name, not
    the underlying IANA key."""
    _, client = ews
    with caplog.at_level(logging.WARNING, logger=_GSTZ_LOGGER):
        (message,) = await _make_client(client).get_server_timezones("Pacific Standard Time")
    assert message.get("ResponseClass") == "Success"
    definitions = message.find(_m("TimeZoneDefinitions"))
    assert definitions is not None
    (zone,) = definitions.findall(_t("TimeZoneDefinition"))
    assert zone.get("Id") == "Pacific Standard Time"
    assert zone.get("Name") == "(UTC-08:00) Pacific Time (US & Canada)"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == []


async def test_get_server_timezones_windows_id_full_has_rules(ews: Fixture) -> None:
    """full=True on a Windows-Id request still builds Std+Dlt Periods and the
    2 RecurringDayTransitions — proving the Win->IANA translation feeds the
    rule builder, not just the Id/Name echo."""
    _, client = ews
    (message,) = await _make_client(client).get_server_timezones("Pacific Standard Time", full=True)
    definitions = message.find(_m("TimeZoneDefinitions"))
    assert definitions is not None
    (zone,) = definitions.findall(_t("TimeZoneDefinition"))
    assert zone.get("Id") == "Pacific Standard Time"
    assert zone.get("Name") == "(UTC-08:00) Pacific Time (US & Canada)"
    periods = zone.find(_t("Periods"))
    assert periods is not None and len(periods.findall(_t("Period"))) == 2  # Std + Dlt
    groups = zone.find(_t("TransitionsGroups"))
    assert groups is not None
    transitions = groups.findall(f"{_t('TransitionsGroup')}/{_t('RecurringDayTransition')}")
    assert len(transitions) == 2  # into Dlt and back into Std


async def test_get_server_timezones_bogus_id_still_warns(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """The Windows-Id translation (r5d-item-05) does not disturb the existing
    unresolvable-id path: Bogus/Zone + America/New_York still yields exactly
    one WARNING naming only the unresolvable id."""
    _, client = ews
    with caplog.at_level(logging.WARNING, logger=_GSTZ_LOGGER):
        (message,) = await _make_client(client).get_server_timezones(
            "America/New_York", "Bogus/Zone"
        )
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    definitions = message.find(_m("TimeZoneDefinitions"))
    assert definitions is not None
    (zone,) = definitions.findall(_t("TimeZoneDefinition"))
    assert zone.get("Id") == "America/New_York"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    text = warnings[0].getMessage()
    assert "Bogus/Zone" in text
    assert "America/New_York" not in text


async def test_get_server_timezones_path_hostile_id_skips(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """The PR#15 `except (KeyError, ValueError, OSError)` guard (getservertimezones.py)
    still catches a path-hostile requested id: skipped with one WARNING, never
    a 500 (ZoneInfo raises ValueError on POSIX and OSError(EINVAL) on Windows
    tzdata for the same input; both are caught by the same except tuple)."""
    _, client = ews
    with caplog.at_level(logging.WARNING, logger=_GSTZ_LOGGER):
        (message,) = await _make_client(client).get_server_timezones(
            "America/New_York", "../../../etc/passwd"
        )
    assert message.get("ResponseClass") == "Success"
    assert _response_code(message) == "NoError"
    definitions = message.find(_m("TimeZoneDefinitions"))
    assert definitions is not None
    (zone,) = definitions.findall(_t("TimeZoneDefinition"))  # only the resolvable id
    assert zone.get("Id") == "America/New_York"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "../../../etc/passwd" in warnings[0].getMessage()
