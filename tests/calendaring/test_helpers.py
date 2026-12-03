"""The small shared helpers every calendar front-end now calls.

``occurrences.carry_exceptions`` must answer exactly what each of the three copies it replaced
answered (the iPhone's Change, the Mac's UpdateItem, the web editor's save), ``location_changes``
what the Mac's and the web's copies did, and ``live_organizer_meeting`` the spelled-out predicate.
The reference functions below are the old bodies, kept here verbatim as the oracle.
"""

from __future__ import annotations

import itertools
import json

from pyexchangeserver.content.recurrence import (
    DAILY,
    WEEKLY,
    Recurrence,
    recurrences_equal,
    same_series,
)
from pyexchangeserver.meetings import (
    CANCELLED_BIT,
    LOCATION_KEY,
    SCALAR_LOCATION_KEY,
    is_organizer_meeting,
    live_organizer_meeting,
    location_changes,
    meeting_status,
)
from pyexchangeserver.occurrences import KEEP, carry_exceptions, surviving_exceptions
from pyexchangeserver.store import Item, ItemProperty

START = "20260706T090000Z"
MOVED = "20260707T090000Z"
MONDAYS = Recurrence(type=WEEKLY, interval=1, day_of_week=2).to_json()
CUT = Recurrence(type=WEEKLY, interval=1, day_of_week=2, until="20260726T235959Z").to_json()
TUESDAYS = Recurrence(type=WEEKLY, interval=1, day_of_week=4).to_json()
DAILY_RULE = Recurrence(type=DAILY).to_json()
RULES = (None, MONDAYS, CUT, TUESDAYS, DAILY_RULE, "{not json")
STARTS = (None, START, MOVED)
EXCEPTIONS = (
    None,
    json.dumps({"20260713T090000Z": {"Subject": "kept"}, "20260803T090000Z": {"Deleted": True}}),
    "{not json",
)


def _iphone(stored_rule, new_rule, stored_start, inbound_start, raw, span_start, tz, all_day):
    """The old ``CalendarClass._carry_exceptions``, as the value it left stored."""
    if not same_series(stored_rule, new_rule, stored_start, inbound_start, ignore_range=True):
        return None
    if new_rule is not None and not recurrences_equal(stored_rule, new_rule):
        return surviving_exceptions(raw, new_rule, span_start, tz, all_day=all_day)
    return KEEP


def _web(stored_rule, new_rule, stored_start, new_start, raw, tz, all_day):
    """The old ``web.writes._carry_exceptions``."""
    if new_rule is None:
        return None
    if not same_series(stored_rule, new_rule, stored_start, new_start, ignore_range=True):
        return None
    if recurrences_equal(stored_rule, new_rule):
        return raw
    return surviving_exceptions(raw, new_rule, new_start, tz, all_day=all_day)


def test_carry_exceptions_is_what_the_iphone_and_the_mac_did() -> None:
    for stored, new, stored_start, new_start, raw, all_day in itertools.product(
        RULES, RULES, STARTS, STARTS, EXCEPTIONS, (False, True)
    ):
        span = new_start or stored_start
        got = carry_exceptions(
            stored, new, stored_start, new_start, raw, span_start=span, tz_blob=None,
            all_day=all_day,
        )  # fmt: skip
        assert got == _iphone(stored, new, stored_start, new_start, raw, span, None, all_day)


def test_carry_exceptions_is_what_the_web_did_with_drop_without_pattern() -> None:
    for stored, new, stored_start, new_start, raw, all_day in itertools.product(
        RULES, RULES, STARTS[1:], STARTS[1:], EXCEPTIONS[1:], (False, True)
    ):
        got = carry_exceptions(
            stored, new, stored_start, new_start, raw, span_start=new_start, tz_blob=None,
            all_day=all_day, drop_without_pattern=True,
        )  # fmt: skip
        old = _web(stored, new, stored_start, new_start, raw, None, all_day)
        assert (raw if got is KEEP else got) == old


def test_location_changes_strip_is_a_no_op_on_what_the_web_posts() -> None:
    def web_copy(text: str, structured: str | None) -> dict[str, str | None]:
        loaded = json.loads(structured) if structured else {}
        fields = loaded if isinstance(loaded, dict) else {}
        if text:
            fields["DisplayName"] = text
        else:
            fields.pop("DisplayName", None)
        return {
            SCALAR_LOCATION_KEY: text or None,
            LOCATION_KEY: json.dumps(fields) if fields else None,
        }

    stored = json.dumps({"DisplayName": "Old", "Street": "1 Main St"})
    for raw in ("", "  ", "Annex", " Annex\n Two ", "a\tb", " Annex "):
        posted = " ".join(raw.split())  # ``model.one_line``: what the editor stores
        for structured in (None, stored):
            assert location_changes(posted, structured) == web_copy(posted, structured)


def _meeting(status: str) -> Item:
    item = Item(message_class="IPM.Appointment", subject="s")
    item.properties.append(
        ItemProperty(prop_key="eas:Calendar:MeetingStatus", prop_type=0x1F, value_text=status)
    )
    return item


def test_live_organizer_meeting_is_the_spelled_out_predicate() -> None:
    for status in ("", "0", "1", "3", "5", "7", "9", "x"):
        item = _meeting(status)
        assert live_organizer_meeting(item) == (
            is_organizer_meeting(item) and not meeting_status(item) & CANCELLED_BIT
        )
    assert live_organizer_meeting(_meeting("1")) and not live_organizer_meeting(_meeting("5"))
