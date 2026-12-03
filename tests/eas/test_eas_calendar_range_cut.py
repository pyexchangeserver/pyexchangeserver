"""A Change that only moves where a series ENDS keeps the edits still inside it.

iOS "this and all future events": the OLD series gets a Change whose Recurrence is the same
pattern with a new ``Until`` (or ``Occurrences``) -- the series is cut off, and the occurrences
edited before the cut keep their edits while the ones the new end leaves outside the series go.
Anything else that renames the occurrences -- another pattern, a moved series start -- still drops
them all, as the iMIP merge does for any changed range (an organizer's REQUEST restates the series).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.content.calzone import zone_for_iana
from pyexchangeserver.eas.commands.base import EasContext
from pyexchangeserver.eas.commands.sync import _apply_client_commands
from pyexchangeserver.eas.dataclasses.calendar import CALENDAR, EXCEPTIONS_KEY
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
START, END = "20260706T090000Z", "20260706T093000Z"  # a Monday
SECOND = "2026-07-13T09:00:00.000Z"  # occurrence 2
FIFTH = "2026-08-03T09:00:00.000Z"
SIXTH = "2026-08-10T09:00:00.000Z"
SEVENTH = "2026-08-17T09:00:00.000Z"
WEEKLY = {"Type": "1", "Interval": "1", "DayOfWeek": "2", "FirstDayOfWeek": "0"}


@pytest.fixture
def factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'cut.db'}")
    init_schema(engine)
    made = create_session_factory(engine)
    with session_scope(made) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return made


def _series(recurrence: dict[str, str], *, start: str = START, end: str = END) -> Element:
    """The whole item as the phone sends it, on the Add and on every Change of the series."""
    app = Element("AirSync", "ApplicationData")
    for tag, value in (
        ("Subject", "Standup"),
        ("StartTime", start),
        ("EndTime", end),
        ("AllDayEvent", "0"),
    ):
        app.add(Element("Calendar", tag, text=value))
    holder = app.add(Element("Calendar", "Recurrence"))
    for tag, value in recurrence.items():
        holder.add(Element("Calendar", tag, text=value))
    return app


def _only_recurrence(recurrence: dict[str, str]) -> Element:
    """A partial Change: just the Recurrence (16.x ghosts everything it does not name)."""
    app = Element("AirSync", "ApplicationData")
    holder = app.add(Element("Calendar", "Recurrence"))
    for tag, value in recurrence.items():
        holder.add(Element("Calendar", tag, text=value))
    return app


@dataclass
class _OccurrenceEdit:
    """A one-occurrence Change: the InstanceId is a child of the Change, beside the ServerId
    ([MS-ASAIRS] 2.2.2.25); the ApplicationData holds only the changed fields."""

    instance_id: str
    app: Element


def _occurrence(instance_id: str, **fields: str) -> _OccurrenceEdit:
    app = Element("AirSync", "ApplicationData")
    for tag, value in fields.items():
        app.add(Element("Calendar", tag, text=value))
    return _OccurrenceEdit(instance_id, app)


def _apply(
    factory: sessionmaker[Session],
    command: str,
    app: Element | _OccurrenceEdit,
    server_id: str | None = None,
) -> None:
    """One 16.1 Sync Add / Change of Alice's calendar."""
    with session_scope(factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        query = EasQuery("Sync", "dev1", "iPhone", protocol_version="16.1")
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
        if isinstance(app, _OccurrenceEdit):
            entry.add(Element("AirSyncBase", "InstanceId", text=app.instance_id))
            app = app.app
        entry.add(app)
        collection = Element("AirSync", "Collection")
        collection.add(commands)
        _apply_client_commands(ctx, collection, calendar, CALENDAR, None, [])


def _series_with_edits(factory: sessionmaker[Session]) -> str:
    """An open weekly series whose 2nd and 6th occurrences were edited and 7th deleted."""
    _apply(factory, "Add", _series(WEEKLY))
    with session_scope(factory) as session:
        mid = str(_appointment(session).mid)
    _apply(factory, "Change", _occurrence(SECOND, Subject="second"), mid)
    _apply(factory, "Change", _occurrence(SIXTH, Subject="sixth"), mid)
    with session_scope(factory) as session:
        item = _appointment(session)
        exceptions = json.loads(_props(item)[EXCEPTIONS_KEY] or "{}")
        exceptions["20260817T090000Z"] = {"Deleted": True}  # the 7th
        _set(item, EXCEPTIONS_KEY, json.dumps(exceptions))
    return mid


def _appointment(session: Session) -> Item:
    item = session.scalar(select(Item).where(Item.message_class == "IPM.Appointment"))
    assert item is not None
    return item


def _props(item: Item) -> dict[str, str | None]:
    return {p.prop_key: p.value_text for p in item.properties}


def _set(item: Item, key: str, value: str) -> None:
    for prop in item.properties:
        if prop.prop_key == key:
            prop.value_text = value
            return
    raise AssertionError(key)


def _stored_keys(factory: sessionmaker[Session]) -> list[str]:
    with session_scope(factory) as session:
        raw = _props(_appointment(session)).get(EXCEPTIONS_KEY)
        return sorted(json.loads(raw)) if raw else []


def _served_instances(factory: sessionmaker[Session]) -> list[str]:
    """The InstanceIds of the Exceptions stream the item is served with."""
    with session_scope(factory) as session:
        app = CALENDAR.serialize(_appointment(session), [])
        holder = app.find("Exceptions")
        instances = [node.find("InstanceId") for node in (holder.children if holder else [])]
        return sorted(instance.text or "" for instance in instances if instance is not None)


# -- a cut: the same pattern, another end -----------------------------------------------------


def test_an_until_cut_keeps_the_edits_before_it_and_drops_those_after(
    factory: sessionmaker[Session],
) -> None:
    mid = _series_with_edits(factory)
    assert _stored_keys(factory) == ["20260713T090000Z", "20260810T090000Z", "20260817T090000Z"]

    # Cut after the 4th occurrence (27 July): "this and all future events" from the 5th.
    _apply(factory, "Change", _series({**WEEKLY, "Until": "20260727T235959Z"}), mid)

    assert _stored_keys(factory) == ["20260713T090000Z"]
    assert _served_instances(factory) == [SECOND]  # and so served


def test_an_occurrence_count_cut_keeps_the_edits_before_it_and_drops_those_after(
    factory: sessionmaker[Session],
) -> None:
    mid = _series_with_edits(factory)

    _apply(factory, "Change", _series({**WEEKLY, "Occurrences": "4"}), mid)

    assert _stored_keys(factory) == ["20260713T090000Z"]
    assert _served_instances(factory) == [SECOND]


def test_a_cut_made_by_a_change_naming_only_the_recurrence(
    factory: sessionmaker[Session],
) -> None:
    mid = _series_with_edits(factory)

    _apply(factory, "Change", _only_recurrence({**WEEKLY, "Until": "20260727T235959Z"}), mid)

    assert _stored_keys(factory) == ["20260713T090000Z"]


def test_a_cut_that_leaves_every_edit_outside_the_series_leaves_none(
    factory: sessionmaker[Session],
) -> None:
    mid = _series_with_edits(factory)

    _apply(factory, "Change", _series({**WEEKLY, "Occurrences": "1"}), mid)  # only 6 July

    assert _stored_keys(factory) == []
    assert _served_instances(factory) == []
    with session_scope(factory) as session:
        assert EXCEPTIONS_KEY not in _props(_appointment(session))


def test_a_cut_keeps_a_deleted_occurrence_before_it_too(factory: sessionmaker[Session]) -> None:
    mid = _series_with_edits(factory)
    _apply(factory, "Change", _series(WEEKLY), mid)  # a resend: nothing changes
    with session_scope(factory) as session:
        item = _appointment(session)
        exceptions = json.loads(_props(item)[EXCEPTIONS_KEY] or "{}")
        exceptions["20260720T090000Z"] = {"Deleted": True}  # the 3rd
        _set(item, EXCEPTIONS_KEY, json.dumps(exceptions))

    _apply(factory, "Change", _series({**WEEKLY, "Until": "20260727T235959Z"}), mid)

    assert _stored_keys(factory) == ["20260713T090000Z", "20260720T090000Z"]


def test_a_daily_cut_drops_the_edit_of_the_first_day_it_takes_away(
    factory: sessionmaker[Session],
) -> None:
    """The day after a daily series' last occurrence is the nearest an edit can lie outside it."""
    daily = {"Type": "0", "Interval": "1"}
    _apply(factory, "Add", _series(daily))
    with session_scope(factory) as session:
        mid = str(_appointment(session).mid)
    for day in ("2026-07-09", "2026-07-10", "2026-07-11"):
        _apply(factory, "Change", _occurrence(f"{day}T09:00:00.000Z", Subject=day), mid)

    _apply(factory, "Change", _series({**daily, "Occurrences": "4"}), mid)  # 6 .. 9 July

    assert _stored_keys(factory) == ["20260709T090000Z"]
    assert _served_instances(factory) == ["2026-07-09T09:00:00.000Z"]


def test_a_cut_of_a_series_in_a_zone_judges_the_edits_in_its_wall_clock(
    factory: sessionmaker[Session],
) -> None:
    """A London series at 09:00 local starts in GMT and moves to BST on 29 March: its occurrences
    are 09:00Z, then 08:00Z; the edit before the cut survives it whichever offset it is in."""
    zone = zone_for_iana("Europe/London", 2026)
    assert zone is not None
    london = _series(WEEKLY, start="20260323T090000Z", end="20260323T093000Z")
    london.add(Element("Calendar", "Timezone", text=zone.blob))
    _apply(factory, "Add", london)
    with session_scope(factory) as session:
        mid = str(_appointment(session).mid)
    _apply(factory, "Change", _occurrence("2026-03-30T08:00:00.000Z", Subject="first BST"), mid)
    _apply(factory, "Change", _occurrence("2026-04-20T08:00:00.000Z", Subject="later"), mid)

    cut = _series(
        {**WEEKLY, "Until": "20260406T235959Z"}, start="20260323T090000Z", end="20260323T093000Z"
    )
    cut.add(Element("Calendar", "Timezone", text=zone.blob))
    _apply(factory, "Change", cut, mid)

    assert _stored_keys(factory) == ["20260330T080000Z"]


def test_letting_a_series_run_longer_keeps_every_edit(factory: sessionmaker[Session]) -> None:
    _apply(factory, "Add", _series({**WEEKLY, "Occurrences": "8"}))
    with session_scope(factory) as session:
        mid = str(_appointment(session).mid)
    _apply(factory, "Change", _occurrence(SECOND, Subject="second"), mid)
    _apply(factory, "Change", _occurrence(SIXTH, Subject="sixth"), mid)

    _apply(factory, "Change", _series({**WEEKLY, "Occurrences": "12"}), mid)

    assert _stored_keys(factory) == ["20260713T090000Z", "20260810T090000Z"]
    _apply(factory, "Change", _series(WEEKLY), mid)  # no end at all
    assert _stored_keys(factory) == ["20260713T090000Z", "20260810T090000Z"]


# -- a rewrite: another pattern or a moved start still renames every occurrence ---------------


@pytest.mark.parametrize(
    "recurrence",
    [
        {**WEEKLY, "Interval": "2"},
        {**WEEKLY, "DayOfWeek": "4"},
        {"Type": "0", "Interval": "1"},
        {**WEEKLY, "Interval": "2", "Until": "20260727T235959Z"},  # a cut AND a new pattern
    ],
)
def test_a_changed_pattern_still_drops_every_edit(
    factory: sessionmaker[Session], recurrence: dict[str, str]
) -> None:
    mid = _series_with_edits(factory)

    _apply(factory, "Change", _series(recurrence), mid)

    assert _stored_keys(factory) == []


def test_a_moved_series_start_still_drops_every_edit_even_with_a_cut(
    factory: sessionmaker[Session],
) -> None:
    mid = _series_with_edits(factory)

    _apply(
        factory,
        "Change",
        _series(
            {**WEEKLY, "Until": "20260727T235959Z"},
            start="20260706T100000Z",
            end="20260706T103000Z",
        ),
        mid,
    )

    assert _stored_keys(factory) == []


def test_ending_the_repeat_altogether_still_drops_every_edit(
    factory: sessionmaker[Session],
) -> None:
    mid = _series_with_edits(factory)
    app = _series(WEEKLY)
    app.children = [c for c in app.children if c.tag != "Recurrence"]
    app.add(Element("Calendar", "Recurrence"))  # the empty element: "no repeat"

    _apply(factory, "Change", app, mid)

    assert _stored_keys(factory) == []
    with session_scope(factory) as session:
        assert "eas:Calendar:_recurrence" not in _props(_appointment(session))
