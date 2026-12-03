"""An attendee with no answer yet reads "response unknown" on the organizer's copy.

The owner's call (2026-10-13), as Exchange serves a fresh invitation and [MS-ASCAL] 2.2.2.5 /
MSASCAL_S02_TC01 (R568) expect: on a meeting this mailbox ORGANIZES, an attendee nobody has heard
from is AttendeeStatus 0 on the phone and ResponseType ``Unknown`` on the Mac, with no
LastResponseTime (Unknown is not an answer). It is chosen when the item is served -- the row stores
nothing -- so meetings that already exist get it too. The answers (2 / 3 / 4) and the "asked again"
5 after a reschedule are served as stored; an attendee's own copy of someone else's meeting and a
personal appointment keep serving no status. Protocol-level views: scenario C15.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from pyexchangeserver.eas.dataclasses.calendar import CALENDAR
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.serializers import serialize_item
from pyexchangeserver.meetings import RESPONSE_TIMES_KEY, served_attendee_status
from pyexchangeserver.store import (
    Item,
    ItemProperty,
    Mailbox,
    Recipient,
    RecipientType,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

OWNER = "olivia@example.com"
SAM, PAT, NINA = "sam@gmail.example", "pat@gmail.example", "nina@gmail.example"
_PT = 0x1F


def _mailbox(session: Session) -> Mailbox:
    user = user_by_address(session, OWNER)
    assert user is not None
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
    assert mailbox is not None
    return mailbox


def _item(session: Session, status: str, answers: dict[str, int | None]) -> Item:
    """A calendar item with MeetingStatus ``status`` and one required attendee per ``answers``."""
    calendar = folder_by_role(session, _mailbox(session).id, SpecialFolder.CALENDAR)
    assert calendar is not None
    props = {
        "UID": "unknown-uid",
        "MeetingStatus": status,
        "StartTime": "20260727T090000Z",
        "EndTime": "20260727T100000Z",
    }
    return create_item(
        session,
        folder=calendar,
        message_class="IPM.Appointment",
        subject="Planning",
        properties=[
            ItemProperty(prop_key=f"eas:Calendar:{k}", prop_type=_PT, value_text=v)
            for k, v in props.items()
        ]
        + [
            ItemProperty(
                prop_key=RESPONSE_TIMES_KEY,
                prop_type=_PT,
                value_text=json.dumps({SAM: "20260801T100000Z"}),
            )
        ],
        recipients=[
            Recipient(
                recipient_type=RecipientType.TO,
                email_address=address,
                display_name=address.split("@")[0],
                attendee_status=answer,
                attendee_type=1,
            )
            for address, answer in answers.items()
        ],
    )


def _eas(item: Item) -> dict[str, str | None]:
    """Attendee -> the AttendeeStatus the phone is sent (None: the element is absent)."""
    app = CALENDAR.serialize(item, [])
    holder = app.find("Attendees")
    statuses: dict[str, str | None] = {}
    for person in holder.children if holder is not None else []:
        email, status = person.find("Email"), person.find("AttendeeStatus")
        assert isinstance(email, Element) and email.text
        statuses[email.text] = status.text if status is not None else None
    return statuses


def _ews(item: Item) -> dict[str, tuple[str | None, bool]]:
    """Attendee -> (ResponseType, has a LastResponseTime) as the Mac's GetItem lists them."""
    xml = serialize_item(item, "AllProperties")
    found: dict[str, tuple[str | None, bool]] = {}
    for block in re.findall(r"<t:Attendee>.*?</t:Attendee>", xml):
        email = re.search(r"<t:EmailAddress>(.*?)</t:EmailAddress>", block)
        response = re.search(r"<t:ResponseType>(.*?)</t:ResponseType>", block)
        assert email is not None
        found[email.group(1)] = (
            response.group(1) if response else None,
            "<t:LastResponseTime>" in block,
        )
    return found


def _session(tmp_path: Path) -> Session:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'unknown.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw", display_name="Olivia")
    return factory()


def test_the_organizers_copy_serves_unknown_for_an_attendee_with_no_answer(
    tmp_path: Path,
) -> None:
    session = _session(tmp_path)
    try:
        item = _item(session, "1", {SAM: None})
        assert _eas(item) == {SAM: "0"}
        assert _ews(item) == {SAM: ("Unknown", False)}  # Unknown is not an answer: no time
    finally:
        session.rollback()
        session.close()


def test_an_answer_is_served_as_stored_and_the_rest_stay_unknown(tmp_path: Path) -> None:
    session = _session(tmp_path)
    try:
        item = _item(session, "1", {SAM: 3, PAT: 4, NINA: None})
        assert _eas(item) == {SAM: "3", PAT: "4", NINA: "0"}
        assert _ews(item) == {
            SAM: ("Accept", True),  # an answer carries its time
            PAT: ("Decline", False),  # (none was recorded for Pat in this fixture)
            NINA: ("Unknown", False),
        }
    finally:
        session.rollback()
        session.close()


def test_after_a_reschedule_the_asked_again_5_is_kept(tmp_path: Path) -> None:
    session = _session(tmp_path)
    try:
        item = _item(session, "1", {SAM: 5, NINA: None})
        assert _eas(item) == {SAM: "5", NINA: "0"}
        assert _ews(item) == {SAM: ("NoResponseReceived", False), NINA: ("Unknown", False)}
    finally:
        session.rollback()
        session.close()


def test_a_cancelled_organizer_meeting_still_serves_unknown(tmp_path: Path) -> None:
    session = _session(tmp_path)
    try:
        item = _item(session, "5", {SAM: None})  # organizer, cancelled
        assert _eas(item) == {SAM: "0"}
    finally:
        session.rollback()
        session.close()


def test_an_attendees_own_copy_and_a_personal_appointment_serve_no_status(
    tmp_path: Path,
) -> None:
    session = _session(tmp_path)
    try:
        theirs = _item(session, "3", {SAM: None})  # received: someone else organizes
        assert _eas(theirs) == {SAM: None}
        assert _ews(theirs) == {SAM: (None, False)}
        cancelled = _item(session, "7", {SAM: None})  # their copy, cancelled
        assert _eas(cancelled) == {SAM: None}
        personal = _item(session, "0", {SAM: None})  # nobody was invited
        assert _eas(personal) == {SAM: None}
        assert _ews(personal) == {SAM: (None, False)}
    finally:
        session.rollback()
        session.close()


def test_the_served_status_is_not_stored(tmp_path: Path) -> None:
    session = _session(tmp_path)
    try:
        item = _item(session, "1", {SAM: None})
        (recipient,) = item.recipients
        assert served_attendee_status(item, recipient) == 0
        assert recipient.attendee_status is None  # a serve-time default: no migration
    finally:
        session.rollback()
        session.close()
