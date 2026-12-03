"""Recurrence RRULE round-trips and the recurring-invite accept flow.

Covers ``from_rrule`` as the inverse of ``to_rrule`` (with the guards for
unknown Type / garbage masks / garbage RRULEs), and the end-to-end path: an
inbound recurring iMIP invite surfaces InstanceType=1, and accepting it
materialises a RECURRING appointment, not a one-off.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.imip import Party, build_meeting_email, build_vcalendar
from pyexchangeserver.content.recurrence import (
    DAILY,
    LAST_DAY_OF_MONTH,
    MONTHLY_NTH,
    WEEKLY,
    YEARLY,
    Recurrence,
    from_rrule,
    to_rrule,
)
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.calendar import (
    EXCEPTIONS_KEY,
    RECURRENCE_KEY,
    CalendarClass,
)
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.meetings import materialise_appointment
from pyexchangeserver.store import (
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

# --- pure conversion round-trips ---------------------------------------------- #


@pytest.mark.parametrize(
    "rec",
    [
        Recurrence(type=DAILY, interval=3, occurrences=5),
        Recurrence(type=WEEKLY, day_of_week=2, until="20261231T000000Z"),
        Recurrence(type=MONTHLY_NTH, interval=2, day_of_week=1, week_of_month=2, occurrences=6),
        Recurrence(type=MONTHLY_NTH, day_of_week=32, week_of_month=5),  # last Friday
        Recurrence(type=MONTHLY_NTH, day_of_week=LAST_DAY_OF_MONTH),  # last day of month
        Recurrence(type=YEARLY, month_of_year=7, day_of_month=4),
    ],
)
def test_from_rrule_inverts_to_rrule(rec: Recurrence) -> None:
    assert from_rrule(to_rrule(rec)) == rec


def test_to_rrule_unknown_type_yields_empty_string() -> None:
    assert to_rrule(Recurrence(type=4)) == ""  # 4 is not a defined EAS Type
    assert to_rrule(Recurrence(type=99)) == ""


def test_weekly_rrule_omits_byday_for_garbage_mask() -> None:
    assert to_rrule(Recurrence(type=WEEKLY, day_of_week=0)) == "FREQ=WEEKLY"
    assert to_rrule(Recurrence(type=WEEKLY, day_of_week=128)) == "FREQ=WEEKLY"


def test_from_rrule_rejects_garbage() -> None:
    assert from_rrule("") is None
    assert from_rrule("FREQ=SECONDLY") is None  # unsupported frequency
    assert from_rrule("complete garbage") is None


# --- end-to-end: recurring invite -> InstanceType=1 -> recurring appointment --- #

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


#: The series invite's notes (DESCRIPTION), which the calendar copy shows.
SERIES_NOTES = "Weekly agenda"


def _deliver_invite(factory: sessionmaker[Session], *, rrule: str | None) -> None:
    organizer = Party(email="carol@remote.example", name="Carol")
    alice = Party(email="alice@example.com", name="Alice")
    vcalendar = build_vcalendar(
        uid="rec-uid-1",
        dtstamp="20260709T120000Z",
        dtstart="20260713T160000Z",
        dtend="20260713T170000Z",
        summary="Weekly design review",
        organizer=organizer,
        attendees=[alice],
        rrule=rrule,
        description=SERIES_NOTES,
    )
    raw = build_meeting_email(
        organizer=organizer,
        attendees=[alice],
        subject="Weekly design review",
        vcalendar=vcalendar,
    )
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, raw)


async def test_accepting_recurring_invite_yields_recurring_appointment(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory, rrule="FREQ=WEEKLY;BYDAY=MO;COUNT=8")
    eas_client = EasClient(client, username="alice@example.com", password="pw")

    # The stored request carries the recurrence, and EAS flags it recurring.
    with session_scope(factory) as session:
        request = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert request is not None
        rec_json = next(p.value_text for p in request.properties if p.prop_key == RECURRENCE_KEY)
        assert rec_json is not None
        assert Recurrence.from_json(rec_json) == Recurrence(
            type=WEEKLY, day_of_week=2, occurrences=8
        )

    inbox = _fid(factory, SpecialFolder.INBOX)
    key0 = _text(await eas_client.sync(inbox, "0"), "SyncKey")
    read = await eas_client.sync(inbox, key0, body_type=1)
    add = _child(read, "Commands", "Add")
    server_id = _text(add, "ServerId")
    mr = _child(add, "ApplicationData", "MeetingRequest")
    assert _text(mr, "InstanceType") == "1"  # recurring master, not a single meeting

    # Accepting materialises a RECURRING appointment.
    response = await eas_client.meeting_response(inbox, server_id, 1)
    result = _child(response, "Result")
    assert _text(result, "Status") == "1"
    calendar_id = _text(result, "CalendarId")

    with session_scope(factory) as session:
        appt = session.scalar(
            select(Item).where(
                Item.mid == int(calendar_id), Item.message_class == "IPM.Appointment"
            )
        )
        assert appt is not None
        rec_json = next(
            (p.value_text for p in appt.properties if p.prop_key == RECURRENCE_KEY), None
        )
        assert rec_json is not None, "accepted appointment lost its recurrence"
        assert Recurrence.from_json(rec_json) == Recurrence(
            type=WEEKLY, day_of_week=2, occurrences=8
        )

    # And it syncs back down to the client with a Recurrence element.
    calendar_fid = _fid(factory, SpecialFolder.CALENDAR)
    key0 = _text(await eas_client.sync(calendar_fid, "0"), "SyncKey")
    read = await eas_client.sync(calendar_fid, key0, body_type=1)
    app = _child(read, "Commands", "Add", "ApplicationData")
    rec_out = _child(app, "Recurrence")
    assert _text(rec_out, "Type") == "1"
    assert _text(rec_out, "DayOfWeek") == "2"
    assert _text(rec_out, "Occurrences") == "8"


async def test_single_invite_stays_instance_type_zero(eas: Fixture) -> None:
    factory, client = eas
    _deliver_invite(factory, rrule=None)
    eas_client = EasClient(client, username="alice@example.com", password="pw")

    inbox = _fid(factory, SpecialFolder.INBOX)
    key0 = _text(await eas_client.sync(inbox, "0"), "SyncKey")
    read = await eas_client.sync(inbox, key0, body_type=1)
    mr = _child(read, "Commands", "Add", "ApplicationData", "MeetingRequest")
    assert _text(mr, "InstanceType") == "0"


# --- B3.4: non-clobber apply of inbound iMIP exceptions ([MS-OXCICAL] 2.1.3.1.1.20.x) --- #
#
# An inbound RECURRENCE-ID override / EXDATE (parsed by B3.3 into the shared B3.0
# exception model) must MERGE into the attendee's stored appointment without
# collapsing the recurring series — the "reverting across devices" hole this bundle
# closes. Master UID / DTSTART mirror the ``_deliver_invite`` helper above.

_ORG = Party(email="carol@remote.example", name="Carol")
_ALICE = Party(email="alice@example.com", name="Alice")


def _vevent(*lines: str) -> str:
    return "\r\n".join(["BEGIN:VEVENT", *lines, "END:VEVENT"])


def _vcalendar(*vevents: str, method: str = "REQUEST") -> str:
    return (
        "\r\n".join(
            ["BEGIN:VCALENDAR", "PRODID:-//test//EN", "VERSION:2.0", f"METHOD:{method}", *vevents]
            + ["END:VCALENDAR"]
        )
        + "\r\n"
    )


def _invite_mail(vcalendar: str) -> bytes:
    return build_meeting_email(
        organizer=_ORG,
        attendees=[_ALICE],
        subject="Weekly design review",
        vcalendar=vcalendar,
        method="REQUEST",
    )


def _invite_mail_with_body(vcalendar: str, body_text: str) -> bytes:
    """Like :func:`_invite_mail` but with a caller-chosen plain body.

    ``build_meeting_email`` hardcodes the plain body to ``f"Meeting request:
    {subject}"``, so this tiny local builder (mirroring it, not touching
    content/imip.py) exists only to give an override REQUEST a body text
    distinguishable from the master's, for the body-not-carried assertion below.
    """
    message = EmailMessage()
    message["From"] = f"{_ORG.name} <{_ORG.email}>"
    message["To"] = _ALICE.email
    message["Subject"] = "Weekly design review"
    message.set_content(body_text)
    message.add_alternative(vcalendar, subtype="calendar", params={"method": "REQUEST"})
    return message.as_bytes()


def _master_vevent(*, rrule: str = "FREQ=WEEKLY;COUNT=8", extra: tuple[str, ...] = ()) -> str:
    return _vevent(
        "UID:rec-uid-1",
        "DTSTAMP:20260709T120000Z",
        "DTSTART:20260713T160000Z",
        "DTEND:20260713T170000Z",
        "SUMMARY:Weekly design review",
        "ORGANIZER;CN=Carol:mailto:carol@remote.example",
        f"RRULE:{rrule}",
        *extra,
    )


def _override_vevent(
    *,
    recurrence_id: str = "20260720T160000Z",
    start: str = "20260720T180000Z",
    end: str = "20260720T190000Z",
    summary: str = "Weekly design review (moved)",
    extra: tuple[str, ...] = (),
) -> str:
    return _vevent(
        "UID:rec-uid-1",
        "DTSTAMP:20260714T120000Z",
        f"RECURRENCE-ID:{recurrence_id}",
        f"DTSTART:{start}",
        f"DTEND:{end}",
        f"SUMMARY:{summary}",
        "ORGANIZER;CN=Carol:mailto:carol@remote.example",
        *extra,
    )


def _rt_factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rt.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice")
    return factory


def _deliver_raw(factory: sessionmaker[Session], raw: bytes) -> None:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        deliver(session, mailbox, raw)


def _sole_appointment_props(factory: sessionmaker[Session]) -> dict[str, str | None]:
    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        return {p.prop_key: p.value_text for p in appt.properties}


def test_override_only_request_merges_and_keeps_series(tmp_path: Path) -> None:
    # (1) Master invite, then an override-only REQUEST (same UID): the appointment
    # keeps its recurrence and GAINS the per-occurrence exception (no series collapse).
    factory = _rt_factory(tmp_path)
    _deliver_invite(factory, rrule="FREQ=WEEKLY;COUNT=8")
    _deliver_raw(factory, _invite_mail(_vcalendar(_override_vevent())))

    props = _sole_appointment_props(factory)
    assert props.get(RECURRENCE_KEY) is not None  # the series survives
    assert json.loads(props[EXCEPTIONS_KEY] or "{}") == {
        "20260720T160000Z": {
            "StartTime": "20260720T180000Z",
            "EndTime": "20260720T190000Z",
            "Subject": "Weekly design review (moved)",
        }
    }


def test_override_only_request_does_not_change_appointment_body(tmp_path: Path) -> None:
    # The override_only branch of _place_tentative_appointment deliberately never
    # strips/rebuilds the series (that would collapse a recurring booking to a
    # single instance) and, per the same reasoning, never touches the body columns
    # either — only the full-master create/refresh branches carry the invite body
    # onto the appointment. A per-occurrence REQUEST with a different body must
    # therefore leave the stored appointment body exactly as the master left it.
    factory = _rt_factory(tmp_path)
    _deliver_invite(factory, rrule="FREQ=WEEKLY;COUNT=8")
    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        assert appt.body == SERIES_NOTES

    _deliver_raw(
        factory,
        _invite_mail_with_body(
            _vcalendar(_override_vevent(extra=("DESCRIPTION:A completely different body",))),
            "A completely different body",
        ),
    )

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        assert appt.body == SERIES_NOTES  # unchanged


def test_full_master_resend_same_pattern_keeps_exceptions(tmp_path: Path) -> None:
    # (2) A full-master re-send with the SAME pattern must not wipe the exception a
    # prior override merged in (the B3.0 same-series predicate keeps it).
    factory = _rt_factory(tmp_path)
    _deliver_invite(factory, rrule="FREQ=WEEKLY;COUNT=8")
    _deliver_raw(factory, _invite_mail(_vcalendar(_override_vevent())))
    _deliver_invite(factory, rrule="FREQ=WEEKLY;COUNT=8")  # identical master re-send

    props = _sole_appointment_props(factory)
    assert props.get(RECURRENCE_KEY) is not None
    assert "20260720T160000Z" in json.loads(props[EXCEPTIONS_KEY] or "{}")


def test_full_master_resend_same_pattern_preserves_body_and_attendees_exception(
    tmp_path: Path,
) -> None:
    # The same_series merge treats an exception entry as an opaque JSON
    # blob, so a same-pattern master resend must not thin out
    # a richer per-occurrence Body/Attendees entry any differently than a scalar one.
    factory = _rt_factory(tmp_path)
    _deliver_invite(factory, rrule="FREQ=WEEKLY;COUNT=8")
    _deliver_raw(factory, _invite_mail(_vcalendar(_override_vevent())))

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        _set_appt_exception(
            appt,
            "20260720T160000Z",
            {
                "Subject": "Weekly design review (moved)",
                "Body": {"Data": "bring slides", "Type": 1},
                "Attendees": [
                    {
                        "Email": "bob@example.com",
                        "Name": "Bob",
                        "AttendeeStatus": 2,
                        "AttendeeType": 1,
                    }
                ],
            },
        )

    _deliver_invite(factory, rrule="FREQ=WEEKLY;COUNT=8")  # identical master re-send

    props = _sole_appointment_props(factory)
    entry = json.loads(props[EXCEPTIONS_KEY] or "{}")["20260720T160000Z"]
    assert entry["Body"] == {"Data": "bring slides", "Type": 1}
    assert entry["Attendees"] == [
        {"Email": "bob@example.com", "Name": "Bob", "AttendeeStatus": 2, "AttendeeType": 1}
    ]


def test_full_master_resend_changed_rrule_drops_exceptions(tmp_path: Path) -> None:
    # (3) A re-send whose RRULE actually changed renames every occurrence, so the old
    # absolute-UTC InstanceIds no longer name valid occurrences — exceptions drop to
    # inbound-only (here: none).
    factory = _rt_factory(tmp_path)
    _deliver_invite(factory, rrule="FREQ=WEEKLY;COUNT=8")
    _deliver_raw(factory, _invite_mail(_vcalendar(_override_vevent())))
    _deliver_invite(factory, rrule="FREQ=WEEKLY;COUNT=10")  # changed pattern

    props = _sole_appointment_props(factory)
    assert props.get(RECURRENCE_KEY) is not None
    assert EXCEPTIONS_KEY not in props  # dropped, not carried forward


def test_exdate_invite_records_deleted_entry(tmp_path: Path) -> None:
    # (4) A master carrying EXDATE places the appointment with a Deleted exception for
    # the excluded occurrence.
    factory = _rt_factory(tmp_path)
    _deliver_raw(
        factory, _invite_mail(_vcalendar(_master_vevent(extra=("EXDATE:20260727T160000Z",))))
    )

    props = _sole_appointment_props(factory)
    assert props.get(RECURRENCE_KEY) is not None
    assert json.loads(props[EXCEPTIONS_KEY] or "{}") == {"20260727T160000Z": {"Deleted": True}}


def test_reaccept_after_local_edit_keeps_the_edit(tmp_path: Path) -> None:
    # (5) Accepting a recurring invite that bundled an override materialises the
    # appointment WITH the exception; a later local occurrence edit then survives a
    # re-accept of the SAME pattern (the meetings.refresh_appointment keep-rule).
    factory = _rt_factory(tmp_path)
    _deliver_raw(factory, _invite_mail(_vcalendar(_master_vevent(), _override_vevent())))
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        request = session.scalar(
            select(Item).where(Item.message_class == "IPM.Schedule.Meeting.Request")
        )
        assert request is not None

        # Accept: materialise refreshes the tentative appointment, carrying the override.
        materialise_appointment(session, calendar, request, 3)
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        materialised = json.loads(_appt_exceptions(appt))
        assert "20260720T160000Z" in materialised  # (5) accept materialises WITH exceptions

        # A local occurrence edit on the phone (a different occurrence).
        _set_appt_exception(appt, "20260803T160000Z", {"Subject": "phone edit"})

        # Re-accept the SAME pattern: the phone edit must NOT be wiped.
        materialise_appointment(session, calendar, request, 3)
        merged = json.loads(_appt_exceptions(appt))
        assert merged["20260803T160000Z"] == {"Subject": "phone edit"}  # the local edit kept
        assert "20260720T160000Z" in merged  # the organizer's override still present


def test_inbound_imip_and_eas_serialize_share_one_model(tmp_path: Path) -> None:
    # (6) The round-trip: after (1), the SAME appointment serializes through the B3.1
    # EAS emitter as a calendar:Exceptions stream — inbound iMIP and EAS emission
    # provably share the one B3.0 stored-exception model (the two-device intent).
    factory = _rt_factory(tmp_path)
    _deliver_invite(factory, rrule="FREQ=WEEKLY;COUNT=8")
    _deliver_raw(factory, _invite_mail(_vcalendar(_override_vevent())))

    with session_scope(factory) as session:
        appt = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
        assert appt is not None
        app = CalendarClass().serialize(appt, [])

    assert app.find("Recurrence") is not None
    exc = _child(app, "Exceptions", "Exception")
    assert _text(exc, "InstanceId") == "2026-07-20T16:00:00.000Z"  # B3.1 dotted form
    assert _text(exc, "Subject") == "Weekly design review (moved)"
    assert _text(exc, "StartTime") == "20260720T180000Z"


def test_ndr_embedding_full_request_files_as_note(tmp_path: Path) -> None:
    # (5c) The DSN/autoresponder poisoning guard: an external MTA's bounce embeds our
    # full REQUEST under a message/rfc822 part inside a multipart/report. It must NOT
    # classify as a meeting message — it files as IPM.Note and never touches the
    # calendar (RFC 3834 §2; the guard lives in imip._calendar_texts).
    factory = _rt_factory(tmp_path)
    invite = _invite_mail(_vcalendar(_master_vevent()))
    ndr = (
        b"From: postmaster@remote.example\r\n"
        b"To: alice@example.com\r\n"
        b"Subject: Undelivered Mail Returned to Sender\r\n"
        b'Content-Type: multipart/report; report-type=delivery-status; boundary="B"\r\n'
        b"\r\n"
        b"--B\r\n"
        b"Content-Type: text/plain\r\n\r\n"
        b"Delivery failed.\r\n"
        b"--B\r\n"
        b"Content-Type: message/rfc822\r\n\r\n" + invite + b"\r\n--B--\r\n"
    )
    _deliver_raw(factory, ndr)

    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox_item = session.scalar(select(Item).where(Item.message_class == "IPM.Note"))
        assert inbox_item is not None  # filed as a plain note, not a meeting request
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        appts = session.scalars(
            select(Item).where(
                Item.folder_id == calendar.id, Item.message_class == "IPM.Appointment"
            )
        ).all()
        assert appts == []  # the calendar is untouched


def _appt_exceptions(appt: Item) -> str:
    raw = next((p.value_text for p in appt.properties if p.prop_key == EXCEPTIONS_KEY), None)
    assert raw is not None
    return raw


def _set_appt_exception(appt: Item, instance_id: str, entry: dict[str, object]) -> None:
    """Simulate a device occurrence edit by folding one entry into the stored JSON."""
    exceptions = json.loads(_appt_exceptions(appt))
    exceptions[instance_id] = entry
    for prop in appt.properties:
        if prop.prop_key == EXCEPTIONS_KEY:
            prop.value_text = json.dumps(exceptions)
            return
