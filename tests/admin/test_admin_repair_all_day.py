"""``pyexchange-admin repair-all-day`` -- all-day events stored before the date model (b4-07).

A Mac's all-day event used to be stored as the INSTANTS of its local midnight with the zone dropped
(``20261021T230000Z`` for 22 October in London, the live repro of X-01). The readers find the date
such a row stands for, but a phone holding the old copy keeps it until the item changes, and a
series cannot be moved by a reader: this command writes the rows in the date-range-plus-zone form
and bumps each change number, so every device is sent the corrected event once. A dry run unless
``--apply``; a second run changes nothing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import NamedTuple

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin import repair_all_day
from pyexchangeserver.admin.cli import main
from pyexchangeserver.content.calzone import identify, zone_from_blob
from pyexchangeserver.content.tzblob import encode_timezone
from pyexchangeserver.ews.extended_property import ExtendedFieldURI, store_key
from pyexchangeserver.ews.fieldmaps import PT_UNICODE
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

ALICE = "alice@example.com"
START, END, ALL_DAY = "eas:Calendar:StartTime", "eas:Calendar:EndTime", "eas:Calendar:AllDayEvent"
ZONE = "eas:Calendar:Timezone"
RECURRENCE = "eas:Calendar:_recurrence"
EXCEPTIONS = "eas:Calendar:_exceptions"
MAC_ZONE = "ews:xprop:|A7B529B5-4B75-47A7-A24F-20743D6C55CD||CalendarTimeZone|"
WEEKLY_SUNDAYS = json.dumps({"type": 1, "interval": 1, "day_of_week": 1, "occurrences": 4})


class Env(NamedTuple):
    factory: sessionmaker[Session]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    url = f"sqlite+pysqlite:///{tmp_path / 'repair.db'}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    return Env(factory)


def _seed(
    env: Env, subject: str, props: dict[str, str], *, message_class: str = "IPM.Appointment"
) -> int:
    """A calendar item; returns its id."""
    with session_scope(env.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.CALENDAR.value,
            )
        )
        assert folder is not None
        item = create_item(
            session,
            folder=folder,
            message_class=message_class,
            subject=subject,
            properties=[
                ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value)
                for key, value in props.items()
            ],
        )
        return item.id


def _props(env: Env, item_id: int) -> tuple[dict[str, str | None], int]:
    with session_scope(env.factory) as session:
        item = session.get(Item, item_id)
        assert item is not None
        return {p.prop_key: p.value_text for p in item.properties}, item.change_number


def _legacy_mac_event(env: Env, subject: str = "Mac all-day") -> int:
    """What the Mac's CreateItem of 22 October, London, left in the store (the captured shape)."""
    return _seed(
        env,
        subject,
        {
            START: "20261021T230000Z",
            END: "20261022T230000Z",
            ALL_DAY: "1",
            MAC_ZONE: "Europe/London",
        },
    )


def test_the_mac_zone_key_is_the_one_the_server_stores_it_under() -> None:
    uri = ExtendedFieldURI(
        distinguished_property_set_id=None,
        property_set_id="A7B529B5-4B75-47A7-A24F-20743D6C55CD",
        property_tag=None,
        property_name="CalendarTimeZone",
        property_id=None,
        property_type="String",
    )
    assert store_key(uri) == repair_all_day._MAC_ZONE_KEY == MAC_ZONE


