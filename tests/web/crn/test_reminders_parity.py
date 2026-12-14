"""Reminders parity: the web model stores what EWS stores for the same change, and what
it stores reads back over EAS Sync and EWS GetItem (XSD-validated by the suite's hook).

Reference client: EWS (macOS Reminders: CreateItem / UpdateItem of ``t:Task``, CreateFolder).
Documented differences, each asserted below:

* a TIME of day: EWS recovers the local date as ``(utc + 12h).date()`` (exact only for a local
  midnight); the web knows the user's zone and writes the true local date;
* the day a repeat-after-completion counts from is the day done in the USER's zone (EAS/EWS: the
  UTC date of the stamp);
* ``DateCompleted`` is "now" on both sides; only its presence and form are compared.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from pyexchangeserver import taskstate
from pyexchangeserver.eas.dataclasses import tasks as eas_tasks
from pyexchangeserver.ews import fieldmaps as ews
from pyexchangeserver.store import Folder, Item, ItemProperty
from pyexchangeserver.web.apps.reminders import model as m
from scenarios.devices import (
    mac_update_ok,
    reminder,
    repeat_of,
    repeating_reminder,
    set_field,
)

from .conftest import Box, World

LONDON = ZoneInfo("Europe/London")


@dataclass
class Stored:
    mid: int
    subject: str
    native_body_type: int | None
    body: str | None
    folder: str
    bag: dict[str, str | None]


def _tasks(box: Box) -> list[Stored]:
    """Every task of the mailbox, oldest first."""
    with box.factory() as session:
        found = []
        for item in session.scalars(
            select(Item).where(Item.mailbox_id == box.mailbox_id, Item.message_class == "IPM.Task")
        ):
            bag = dict(
                session.execute(
                    select(ItemProperty.prop_key, ItemProperty.value_text).where(
                        ItemProperty.item_id == item.id
                    )
                )
                .tuples()
                .all()
            )
            folder = session.get(Folder, item.folder_id)
            assert folder is not None
            found.append(
                Stored(
                    item.mid,
                    item.subject,
                    item.native_body_type,
                    item.body,
                    folder.display_name,
                    bag,
                )
            )
        return sorted(found, key=lambda s: s.mid)


def _comparable(stored: Stored, *, subject: str | None = None) -> dict[str, object]:
    """The task without its server-made values (ids; the completion time is checked apart)."""
    server_made = {eas_tasks.DATE_COMPLETED_KEY, taskstate.FILED_FROM_KEY}
    bag = {k: v for k, v in stored.bag.items() if k not in server_made}
    return {
        "subject": stored.subject if subject is None else subject,
        "native": stored.native_body_type,
        "body": stored.body,
        "folder": stored.folder,
        "bag": bag,
    }


def _stamped(stored: Stored) -> datetime | None:
    text = stored.bag.get(eas_tasks.DATE_COMPLETED_KEY)
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.000Z").replace(tzinfo=UTC) if text else None


def _web(box: Box, **fields: Any) -> m.Reminder:
    saved = box.write(m.create_reminder, LONDON, m.ReminderInput(**fields))
    assert saved.reminder is not None, saved.errors
    return saved.reminder


WEEKLY_MONDAY = (
    "<t:Recurrence><t:WeeklyRecurrence><t:Interval>1</t:Interval>"
    "<t:DaysOfWeek>Monday</t:DaysOfWeek></t:WeeklyRecurrence>"
    "<t:NoEndRecurrence><t:StartDate>2026-07-13Z</t:StartDate></t:NoEndRecurrence></t:Recurrence>"
)


def _ews_task(
    subject: str,
    *,
    due_utc: str,
    importance: str = "Normal",
    alert: bool = False,
    notes: str = "",
    repeat: str = "",
) -> str:
    """A t:Task in schema order, the way macOS Reminders writes one."""
    body = f'<t:Body BodyType="Text">{notes}</t:Body>' if notes else ""
    reminder_time = f"<t:ReminderDueBy>{due_utc}</t:ReminderDueBy>" if alert else ""
    return (
        f"<t:Subject>{subject}</t:Subject>{body}<t:Importance>{importance}</t:Importance>"
        f"{reminder_time}<t:ReminderIsSet>{'true' if alert else 'false'}</t:ReminderIsSet>"
        f"<t:DueDate>{due_utc}</t:DueDate>{repeat}"
    )


async def test_a_web_reminder_is_stored_as_an_ews_create_stores_it(world: World) -> None:
    box = world.box
    await world.mac.create(
        "Task",
        _ews_task(
            "Take out the bins",
            due_utc="2026-07-12T23:00:00Z",  # Monday 13 July, local midnight BST
            importance="High",
            notes="Green bin this week.",
            repeat=WEEKLY_MONDAY,
        ),
    )
    _web(
        box,
        title="Take out the bins",
        notes="Green bin this week.",
        due_date="2026-07-13",
        priority=m.PRIORITY_HIGH,
        repeat="weekly",
    )
    ews_task, web_task = _tasks(box)
    assert _comparable(web_task) == _comparable(ews_task)
    assert web_task.bag["eas:Tasks:UtcDueDate"] == "2026-07-12T23:00:00.000Z"


async def test_a_timed_reminder_matches_ews_and_a_late_one_has_the_true_local_date(
    world: World,
) -> None:
    box = world.box
    await world.mac.create("Task", _ews_task("Call", due_utc="2026-07-13T08:30:00Z", alert=True))
    _web(box, title="Call", due_date="2026-07-13", due_time="09:30")
    ews_task, web_task = _tasks(box)
    assert _comparable(web_task) == _comparable(ews_task)
    # 23:30 BST is 22:30Z: EWS' (utc + 12h).date() says the 14th; the web writes the 13th
    await world.mac.create("Task", _ews_task("Late", due_utc="2026-07-13T22:30:00Z", alert=True))
    _web(box, title="Late", due_date="2026-07-13", due_time="23:30")
    ews_late, web_late = _tasks(box)[2:]
    assert ews_late.bag["eas:Tasks:DueDate"] == "2026-07-14T00:00:00.000Z"  # EWS' approximation
    assert web_late.bag["eas:Tasks:DueDate"] == "2026-07-13T00:00:00.000Z"
    for key in ("eas:Tasks:UtcDueDate", "eas:Tasks:ReminderTime", "eas:Tasks:ReminderSet"):
        assert web_late.bag[key] == ews_late.bag[key]


async def test_a_web_edit_is_stored_as_an_ews_update_stores_it(world: World) -> None:
    box = world.box
    await world.mac.create("Task", _ews_task("Report", due_utc="2026-07-12T23:00:00Z"))
    (on_mac,) = [t for t in await world.mac.items("tasks") if t.subject == "Report"]
    made = _web(box, title="Report", due_date="2026-07-13")
    form = m.input_of(made)
    form.title, form.priority, form.due_date, form.notes = (
        "Report v2",
        m.PRIORITY_LOW,
        "2026-07-20",
        "Draft",
    )
    saved = box.write(m.update_reminder, LONDON, made.mid, made.change_number, form)
    assert saved.problem == ""
    await mac_update_ok(
        world.mac,
        on_mac,
        set_field("item:Subject", "<t:Subject>Report v2</t:Subject>", element="Task"),
        set_field("item:Importance", "<t:Importance>Low</t:Importance>", element="Task"),
        set_field("task:DueDate", "<t:DueDate>2026-07-19T23:00:00Z</t:DueDate>", element="Task"),
        set_field("item:Body", '<t:Body BodyType="Text">Draft</t:Body>', element="Task"),
    )
    ews_task, web_task = _tasks(box)
    assert _comparable(web_task) == _comparable(ews_task)


async def test_ticking_off_matches_ews_isc_complete(world: World) -> None:
    box = world.box
    await world.mac.create("Task", _ews_task("Pay bill", due_utc="2026-07-12T23:00:00Z"))
    (on_mac,) = [t for t in await world.mac.items("tasks") if t.subject == "Pay bill"]
    made = _web(box, title="Pay bill", due_date="2026-07-13")
    box.write(m.set_completed, LONDON, made.mid, True)
    await mac_update_ok(
        world.mac,
        on_mac,
        set_field("task:IsComplete", "<t:IsComplete>true</t:IsComplete>", element="Task"),
    )
    ews_task, web_task = _tasks(box)
    assert _comparable(web_task) == _comparable(ews_task)
    stamp = _stamped(web_task)
    assert stamp is not None and abs((stamp - datetime.now(UTC)).total_seconds()) < 120
    assert _stamped(ews_task) is not None
    # and back
    box.write(m.set_completed, LONDON, made.mid, False)
    await mac_update_ok(
        world.mac,
        on_mac,
        set_field("task:IsComplete", "<t:IsComplete>false</t:IsComplete>", element="Task"),
    )
    ews_task, web_task = _tasks(box)
    assert _comparable(web_task) == _comparable(ews_task)
    assert "eas:Tasks:DateCompleted" not in web_task.bag


async def test_completing_a_repeating_reminder_does_what_ews_does(world: World) -> None:
    box = world.box
    await world.mac.create(
        "Task",
        _ews_task("Bins (Mac)", due_utc="2026-07-13T08:00:00Z", alert=True, repeat=WEEKLY_MONDAY),
    )
    (on_mac,) = [t for t in await world.mac.items("tasks") if t.subject == "Bins (Mac)"]
    made = _web(box, title="Bins (web)", due_date="2026-07-13", due_time="09:00", repeat="weekly")
    box.write(m.set_completed, LONDON, made.mid, True)
    await mac_update_ok(
        world.mac,
        on_mac,
        set_field("task:IsComplete", "<t:IsComplete>true</t:IsComplete>", element="Task"),
    )
    ews_series, web_series, ews_finished, web_finished = _tasks(box)
    # (the titles differ so the two finished copies are told apart)
    assert _comparable(web_series, subject="x") == _comparable(ews_series, subject="x")
    assert web_series.bag["eas:Tasks:UtcDueDate"] == "2026-07-20T08:00:00.000Z"
    assert _comparable(web_finished, subject="x") == _comparable(ews_finished, subject="x")
    assert '"dead_occur": 1' in (web_finished.bag["eas:Tasks:_recurrence_ext"] or "")


async def test_a_web_reminder_reads_back_over_eas_and_ews(world: World) -> None:
    box = world.box
    _web(
        box,
        title="Dentist",
        notes="Bring the form.",
        due_date="2026-07-13",
        due_time="09:30",
        priority=m.PRIORITY_HIGH,
        repeat="weekly",
    )
    (phone,) = await world.iphone.sync("Tasks")
    assert phone.get("Subject") == "Dentist" and phone.get("Importance") == "2"
    assert phone.get("UtcDueDate") == "2026-07-13T08:30:00.000Z"
    assert phone.get("DueDate") == "2026-07-13T00:00:00.000Z"
    assert (phone.get("ReminderSet"), phone.get("ReminderTime")) == (
        "1",
        "2026-07-13T08:30:00.000Z",
    )
    assert phone.get("Complete") == "0"
    recurrence = repeat_of(phone)
    assert recurrence is not None and recurrence["Type"] == "1" and recurrence["DayOfWeek"] == "2"
    assert recurrence["Start"] == "2026-07-13T00:00:00.000Z"
    (on_mac,) = [t for t in await world.mac.items("tasks") if t.subject == "Dentist"]
    assert on_mac.fields["Importance"] == "High" and on_mac.fields["IsComplete"] == "false"
    assert on_mac.fields["DueDate"] == "2026-07-13T08:30:00Z"
    assert on_mac.fields["ReminderIsSet"] == "true"
    assert on_mac.fields["Status"] == "NotStarted"
    assert on_mac.node.find(f"{{{ews_ns()}}}Recurrence") is not None


def ews_ns() -> str:
    return "http://schemas.microsoft.com/exchange/services/2006/types"


async def test_a_web_completion_reaches_the_phone_and_a_repeat_moves_on(world: World) -> None:
    box = world.box
    plain = _web(box, title="Pay bill", due_date="2026-07-13")
    weekly = _web(box, title="Bins", due_date="2026-07-13", repeat="weekly")
    await world.iphone.sync("Tasks")
    box.write(m.set_completed, LONDON, plain.mid, True)
    box.write(m.set_completed, LONDON, weekly.mid, True)
    result = await world.iphone.sync("Tasks")
    by_title = {i.get("Subject"): i for i in [*result.changed, *result.added]}
    done = [i for i in result.changed if i.get("Subject") == "Pay bill"]
    assert done and done[0].get("Complete") == "1" and done[0].get("DateCompleted")
    changed_bins = [i for i in result.changed if i.get("Subject") == "Bins"]
    assert changed_bins and changed_bins[0].get("Complete") == "0"  # open again, next Monday
    assert changed_bins[0].get("UtcDueDate") == "2026-07-19T23:00:00.000Z"
    added_bins = [i for i in result.added if i.get("Subject") == "Bins"]
    assert added_bins and added_bins[0].get("Complete") == "1"  # the finished occurrence
    assert by_title


async def test_what_the_iphone_writes_reads_on_the_web(world: World) -> None:
    box = world.box
    await world.iphone.add("Tasks", reminder("Call the dentist", importance="2"))
    await world.iphone.add(
        "Tasks",
        repeating_reminder(
            "Take out the bins",
            {"Type": "1", "Start": "2026-07-13T00:00:00.000Z", "Interval": "1", "DayOfWeek": "2"},
            due="2026-07-13T00:00:00.000Z",
        ),
    )
    page = box.read(lambda s, mb: m.reminders_page(s, mb, box.user_id, LONDON))
    by_title = {r.title: r for r in page.reminders}
    assert by_title["Call the dentist"].priority == m.PRIORITY_HIGH
    assert by_title["Call the dentist"].due is None
    bins = by_title["Take out the bins"]
    assert bins.repeat == "weekly" and bins.due is not None and bins.due.day == date(2026, 7, 13)


async def test_a_web_list_is_a_task_folder_both_phone_and_mac_see(world: World) -> None:
    box = world.box
    created = box.write(lambda s, mb: m.create_list(s, mb, box.user_id, "Shopping", "green"))
    assert created is not None
    await world.mac.create_folder("Errands")  # a list the Mac made: CreateFolder (a mail folder)
    await world.iphone.refresh_folders()
    assert "Shopping" in world.iphone.folders
    assert await world.mac.folder("Shopping")
    made = _web(box, title="Milk", list_fid=created.fid)
    (phone,) = await world.iphone.sync("Shopping")
    assert phone.get("Subject") == "Milk"
    edit = box.write(lambda s, mb: m.edit_list(s, mb, box.user_id, created.fid, "Groceries", "red"))
    assert edit == ""
    await world.iphone.refresh_folders()
    assert world.iphone.folders["Groceries"] == world.iphone.folders["Shopping"]  # renamed in place
    assert box.write(m.delete_reminder, made.mid) is True
    assert box.write(lambda s, mb: m.delete_list(s, mb, box.user_id, created.fid)) == ""
    await world.iphone.refresh_folders()
    assert "Groceries" not in world.iphone.folders


def test_restated_keys_and_rules_equal_the_originals() -> None:
    assert m.COMPLETE_KEY == ews.TASK_COMPLETE_KEY
    assert m.DATE_COMPLETED_KEY == ews.TASK_DATE_COMPLETED_KEY
    assert m.STATUS_KEY == ews.TASK_STATUS_KEY and m.PERCENT_KEY == ews.TASK_PERCENT_KEY
    assert m.IMPORTANCE == "eas:Tasks:Importance" and ews.TASK_WRITE_URIS[
        "item:Importance"
    ].keys == (m.IMPORTANCE,)
    assert ews.TASK_WRITE_URIS["task:DueDate"].keys == (m.UTC_DUE_DATE, m.DUE_DATE)
    assert m._MOVING_DATES == eas_tasks._MOVING_DATES
    # the completion keys the web writes are the ones EWS writes for IsComplete
    state: dict[str, str | None] = {}
    ews.apply_task_completion(state, "IsComplete", "true")
    written = m.mark_completed(datetime(2026, 7, 13, 10, 0, tzinfo=UTC))
    assert {k: v for k, v in written.items() if k != m.DATE_COMPLETED_KEY} == {
        k: v for k, v in state.items() if k != ews.TASK_DATE_COMPLETED_KEY
    }
    state = {}
    ews.apply_task_completion(state, "IsComplete", "false")
    assert m._not_started() == state
    assert m.punctuated(datetime(2026, 7, 13, 9, 30, tzinfo=LONDON)) == ews.eas_punctuated_datetime(
        "2026-07-13T08:30:00Z"
    )
