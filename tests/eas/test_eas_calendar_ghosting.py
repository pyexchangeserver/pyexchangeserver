"""Which calendar elements a Change keeps, by protocol version and airsync:Supported.

[MS-ASCMD] 2.2.3.179: the status of a ghostable element comes from the Supported element of the
priming Sync -- none: nothing is ghosted (an omitted element is deleted); a list: exactly the
listed elements are not ghosted; empty: everything is. Calendar's default flips at 16.0: "All
Calendar class properties are ghosted by default when protocol version 16.0 or 16.1 is used", and
[MS-ASCMD] 2.2.3.24 keeps an omitted calendar property unchanged for 16.x only ("This case does not
apply to protocol versions 2.5, 12.0, 12.1, 14.0, and 14.1"). The transport advertises only
16.0/16.1, so the older versions are exercised by calling the data class with the version chosen.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.commands.base import EasContext
from pyexchangeserver.eas.commands.sync import _apply_client_commands
from pyexchangeserver.eas.dataclasses.calendar import CALENDAR
from pyexchangeserver.eas.query import EasQuery
from pyexchangeserver.eas.transport import get_or_create_device
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import (
    Item,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.service import folder_by_role

ALICE = "alice@example.com"
CAROL = "carol@remote.example"


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ghost.db'}")
    init_schema(engine)
    made = create_session_factory(engine)
    with session_scope(made) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return made


def _full() -> Element:
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text="Kickoff"))
    app.add(Element("Calendar", "StartTime", text="20260715T140000Z"))
    app.add(Element("Calendar", "EndTime", text="20260715T150000Z"))
    app.add(Element("Calendar", "Reminder", text="15"))
    app.add(Element("Calendar", "Location", text="Room 1"))
    people = app.add(Element("Calendar", "Attendees"))
    person = people.add(Element("Calendar", "Attendee"))
    person.add(Element("Calendar", "Email", text=CAROL))
    person.add(Element("Calendar", "Name", text="Carol"))
    return app


def _retitle(subject: str = "Kickoff v2") -> Element:
    app = Element("AirSync", "ApplicationData")
    app.add(Element("Calendar", "Subject", text=subject))
    return app


def _apply(
    factory: sessionmaker[Session],
    version: str,
    supported: list[str] | None,
    command: str,
    app: Element,
    server_id: str | None = None,
) -> None:
    """One Sync Add/Change of Alice's calendar, as a request of protocol ``version`` whose
    priming Sync declared ``supported`` (None: no Supported element)."""
    with session_scope(factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        query = EasQuery("Sync", "dev1", "Android", protocol_version=version)
        ctx = EasContext(session, user, get_or_create_device(session, user, query), query, None)
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        commands = Element("AirSync", "Commands")
        entry = commands.add(Element("AirSync", command))
        if server_id is None:
            entry.add(Element("AirSync", "ClientId", text="c1"))
        else:
            entry.add(Element("AirSync", "ServerId", text=server_id))
        entry.add(app)
        collection = Element("AirSync", "Collection")
        collection.add(commands)
        _apply_client_commands(ctx, collection, calendar, CALENDAR, supported, [])


def _appointment(session: Session) -> Item:
    item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
    assert item is not None
    return item


def _state(factory: sessionmaker[Session], version: str, supported: list[str] | None) -> dict:
    """Add the full item, apply a Subject-only Change at ``version``, report what survived."""
    _apply(factory, version, supported, "Add", _full())
    with session_scope(factory) as session:
        mid = str(_appointment(session).mid)
    _apply(factory, version, supported, "Change", _retitle(), mid)
    with session_scope(factory) as session:
        item = _appointment(session)
        props = {p.prop_key: p.value_text for p in item.properties}
        return {
            "subject": item.subject,
            "reminder": props.get("eas:Calendar:Reminder"),
            "location": props.get("eas:Calendar:Location"),
            "start": props.get("eas:Calendar:StartTime"),
            "attendees": [r.email_address for r in item.recipients],
        }


KEPT = {
    "subject": "Kickoff v2",
    "reminder": "15",
    "location": "Room 1",
    "start": "20260715T140000Z",
    "attendees": [CAROL],
}
DELETED = {
    "subject": "Kickoff v2",
    "reminder": None,
    "location": None,
    "start": None,
    "attendees": [],
}


@pytest.mark.parametrize("version", ["16.0", "16.1"])
def test_16x_without_a_supported_element_ghosts_every_element(
    factory: sessionmaker[Session], version: str
) -> None:
    assert _state(factory, version, None) == KEPT


@pytest.mark.parametrize("version", ["2.5", "12.0", "12.1", "14.0", "14.1"])
def test_before_16_without_a_supported_element_nothing_is_ghosted(
    factory: sessionmaker[Session], version: str
) -> None:
    assert _state(factory, version, None) == DELETED


@pytest.mark.parametrize("version", ["14.1", "16.1"])
def test_an_empty_supported_element_ghosts_everything(
    factory: sessionmaker[Session], version: str
) -> None:
    assert _state(factory, version, []) == KEPT


@pytest.mark.parametrize("version", ["14.1", "16.1"])
def test_a_supported_list_replaces_exactly_the_listed_elements(
    factory: sessionmaker[Session], version: str
) -> None:
    kept_and_gone = _state(factory, version, ["Subject", "Location", "Attendees"])
    assert kept_and_gone == {
        "subject": "Kickoff v2",
        "reminder": "15",  # not listed: ghosted
        "location": None,  # listed and omitted: deleted
        "start": "20260715T140000Z",  # not listed: ghosted
        "attendees": [],  # listed and omitted: deleted
    }


def _added_props(factory: sessionmaker[Session], version: str) -> dict[str, str | None]:
    _apply(factory, version, None, "Add", _full())
    with session_scope(factory) as session:
        return {p.prop_key: p.value_text for p in _appointment(session).properties}


def test_an_add_from_16_gets_the_server_owned_fields(factory: sessionmaker[Session]) -> None:
    """From 16.0 the server owns DtStamp / UID / organizer / MeetingStatus ([MS-ASCAL] 2.2.2.18 /
    28 / 35 / 36 / 46): it fills what the Add did not send."""
    props = _added_props(factory, "16.1")
    assert props["eas:Calendar:OrganizerEmail"] == ALICE
    assert props["eas:Calendar:OrganizerName"] == "Alice Example"
    assert props["eas:Calendar:UID"] and (props["eas:Calendar:DtStamp"] or "").endswith("Z")
    assert props["eas:Calendar:MeetingStatus"] == "1"  # it has a guest: Carol


def test_an_add_before_16_mints_no_identity(factory: sessionmaker[Session]) -> None:
    """Before 16.0 the client sends its own and mails its own invitations; the meeting protocol
    gate (test_eas_meeting_protocol_gate.py) pins the same."""
    props = _added_props(factory, "14.1")
    assert not {"UID", "DtStamp", "OrganizerEmail", "MeetingStatus"} & {
        key.rsplit(":", 1)[-1] for key in props
    }