def test_a_dry_run_reports_and_writes_nothing(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    item_id = _legacy_mac_event(env)
    before = _props(env, item_id)

    assert main(["repair-all-day", ALICE]) == 0

    out = capsys.readouterr().out
    assert "DRY RUN" in out and "would be repaired: 1" in out
    assert "20261021T230000Z..20261022T230000Z -> 20261022T000000Z..20261023T000000Z" in out
    assert _props(env, item_id) == before


def test_apply_writes_the_dates_and_the_zone_the_mac_recorded(env: Env) -> None:
    item_id = _legacy_mac_event(env)
    _props_before, change_before = _props(env, item_id)

    assert main(["repair-all-day", ALICE, "--apply"]) == 0

    props, change_after = _props(env, item_id)
    assert (props[START], props[END]) == ("20261022T000000Z", "20261023T000000Z")
    assert props[ALL_DAY] == "1"
    zone = zone_from_blob(props[ZONE] or "")
    assert zone is not None and identify(zone, 2026).id == "GMT Standard Time"
    assert props[MAC_ZONE] == "Europe/London"  # the Mac's own record stays as it was
    assert change_after > change_before  # devices are sent the corrected event


def test_a_second_apply_changes_nothing(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    item_id = _legacy_mac_event(env)
    main(["repair-all-day", ALICE, "--apply"])
    once = _props(env, item_id)
    capsys.readouterr()

    assert main(["repair-all-day", ALICE, "--apply"]) == 0

    assert _props(env, item_id) == once
    out = capsys.readouterr().out
    assert "already dates (nothing to do): 1" in out and "repaired: 0" in out


def test_a_row_with_no_zone_anywhere_is_read_by_its_nearest_midnight(env: Env) -> None:
    item_id = _seed(
        env, "No zone", {START: "20261022T040000Z", END: "20261023T040000Z", ALL_DAY: "1"}
    )

    main(["repair-all-day", ALICE, "--apply"])

    props, _ = _props(env, item_id)
    assert (props[START], props[END]) == ("20261022T000000Z", "20261023T000000Z")
    assert ZONE not in props  # no zone was given, none is invented


def test_a_stored_zone_beats_the_macs_record(env: Env) -> None:
    item_id = _seed(
        env,
        "Zoned",
        {
            START: "20261022T040000Z",
            END: "20261023T040000Z",
            ALL_DAY: "1",
            ZONE: encode_timezone("America/New_York", year=2026),
            MAC_ZONE: "Europe/London",
        },
    )
    main(["repair-all-day", ALICE, "--apply"])
    props, _ = _props(env, item_id)
    assert (props[START], props[END]) == ("20261022T000000Z", "20261023T000000Z")
    assert props[ZONE] == encode_timezone("America/New_York", year=2026)  # untouched


@pytest.mark.parametrize(
    "props",
    [
        {START: "20261022T000000Z", END: "20261023T000000Z", ALL_DAY: "1"},  # already dates
        {START: "20261022T090000Z", END: "20261022T100000Z", ALL_DAY: "0"},  # timed
        {START: "20261022T090000Z", END: "20261022T100000Z"},  # no all-day flag at all
    ],
)
def test_what_is_not_a_legacy_all_day_event_is_never_touched(
    env: Env, props: dict[str, str]
) -> None:
    item_id = _seed(env, "Fine", props)
    before = _props(env, item_id)
    main(["repair-all-day", ALICE, "--apply"])
    assert _props(env, item_id) == before


def test_a_legacy_series_moves_with_its_exceptions(env: Env) -> None:
    """The series' occurrence keys were stepped from the stored instants: they move with the start,
    and the exception's own times become dates."""
    exceptions = json.dumps(
        {
            "20261031T230000Z": {"StartTime": "20261101T230000Z", "EndTime": "20261102T230000Z"},
            "20261107T230000Z": {"Deleted": True},
        }
    )
    item_id = _seed(
        env,
        "Chores",
        {
            START: "20261017T230000Z",
            END: "20261018T230000Z",
            ALL_DAY: "1",
            MAC_ZONE: "Europe/London",
            RECURRENCE: WEEKLY_SUNDAYS,
            EXCEPTIONS: exceptions,
        },
    )

    main(["repair-all-day", ALICE, "--apply"])

    props, _ = _props(env, item_id)
    assert (props[START], props[END]) == ("20261018T000000Z", "20261019T000000Z")
    moved = json.loads(props[EXCEPTIONS] or "{}")
    assert moved == {
        "20261101T000000Z": {"StartTime": "20261102T000000Z", "EndTime": "20261103T000000Z"},
        "20261108T000000Z": {"Deleted": True},
    }


def test_a_series_whose_exceptions_cannot_move_is_left_alone_and_reported(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    item_id = _seed(
        env,
        "Broken series",
        {
            START: "20261017T230000Z",
            END: "20261018T230000Z",
            ALL_DAY: "1",
            RECURRENCE: WEEKLY_SUNDAYS,
            EXCEPTIONS: "not json",
        },
    )
    before = _props(env, item_id)

    assert main(["repair-all-day", ALICE, "--apply"]) == 0

    assert _props(env, item_id) == before
    assert "left alone, needs a look" in capsys.readouterr().out


def test_an_item_that_changed_since_it_was_read_is_not_overwritten(env: Env) -> None:
    item_id = _legacy_mac_event(env)
    totals = repair_all_day.Totals()
    with session_scope(env.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        plans, _last, _read = repair_all_day._read_batch(
            session, mailbox.id, repair_all_day.Options(), 0, totals
        )
    (plan,) = plans
    with session_scope(env.factory) as session:  # a device edits it meanwhile
        item = session.get(Item, item_id)
        assert item is not None
        item.change_number += 1
    with session_scope(env.factory) as session:
        assert repair_all_day._apply(session, plan) is False
    assert _props(env, item_id)[0][START] == "20261021T230000Z"


def test_the_folder_option_limits_the_run_and_a_bad_name_is_refused(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    item_id = _legacy_mac_event(env)
    assert main(["repair-all-day", ALICE, "--folder", "inbox", "--apply"]) == 0
    assert _props(env, item_id)[0][START] == "20261021T230000Z"  # not in the inbox
    assert main(["repair-all-day", ALICE, "--folder", "calendar", "--apply"]) == 0
    assert _props(env, item_id)[0][START] == "20261022T000000Z"
    assert main(["repair-all-day", ALICE, "--folder", "nonesuch"]) == 1
    assert main(["repair-all-day", "nobody@example.com"]) == 1
    assert "no such user" in capsys.readouterr().err


def test_the_limit_stops_a_run_and_the_next_one_continues(env: Env) -> None:
    first = _legacy_mac_event(env, "One")
    second = _legacy_mac_event(env, "Two")

    main(["repair-all-day", ALICE, "--apply", "--limit", "1"])
    states = [_props(env, i)[0][START] for i in (first, second)]
    assert sorted(states) == ["20261021T230000Z", "20261022T000000Z"]

    main(["repair-all-day", ALICE, "--apply"])
    assert [_props(env, i)[0][START] for i in (first, second)] == ["20261022T000000Z"] * 2
