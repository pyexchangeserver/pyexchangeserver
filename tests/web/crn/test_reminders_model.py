"""Reminders model (web/apps/reminders/model.py): dates, repeats, completion, lists."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select

from pyexchangeserver.content.recurrence import Recurrence
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    create_folder,
    create_user,
    session_scope,
)
from pyexchangeserver.web.apps.reminders import model as m

from .conftest import Box

LONDON = ZoneInfo("Europe/London")
#: Monday 13 July 2026, 10:00 UTC = 11:00 BST.
NOW = datetime(2026, 7, 13, 10, 0, tzinfo=UTC)


def _bag(box: Box, mid: int) -> dict[str, str | None]:
    with box.factory() as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        return dict(
            session.execute(
                select(ItemProperty.prop_key, ItemProperty.value_text).where(
                    ItemProperty.item_id == item.id
                )
            )
            .tuples()
            .all()
        )


def _make(box: Box, title: str = "Call the dentist", **fields: Any) -> m.Reminder:
    saved = box.write(m.create_reminder, LONDON, m.ReminderInput(title=title, **fields))
    assert saved.reminder is not None, saved.errors
    return saved.reminder


def _page(box: Box, now: datetime = NOW) -> m.RemindersPage:
    return box.read(lambda s, mb: m.reminders_page(s, mb, box.user_id, LONDON, now))


def test_a_date_alone_is_that_day_in_the_users_zone_as_a_local_and_utc_pair(box: Box) -> None:
    made = _make(box, due_date="2026-07-13")
    bag = _bag(box, made.mid)
    assert bag["eas:Tasks:DueDate"] == "2026-07-13T00:00:00.000Z"  # the local date at 00:00
    assert bag["eas:Tasks:UtcDueDate"] == "2026-07-12T23:00:00.000Z"  # its local midnight, in UTC
    assert bag["eas:Tasks:ReminderSet"] == "0" and "eas:Tasks:ReminderTime" not in bag
    assert made.due == m.Due(date(2026, 7, 13)) and not made.alert
    winter = _make(box, "Winter", due_date="2026-12-15")
    assert _bag(box, winter.mid)["eas:Tasks:UtcDueDate"] == "2026-12-15T00:00:00.000Z"


def test_a_date_and_time_arms_the_alert_at_that_instant(box: Box) -> None:
    made = _make(box, due_date="2026-07-13", due_time="09:30")
    bag = _bag(box, made.mid)
    assert bag["eas:Tasks:UtcDueDate"] == "2026-07-13T08:30:00.000Z"  # 09:30 BST
    assert bag["eas:Tasks:DueDate"] == "2026-07-13T00:00:00.000Z"  # still the local DATE
    assert bag["eas:Tasks:ReminderSet"] == "1"
    assert bag["eas:Tasks:ReminderTime"] == "2026-07-13T08:30:00.000Z"
    assert made.due == m.Due(date(2026, 7, 13), time(9, 30)) and made.alert
    late = _make(box, "Late", due_date="2026-07-13", due_time="23:30")  # 22:30Z, same local day
    assert _bag(box, late.mid)["eas:Tasks:DueDate"] == "2026-07-13T00:00:00.000Z"
    assert late.due == m.Due(date(2026, 7, 13), time(23, 30))


def test_reading_a_due_date_from_what_each_client_writes() -> None:
    mac = {  # the Mac: due date only, local midnight BST in UTC / the recovered local date
        m.UTC_DUE_DATE: "2026-07-12T23:00:00.000Z",
        m.DUE_DATE: "2026-07-13T00:00:00.000Z",
    }
    assert m.due_of(mac, LONDON) == m.Due(date(2026, 7, 13))
    iphone_timed = {  # the iPhone with a time: the same instant in both, plus the alert
        m.UTC_DUE_DATE: "2026-07-13T08:30:00.000Z",
        m.DUE_DATE: "2026-07-13T08:30:00.000Z",
        "eas:Tasks:ReminderSet": "1",
        "eas:Tasks:ReminderTime": "2026-07-13T08:30:00.000Z",
    }
    assert m.due_of(iphone_timed, LONDON) == m.Due(date(2026, 7, 13), time(9, 30))
    no_alert = {m.UTC_DUE_DATE: "2026-07-13T08:30:00.000Z", m.DUE_DATE: "2026-07-13T08:30:00.000Z"}
    assert m.due_of(no_alert, LONDON) == m.Due(date(2026, 7, 13), time(9, 30))
    assert m.due_of({}, LONDON) is None
    assert m.due_of({m.DUE_DATE: "junk"}, LONDON) is None
    # the same stored pair in another zone: the date is the stored local date, not a shifted one
    assert m.due_of(mac, ZoneInfo("America/New_York")) == m.Due(date(2026, 7, 13))


def test_priority_is_exchange_importance_with_normal_as_none(box: Box) -> None:
    assert [label for _p, label in m.PRIORITIES] == ["None", "Low", "High"]
    for priority, stored in (
        (m.PRIORITY_NORMAL, "1"),
        (m.PRIORITY_LOW, "0"),
        (m.PRIORITY_HIGH, "2"),
    ):
        made = _make(box, f"P{priority}", priority=priority)
        assert _bag(box, made.mid)["eas:Tasks:Importance"] == stored
        assert made.priority == priority


def test_validation_names_the_field_and_never_raises(box: Box) -> None:
    errors = m.validate(
        m.ReminderInput(title="", due_date="soon", due_time="25:99", priority=7, repeat="hourly")
    )
    assert {"title", "due_date", "priority", "repeat"} <= errors.keys()
    assert "Choose a day" in m.validate(m.ReminderInput(title="x", due_time="09:00"))["due_time"]
    assert "Choose a day" in m.validate(m.ReminderInput(title="x", repeat="daily"))["repeat"]
    assert m.validate(m.ReminderInput(title="x", due_date="2026-07-13", repeat="daily")) == {}
    assert box.write(m.create_reminder, LONDON, m.ReminderInput()).problem == "errors"


def test_repeats_are_stored_as_ews_stores_a_recurrence(box: Box) -> None:
    monday = date(2026, 7, 13)
    for kind, expected in (
        ("daily", Recurrence(type=0, interval=1)),
        ("weekly", Recurrence(type=1, interval=1, day_of_week=2)),  # Monday = 2
        ("biweekly", Recurrence(type=1, interval=2, day_of_week=2)),
        ("monthly", Recurrence(type=2, interval=1, day_of_month=13)),
        ("yearly", Recurrence(type=5, interval=1, day_of_month=13, month_of_year=7)),
    ):
        made = _make(box, kind, due_date=monday.isoformat(), repeat=kind)
        bag = _bag(box, made.mid)
        assert Recurrence.from_json(bag["eas:Tasks:_recurrence"] or "") == expected
        assert bag["eas:Tasks:_recurrence_ext"] == '{"start": "2026-07-13T00:00:00.000Z"}'
        assert made.repeat == kind
    sunday = _make(box, "Sun", due_date="2026-07-12", repeat="weekly")
    assert (
        Recurrence.from_json(_bag(box, sunday.mid)["eas:Tasks:_recurrence"] or "").day_of_week == 1
    )


def test_an_edit_keeps_what_the_form_does_not_manage_and_a_stale_form_conflicts(box: Box) -> None:
    made = _make(box, due_date="2026-07-13", notes="Ask about the crown.")
    with box.factory.begin() as session:
        item = session.scalar(select(Item).where(Item.mid == made.mid))
        assert item is not None
        item.properties.append(
            ItemProperty(prop_key="eas:Tasks:Sensitivity", prop_type=31, value_text="2")
        )
    form = m.input_of(made)
    form.title, form.priority, form.due_time = "Call the dentist back", m.PRIORITY_HIGH, "10:15"
    saved = box.write(m.update_reminder, LONDON, made.mid, made.change_number, form)
    assert saved.reminder is not None and saved.reminder.title == "Call the dentist back"
    assert saved.reminder.due == m.Due(date(2026, 7, 13), time(10, 15))
    bag = _bag(box, made.mid)
    assert bag["eas:Tasks:Importance"] == "2" and bag["eas:Tasks:Sensitivity"] == "2"
    stale = box.write(m.update_reminder, LONDON, made.mid, made.change_number, form)
    assert stale.problem == "conflict"
    assert box.write(m.update_reminder, LONDON, 9_999_999, 1, form).problem == "missing"
    cleared = m.input_of(saved.reminder)
    cleared.due_date = cleared.due_time = ""
    done = box.write(m.update_reminder, LONDON, made.mid, saved.reminder.change_number, cleared)
    assert done.reminder is not None and done.reminder.due is None
    bag = _bag(box, made.mid)
    assert "eas:Tasks:DueDate" not in bag and bag["eas:Tasks:ReminderSet"] == "0"


def test_moving_to_another_list_gives_a_new_mid_and_the_old_one_is_gone(box: Box) -> None:
    other = box.write(lambda s, mb: m.create_list(s, mb, box.user_id, "Shopping", "green"))
    made = _make(box, "Milk")
    form = m.input_of(made)
    form.list_fid = other.fid
    moved = box.write(m.update_reminder, LONDON, made.mid, made.change_number, form)
    assert moved.reminder is not None and moved.reminder.fid == other.fid
    assert moved.reminder.mid != made.mid
    assert box.write(m.delete_reminder, made.mid) is False
    page = _page(box)
    assert [r.title for r in page.reminders if r.fid == other.fid] == ["Milk"]
    assert (
        box.write(
            m.update_reminder,
            LONDON,
            moved.reminder.mid,
            moved.reminder.change_number,
            m.ReminderInput(title="Milk", list_fid=999_999),
        ).problem
        == "no-list"
    )


def test_smart_lists_today_includes_overdue_and_counts_match(box: Box) -> None:
    _make(box, "Overdue", due_date="2026-07-10")
    _make(box, "Today", due_date="2026-07-13", due_time="18:00")
    _make(box, "Tomorrow", due_date="2026-07-14")
    _make(box, "Someday")
    done = _make(box, "Done", due_date="2026-07-13")
    box.write(m.set_completed, LONDON, done.mid, True, NOW)
    page = _page(box)
    titles = lambda slug: [r.title for r in m.in_smart_list(page, slug)]  # noqa: E731
    assert titles("today") == ["Overdue", "Today"]
    assert titles("scheduled") == ["Overdue", "Today", "Tomorrow"]
    assert titles("all") == ["Overdue", "Today", "Tomorrow", "Someday"]
    assert titles("completed") == ["Done"]
    assert page.counts() == {"today": 2, "scheduled": 3, "all": 4, "completed": 1}
    overdue = next(r for r in page.reminders if r.title == "Overdue")
    assert overdue.overdue(page.today) and not next(
        r for r in page.reminders if r.title == "Today"
    ).overdue(page.today)


def test_today_is_the_users_day_not_utcs(box: Box) -> None:
    _make(box, "Tonight", due_date="2026-07-14")
    late = datetime(2026, 7, 13, 23, 30, tzinfo=UTC)  # 00:30 on the 14th in London
    assert [r.title for r in m.in_smart_list(_page(box, late), "today")] == ["Tonight"]
    assert m.in_smart_list(_page(box, NOW), "today") == []
    assert m.today_in(ZoneInfo("America/Los_Angeles"), late) == date(2026, 7, 13)


def test_ticking_off_and_back(box: Box) -> None:
    made = _make(box, due_date="2026-07-13")
    done = box.write(m.set_completed, LONDON, made.mid, True, NOW).reminder
    assert done is not None and done.complete and done.completed_at == NOW
    bag = _bag(box, made.mid)
    assert (bag["eas:Tasks:Complete"], bag["eas:Tasks:_status"], bag["eas:Tasks:_percent"]) == (
        "1",
        "Completed",
        "100",
    )
    assert bag["eas:Tasks:DateCompleted"] == "2026-07-13T10:00:00.000Z"
    again = box.write(m.set_completed, LONDON, made.mid, True, NOW).reminder
    assert again is not None and again.change_number == done.change_number  # nothing to redo
    undone = box.write(m.set_completed, LONDON, made.mid, False).reminder
    assert undone is not None and not undone.complete and undone.completed_at is None
    bag = _bag(box, made.mid)
    assert bag["eas:Tasks:Complete"] == "0" and bag["eas:Tasks:_status"] == "NotStarted"
    assert "eas:Tasks:DateCompleted" not in bag
    assert box.write(m.set_completed, LONDON, 9_999_999, True).problem == "missing"


def test_completing_a_weekly_reminder_moves_it_on_and_files_the_finished_one(box: Box) -> None:
    made = _make(box, "Bins", due_date="2026-07-13", due_time="09:00", repeat="weekly")
    result = box.write(m.set_completed, LONDON, made.mid, True, NOW).reminder
    assert result is not None and not result.complete  # the reminder is open again ...
    assert result.due == m.Due(date(2026, 7, 20), time(9, 0))  # ... next Monday, same time
    page = _page(box)
    series = [r for r in page.reminders if not r.complete]
    finished = [r for r in page.reminders if r.complete]
    assert [r.mid for r in series] == [made.mid]
    assert len(finished) == 1 and finished[0].due == m.Due(date(2026, 7, 13), time(9, 0))
    assert finished[0].title == "Bins"
    assert '"dead_occur": 1' in (_bag(box, finished[0].mid)["eas:Tasks:_recurrence_ext"] or "")
    # a request sent twice files the finished occurrence once
    assert len([r for r in _page(box).reminders if r.complete]) == 1
    # and the series keeps going
    again = box.write(m.set_completed, LONDON, made.mid, True, NOW).reminder
    assert again is not None and again.due == m.Due(date(2026, 7, 27), time(9, 0))


def test_a_repeat_after_completion_counts_from_the_day_done_in_the_users_zone(box: Box) -> None:
    made = _make(box, "Water", due_date="2026-07-13", repeat="daily")
    with box.factory.begin() as session:  # "repeat after completion", as an iPhone sets it
        item = session.scalar(select(Item).where(Item.mid == made.mid))
        assert item is not None
        row = next(p for p in item.properties if p.prop_key == m.RECURRENCE_EXT_KEY)
        row.value_text = '{"start": "2026-07-13T00:00:00.000Z", "regenerate": 1}'
        item.change_number += 1
    late = datetime(2026, 7, 13, 23, 30, tzinfo=UTC)  # the 14th in London, still the 13th in UTC
    result = box.write(m.set_completed, LONDON, made.mid, True, late).reminder
    assert result is not None and result.due == m.Due(date(2026, 7, 15))  # 14th + one day


def test_the_last_occurrence_stays_completed(box: Box) -> None:
    made = _make(box, "Course", due_date="2026-07-13", repeat="daily")
    with box.factory.begin() as session:
        item = session.scalar(select(Item).where(Item.mid == made.mid))
        assert item is not None
        row = next(p for p in item.properties if p.prop_key == m.RECURRENCE_KEY)
        row.value_text = Recurrence(type=0, interval=1, occurrences=1).to_json()
        item.change_number += 1
    result = box.write(m.set_completed, LONDON, made.mid, True, NOW).reminder
    assert result is not None and result.complete  # no next occurrence: it just stays done
    assert '"dead_occur": 1' in (_bag(box, made.mid)["eas:Tasks:_recurrence_ext"] or "")
    assert len(_page(box).reminders) == 1


def test_lists_are_folders_with_colours_and_the_default_cannot_be_removed(box: Box) -> None:
    default = _page(box).lists[0]
    assert default.is_default and default.colour == "orange"
    created = box.write(
        lambda s, mb: m.create_list(s, mb, box.user_id, "  Work   stuff ", "purple")
    )
    assert created is not None and created.name == "Work stuff" and created.colour == "purple"
    assert box.write(lambda s, mb: m.create_list(s, mb, box.user_id, "work STUFF", "red")) is None
    assert box.write(lambda s, mb: m.create_list(s, mb, box.user_id, "  ", "red")) is None
    lists = _page(box).lists
    assert [(x.name, x.is_default) for x in lists][-1] == ("Work stuff", False)
    assert lists[-1].colour == "purple"
    with box.factory() as session:
        folder = session.scalar(select(Folder).where(Folder.fid == created.fid))
        assert folder is not None and folder.folder_class == "IPF.Task"  # served over EAS and EWS
    edit = lambda fid, name, colour: box.write(  # noqa: E731
        lambda s, mb: m.edit_list(s, mb, box.user_id, fid, name, colour)
    )
    assert edit(created.fid, "Work", "red") == ""
    assert edit(created.fid, default.name, "red") == "name"  # a sibling folder has that name
    assert edit(default.fid, "Renamed", "blue") == "default"  # the default keeps its name
    assert edit(default.fid, default.name, "blue") == ""  # ... but its colour can change
    assert [(x.name, x.colour) for x in _page(box).lists] == [
        (default.name, "blue"),
        ("Work", "red"),
    ]
    mine = _make(box, "In work list", list_fid=created.fid)
    assert mine.fid == created.fid
    delete = lambda fid: box.write(lambda s, mb: m.delete_list(s, mb, box.user_id, fid))  # noqa: E731
    assert delete(default.fid) == "default"
    assert delete(999_999) == "missing"
    assert delete(created.fid) == ""
    assert [x.name for x in _page(box).lists] == [default.name]
    assert all(r.title != "In work list" for r in _page(box).reminders)
    assert box.write(m.delete_reminder, mine.mid) is False


def test_another_mailbox_never_sees_a_reminder(box: Box) -> None:
    made = _make(box)
    with session_scope(box.factory) as session:
        user = create_user(session, "mallory@example.invalid", "pw-for-tests")
        session.flush()
        assert user.mailbox is not None
        other = user.mailbox.id
    with box.factory() as session:
        assert m._task_item(session, other, made.mid) is None
        assert m.reminders_page(session, other, box.user_id, LONDON).reminders == ()
    with session_scope(box.factory) as session:
        assert m.delete_reminder(session, other, made.mid) is False
    assert box.write(m.delete_reminder, made.mid) is True


# ---- audit fixes (C1, C2) ----------------------------------------------------------------------

#: What XML 1.0 cannot carry (restated here so the test does not trust the code it checks).
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff￾￿]")
_DIRTY = "a\x01b\x0bc\x0cd￾e￿\ud800f"


def test_a_control_character_in_a_title_or_notes_is_never_stored(box: Box) -> None:
    """EWS writes the title into XML 1.0, which cannot carry U+0001 and its like."""
    made = _make(box, f"Call{_DIRTY}", notes=f"one\r\n\ttwo{_DIRTY}\nthree")
    assert made.title == "Callabcdef" and made.notes == "one\n\ttwoabcdef\nthree"
    with box.factory() as session:
        item = session.scalar(select(Item).where(Item.mid == made.mid))
        assert item is not None
        stored = [item.subject, item.body or ""]
        assert not any(_XML_ILLEGAL.search(text) for text in stored)
    saved = box.write(
        m.update_reminder,
        LONDON,
        made.mid,
        made.change_number,
        m.ReminderInput(title=f"Again{_DIRTY}", notes=f"x\x00{_DIRTY}", list_fid=made.fid),
    )
    assert saved.reminder is not None, saved.errors
    assert (saved.reminder.title, saved.reminder.notes) == ("Againabcdef", "xabcdef")


def test_a_title_of_only_control_characters_is_empty(box: Box) -> None:
    saved = box.write(m.create_reminder, LONDON, m.ReminderInput(title="\x01\x02"))
    assert saved.problem == "errors" and "title" in saved.errors


def test_a_control_character_in_a_list_name_is_never_stored(box: Box) -> None:
    """The list is a folder; its name reaches the Mac in FindFolder/SyncFolderHierarchy, where
    one such character loses the whole folder hierarchy."""
    made = box.write(lambda s, mb: m.create_list(s, mb, box.user_id, f"Work{_DIRTY}", "blue"))
    assert made is not None and made.name == "Workabcdef"
    assert (
        box.write(lambda s, mb: m.edit_list(s, mb, box.user_id, made.fid, f"Home{_DIRTY}", ""))
        == ""
    )
    with box.factory() as session:
        names = list(session.scalars(select(Folder.display_name)))
    assert "Homeabcdef" in names and not any(_XML_ILLEGAL.search(name) for name in names)


def test_a_tick_on_an_old_version_writes_nothing_and_a_current_one_completes(box: Box) -> None:
    """At the model, ``change_number`` is checked in the write transaction."""
    made = _make(box, "Bins", due_date="2026-07-13", repeat="weekly")
    stale = made.change_number
    done = box.write(m.set_completed, LONDON, made.mid, True, NOW, stale)
    assert done.reminder is not None and done.reminder.due is not None
    assert done.reminder.due.day == date(2026, 7, 20)
    again = box.write(m.set_completed, LONDON, made.mid, True, NOW, stale)
    assert again.problem == "conflict" and again.reminder is None
    page = _page(box)
    assert len([r for r in page.reminders if r.complete]) == 1
    series = next(r for r in page.reminders if r.mid == made.mid)
    assert series.due is not None and series.due.day == date(2026, 7, 20)
    fresh = series.change_number
    assert box.write(m.set_completed, LONDON, made.mid, True, NOW, fresh).problem == ""
    assert box.write(m.set_completed, LONDON, 9_999_999, True, NOW, 1).problem == "missing"


# ---- audit fixes (C10) -------------------------------------------------------------------------


def _nested_list(box: Box, parent_fid: int, name: str) -> int:
    """A list below ``parent_fid`` (a Mac can nest them; the web makes them at the top)."""
    with box.factory.begin() as session:
        folder = create_folder(
            session,
            mailbox_id=box.mailbox_id,
            parent_fid=parent_fid,
            display_name=name,
            folder_class=m.LIST_CLASS,
        )
        return folder.fid


def test_a_list_rename_is_checked_against_its_own_siblings_not_the_top_folders(box: Box) -> None:
    """The check always looked at the children of the mailbox's top folder."""
    new = lambda name: box.write(  # noqa: E731
        lambda s, mb: m.create_list(s, mb, box.user_id, name, "red")
    )
    edit = lambda fid, name: box.write(  # noqa: E731
        lambda s, mb: m.edit_list(s, mb, box.user_id, fid, name, "")
    )
    work, top_plans = new("Work"), new("Plans")
    assert work is not None and top_plans is not None
    inner = _nested_list(box, work.fid, "Drafts")
    _nested_list(box, work.fid, "Ideas")
    assert edit(inner, "Plans") == ""  # only the top has a "Plans"
    assert edit(inner, "ideas") == "name"  # a sibling has it
    assert edit(top_plans.fid, "Work") == "name"  # a top-level clash
    assert [x.name for x in _page(box).lists].count("Plans") == 2


def test_the_subtree_of_a_list_is_counted_at_every_depth(box: Box) -> None:
    """Deleting a list deletes its sub-lists and their reminders (store.delete_folder)."""
    default = _page(box).lists[0]
    work = box.write(lambda s, mb: m.create_list(s, mb, box.user_id, "Work", "red"))
    assert work is not None
    inner = _nested_list(box, work.fid, "Inner")
    deeper = _nested_list(box, inner, "Deeper")
    _make(box, "a", list_fid=work.fid)
    _make(box, "b", list_fid=inner)
    _make(box, "c", list_fid=deeper)
    assert box.read(m.subtree_counts, work.fid) == (2, 2)
    assert box.read(m.subtree_counts, deeper) == (0, 0)
    assert box.write(lambda s, mb: m.delete_list(s, mb, box.user_id, work.fid)) == ""
    assert [x.name for x in _page(box).lists] == [default.name]  # the nested lists went with it
    assert all(r.title not in ("a", "b", "c") for r in _page(box).reminders)
