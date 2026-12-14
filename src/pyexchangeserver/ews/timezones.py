"""EWS calendar time zones: wire forms <-> :class:`~pyexchangeserver.content.calzone.CalendarZone`.

A calendar item's zone is stored once, as the EAS TimeZone blob (see
:mod:`pyexchangeserver.content.calzone`); this module is the EWS face of it. Four wire shapes
name a zone, by the RequestServerVersion a client targets ([MS-OXWSMTGS] §2.2.4.6,
[MS-OXWSGTZ] §2.2.4.12):

* ``t:MeetingTimeZone`` (``t:TimeZoneType``) — Exchange 2007 / 2007_SP1, which is what macOS
  sends: a ``TimeZoneName`` attribute and/or ``BaseOffset`` + ``Standard``/``Daylight``
  ``t:TimeChangeType`` transitions.
* ``t:StartTimeZone`` / ``t:EndTimeZone`` (``t:TimeZoneDefinitionType``) — Exchange 2010+:
  an ``Id`` (a Windows zone Id) and ``Name``, with inline ``Periods`` / ``TransitionsGroups`` /
  ``Transitions`` when the client does not assume the server knows the Id.
* ``t:StartTimeZoneId`` / ``t:EndTimeZoneId`` — Exchange 2013+: a bare Id string.
* the ``t:TimeZoneContext`` SOAP header — a ``TimeZoneDefinition`` whose zone the request's
  zone-less ``xs:dateTime`` values are local to.

Parsing is permissive and never raises: a name we recognise (Windows Id, display string, IANA
key) wins over inline rules; inline rules are used for an unrecognised Id; an Id with nothing
behind it becomes a *name-only* zone (echoed back, UTC for arithmetic); nothing usable yields
None and the caller keeps the item zone-less (the pre-existing UTC behaviour).

Sign convention: durations here are in the Windows ``Bias`` direction — ``UTC = local + bias``
— which is what ``[MS-OXWSGTZ]`` Period ``Bias`` uses (``PT9H`` for UTC-9). The 2007
``t:TimeZoneType`` spec does not state its sign; a ``Daylight`` offset that is POSITIVE (DST
moves the clock forward, so a bias-direction value would be negative) is taken as the other
convention on input, and a recognised ``TimeZoneName`` takes precedence over the numbers.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape, quoteattr

from ..content import timefmt
from ..content.calzone import (
    CalendarZone,
    OffsetChange,
    ZoneIdentity,
    identify,
    local_to_utc_compact,
    name_only_zone,
    year_changes,
    year_runs,
    zone_for_name,
    zone_for_rules,
)
from ..content.wintz import TimeZoneRules, TransitionRule, rules_from_offsets
from .soap import first_child, local_name

#: Windows wDayOfWeek order (Sun=0 .. Sat=6) as t:DayOfWeekType names.
DAY_NAMES = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_DAY_INDEX = {name: index for index, name in enumerate(DAY_NAMES)}
_WEEK_INDEX = {"First": 1, "Second": 2, "Third": 3, "Fourth": 4, "Last": 5}
_WEEK_NAMES = {1: "First", 2: "Second", 3: "Third", 4: "Fourth", 5: "Last"}
MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_MONTH_NUMBER = {name: number for number, name in enumerate(MONTH_NAMES, start=1)}

_NO_RULE = TransitionRule(month=0, day_of_week=0, week=0, hour=0, minute=0)


# --------------------------------------------------------------------------- #
# RequestServerVersion
# --------------------------------------------------------------------------- #


def server_generation(version: str) -> int:
    """The EWS generation a RequestServerVersion denotes: 2007, 2010 or 2013.

    ``Exchange2007``/``Exchange2007_SP1`` -> 2007; ``Exchange2010``/``_SP1``/``_SP2`` -> 2010;
    everything newer (``Exchange2013``/``_SP1``, ``V2015_*``, ``V2016_*``...) and anything
    unrecognised -> 2013, the newest shape.
    """
    text = version.strip()
    if text.startswith("Exchange2007"):
        return 2007
    if text.startswith("Exchange2010"):
        return 2010
    return 2013


# --------------------------------------------------------------------------- #
# xs:duration / xs:time
# --------------------------------------------------------------------------- #

_DURATION = re.compile(
    r"^(?P<sign>-)?P(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$"
)


def duration_minutes(text: str | None) -> int | None:
    """An xs:duration in whole minutes (sign kept), or None when it does not parse."""
    if text is None:
        return None
    match = _DURATION.match(text.strip())
    if match is None or text.strip() in ("P", "-P") or text.strip().endswith("T"):
        return None
    try:
        total = (
            int(match["days"] or 0) * 1440
            + int(match["hours"] or 0) * 60
            + int(match["minutes"] or 0)
            + int(float(match["seconds"] or 0) // 60)
        )
    except (ValueError, OverflowError):
        # A digit run past int()'s limit; seconds past float's range (inf, and inf // 60 is NaN).
        return None
    return -total if match["sign"] else total


#: Largest zone offset, or clock change, a client may state, in minutes either way: a day. No real
#: zone comes near it, and a wilder number only breaks the zone built from it (the zone blob holds
#: its offsets in 32 bits).
_MAX_OFFSET_MINUTES = 1440


def _offset_minutes(text: str | None) -> int | None:
    """A zone offset (an xs:duration) in minutes, or None when it does not parse or is more than
    :data:`_MAX_OFFSET_MINUTES` either way."""
    minutes = duration_minutes(text)
    return minutes if minutes is not None and abs(minutes) <= _MAX_OFFSET_MINUTES else None


def xs_duration(minutes: int) -> str:
    """An xs:duration for a minute count (``300`` -> ``PT5H0M``, sign leading)."""
    sign = "-" if minutes < 0 else ""
    hours, mins = divmod(abs(minutes), 60)
    return f"{sign}PT{hours}H{mins}M"


def _clock(text: str | None) -> tuple[int, int] | None:
    """(hour, minute) of an xs:time (``02:00:00``), tolerating a zone suffix."""
    if text is None:
        return None
    match = re.match(r"^(\d{2}):(\d{2})", text.strip())
    if match is None:
        return None
    hour, minute = int(match[1]), int(match[2])
    return (hour, minute) if hour < 24 and minute < 60 else None


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #


def _text(element: Element, name: str) -> str:
    child = first_child(element, name)
    return (child.text or "").strip() if child is not None else ""


def _rule_from_relative(
    day_name: str, week_name: str, month_name: str, hour: int, minute: int
) -> TransitionRule | None:
    dow = _DAY_INDEX.get(day_name)  # Day / Weekday / WeekendDay have no single weekday
    week = _WEEK_INDEX.get(week_name)
    month = _MONTH_NUMBER.get(month_name)
    if dow is None or week is None or month is None:
        return None
    return TransitionRule(month=month, day_of_week=dow, week=week, hour=hour, minute=minute)


def _rule_from_date(day: str, hour: int, minute: int) -> TransitionRule | None:
    """An approximate recurring rule for a fixed ``AbsoluteDate`` transition.

    Windows TIME_ZONE_INFORMATION only recurs by "nth weekday of month"; a fixed date is
    mapped to the weekday occurrence it falls on in its own year (exact for that year).
    """
    try:
        when = datetime.strptime(day.strip()[:10], "%Y-%m-%d")
    except ValueError:
        return None
    last_week = when.day + 7 > _days_in_month(when.year, when.month)
    return TransitionRule(
        month=when.month,
        day_of_week=(when.weekday() + 1) % 7,
        week=5 if last_week else (when.day - 1) // 7 + 1,
        hour=hour,
        minute=minute,
    )


def _days_in_month(year: int, month: int) -> int:
    return calendar.monthrange(year, month)[1]


def _rule_from_time_change(change: Element) -> TransitionRule | None:
    """A ``t:TimeChangeType`` (Standard/Daylight) transition as a recurring rule."""
    clock = _clock(_text(change, "Time"))
    if clock is None:
        return None
    relative = first_child(change, "RelativeYearlyRecurrence")
    if relative is not None:
        return _rule_from_relative(
            _text(relative, "DaysOfWeek"),
            _text(relative, "DayOfWeekIndex"),
            _text(relative, "Month"),
            *clock,
        )
    absolute = first_child(change, "AbsoluteDate")
    if absolute is not None:
        return _rule_from_date(absolute.text or "", *clock)
    return None


def _rules_from_time_zone_type(element: Element) -> TimeZoneRules | None:
    """Rules from a ``t:TimeZoneType`` BaseOffset/Standard/Daylight, or None."""
    base = _offset_minutes(_text(element, "BaseOffset"))
    if base is None:
        return None
    standard = first_child(element, "Standard")
    daylight = first_child(element, "Daylight")
    standard_offset = _offset_minutes(_text(standard, "Offset")) if standard is not None else 0
    daylight_offset = _offset_minutes(_text(daylight, "Offset")) if daylight is not None else None
    # A positive Daylight offset means the east-positive convention (see module docstring).
    flip = daylight_offset is not None and daylight_offset > 0
    sign = -1 if flip else 1
    bias = sign * base
    std_bias = sign * (standard_offset or 0)
    fixed = TimeZoneRules(bias, std_bias, 0, _NO_RULE, _NO_RULE)
    if standard is None or daylight is None or not daylight_offset:
        return fixed
    standard_rule = _rule_from_time_change(standard)
    daylight_rule = _rule_from_time_change(daylight)
    if standard_rule is None or daylight_rule is None:
        return fixed
    try:
        return TimeZoneRules(
            bias=bias,
            standard_bias=std_bias,
            daylight_bias=sign * daylight_offset,
            standard_date=standard_rule,
            daylight_date=daylight_rule,
        )
    except ValueError:  # pragma: no cover - the dataclass does not validate; kept defensive
        return fixed


def _whole_number(text: str) -> int | None:
    """``text`` as a whole number, or None when it is not one.

    ``str.isdigit()`` alone does not make ``int()`` safe: a superscript two passes it and fails the
    conversion, and so does a run of digits past CPython's limit on integer strings."""
    try:
        return int(text) if text.isdigit() else None
    except ValueError:
        return None


def _serializable_transition(element: Element | None) -> tuple[int, TransitionRule] | None:
    """``(Bias, rule)`` of a ``t:SerializableTimeZoneTime``; the rule is :data:`_NO_RULE` when the
    zone has no transition (Month / DayOrder 0, absent, out of range or not a number). None when
    the element is missing or carries no readable Bias (not a number, or more than
    :data:`_MAX_OFFSET_MINUTES` either way)."""
    if element is None:
        return None
    try:
        bias = int(_text(element, "Bias"))
    except ValueError:
        return None
    if abs(bias) > _MAX_OFFSET_MINUTES:
        return None
    month = _whole_number(_text(element, "Month"))
    order = _whole_number(_text(element, "DayOrder"))
    clock = _clock(_text(element, "Time"))
    if month is None or order is None or clock is None:
        return bias, _NO_RULE
    if not (1 <= month <= 12 and order >= 1):
        return bias, _NO_RULE
    year = _text(element, "Year")
    if year:  # a "dynamic" zone: DayOrder is the day of the month in that Year (1-31)
        try:
            rule = _rule_from_date(f"{int(year):04d}-{month:02d}-{order:02d}", *clock)
        except ValueError:
            rule = None
        return bias, rule or _NO_RULE
    weekday = _DAY_INDEX.get(_text(element, "DayOfWeek"))
    if weekday is None or order > 5:
        return bias, _NO_RULE
    rule = TransitionRule(
        month=month, day_of_week=weekday, week=order, hour=clock[0], minute=clock[1]
    )
    return bias, rule


def rules_from_serializable_time_zone(element: Element | None) -> TimeZoneRules | None:
    """Rules out of a ``t:SerializableTimeZone`` (GetUserAvailability's ``t:TimeZone``), or None.

    [MS-OXWAVLS] 3.1.4.1.3.19: "The TimeZone element in the GetUserAvailabilityRequest WSDL
    message represents the time zone in which the DateTime values in the request are specified.
    The DateTime values that are returned by this protocol are also in this time zone."
    (3.1.4.1.2: "All times that are returned in the GetUserAvailability operation response will
    be in this time zone.")

    The structure is the Win32 TIME_ZONE_INFORMATION in XML, the Windows sign convention
    throughout: ``Bias`` is minutes with UTC = local + Bias (480 for Pacific, 0 for London, -60 for
    Berlin); ``StandardTime`` is the transition TO standard time and ``DaylightTime`` the
    transition TO daylight time, each with a ``Bias`` RELATIVE to the zone's (0 and -60), a
    ``Time`` of day on the clock in force before the change, and -- 3.1.4.1.3.20 -- "for relative
    time zones, the nth occurrence of the day that is specified in the DayOfWeek element" (1-5,
    5 = "the Sunday of the last week of the month"). A ``Year`` makes ``DayOrder`` the actual day
    of the month ("dynamic time zones"); it is taken as the weekday rule that date falls on, as for
    an EWS ``AbsoluteDate``. "For time zones that do not have transitions, 0 (zero) SHOULD be
    used" (Month / DayOrder): the zone is then fixed at ``Bias``. Because the rules are applied
    to the date being converted -- not read as one fixed offset -- a window that straddles a
    clock change converts each end with the offset that was in force then.

    A zone with the same do-nothing transition twice and Bias 0 (what a client with no zone to
    name sends) is plain UTC (``rules.is_utc``). Never raises: anything unreadable is None.
    """
    if element is None:
        return None
    try:
        bias = int(_text(element, "Bias"))
    except ValueError:
        return None
    if abs(bias) > _MAX_OFFSET_MINUTES:
        return None
    standard = _serializable_transition(first_child(element, "StandardTime"))
    daylight = _serializable_transition(first_child(element, "DaylightTime"))
    standard_bias, standard_rule = standard if standard is not None else (0, _NO_RULE)
    daylight_bias, daylight_rule = daylight if daylight is not None else (0, _NO_RULE)
    if (
        standard_rule.month == 0
        or daylight_rule.month == 0
        or daylight_bias == standard_bias  # the clocks would not move
    ):
        return TimeZoneRules(bias, standard_bias, 0, _NO_RULE, _NO_RULE)
    return TimeZoneRules(bias, standard_bias, daylight_bias, standard_rule, daylight_rule)


def _periods(definition: Element) -> dict[str, tuple[str, int]]:
    """``Period`` Id -> (Name, bias minutes) from a definition's ``t:Periods``."""
    periods = first_child(definition, "Periods")
    found: dict[str, tuple[str, int]] = {}
    for period in periods if periods is not None else ():
        if local_name(period.tag) != "Period":
            continue
        bias = _offset_minutes(period.get("Bias"))
        if bias is not None:
            found[period.get("Id") or ""] = (period.get("Name") or "", bias)
    return found


def _transition_target(transition: Element) -> tuple[str, str]:
    """(Kind, id) of a transition's ``t:To``."""
    target = first_child(transition, "To")
    if target is None:
        return "", ""
    return target.get("Kind") or "", (target.text or "").strip()


def _selected_group_or_period(definition: Element, year: int) -> tuple[str, str]:
    """The (Kind, id) in effect in ``year`` from the top-level ``t:Transitions`` list.

    The first transition is the initial target; each ``AbsoluteDateTransition`` switches to a
    later one from its DateTime on (the way eras such as the 2007 US DST change are encoded).
    """
    transitions = first_child(definition, "Transitions")
    selected = ("", "")
    for transition in transitions if transitions is not None else ():
        when = _text(transition, "DateTime")
        if when and selected != ("", ""):
            try:
                if int(when[:4]) > year:
                    continue
            except ValueError:
                continue
        target = _transition_target(transition)
        if target != ("", ""):
            selected = target
    return selected


def _recurring_rule(transition: Element, year: int) -> TransitionRule | None:
    clock = duration_minutes(_text(transition, "TimeOffset"))
    month = _text(transition, "Month")
    if clock is None or not month.isdigit() or not 1 <= int(month) <= 12 or not 0 <= clock < 1440:
        return None
    hour, minute = divmod(clock, 60)
    kind = local_name(transition.tag)
    if kind == "RecurringDayTransition":
        dow = _DAY_INDEX.get(_text(transition, "DayOfWeek"))
        occurrence = _text(transition, "Occurrence")
        try:
            week = 5 if int(occurrence) == -1 else int(occurrence)
        except ValueError:
            return None
        if dow is None or not 1 <= week <= 5:
            return None
        return TransitionRule(
            month=int(month), day_of_week=dow, week=week, hour=hour, minute=minute
        )
    if kind == "RecurringDateTransition":
        try:
            return _rule_from_date(
                f"{year:04d}-{int(month):02d}-{int(_text(transition, 'Day')):02d}", hour, minute
            )
        except ValueError:
            return None
    return None


def _rules_from_year_changes(
    definition: Element, periods: dict[str, tuple[str, int]], year: int
) -> TimeZoneRules | None:
    """The annual rule of ``year`` when the definition says the year as its own changes (see
    :func:`_multi_group_xml`): top-level ``AbsoluteDateTransition`` s to groups that each hold
    one period (a constant spell), dated in the year. As the EAS blob of such a year, it is the
    year's first two changes: the first to a ``Daylight`` period and the first to a ``Standard``
    one (the periods are named so by this server), each as the weekday of its month the change
    falls on. None for a definition that
    does not say a year that way.
    """
    spells: dict[str, str] = {}  # group Id -> the one period it holds
    all_groups = first_child(definition, "TransitionsGroups")
    for group in all_groups if all_groups is not None else ():
        members = list(group)
        if len(members) == 1 and local_name(members[0].tag) == "Transition":
            spell_kind, spell_to = _transition_target(members[0])
            if spell_kind == "Period" and spell_to in periods:
                spells[group.get("Id") or ""] = spell_to
    transitions = first_child(definition, "Transitions")
    dated: list[tuple[datetime, str]] = []
    for transition in transitions if transitions is not None else ():
        if local_name(transition.tag) != "AbsoluteDateTransition":
            continue
        kind, target = _transition_target(transition)
        try:
            when = datetime.strptime(_text(transition, "DateTime")[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
        if kind == "Group" and target in spells and when.year == year:
            dated.append((when, spells[target]))
    # the transition that opens the year (1 January, 00:00) is the state it starts in, not a change
    changes = [(when, target) for when, target in sorted(dated) if when != datetime(year, 1, 1)]
    if len(changes) < 2:
        return None
    first: dict[str, tuple[datetime, str]] = {}
    for when, target in changes:
        first.setdefault(periods[target][0], (when, target))
    if "Standard" not in first or "Daylight" not in first:
        return None
    (std_when, std_id), (dst_when, dst_id) = first["Standard"], first["Daylight"]
    std_rule = _rule_from_date(f"{std_when:%Y-%m-%d}", std_when.hour, std_when.minute)
    dst_rule = _rule_from_date(f"{dst_when:%Y-%m-%d}", dst_when.hour, dst_when.minute)
    if std_rule is None or dst_rule is None:
        return None
    try:
        return rules_from_offsets(-periods[std_id][1], -periods[dst_id][1], std_rule, dst_rule)
    except ValueError:
        return None


def _rules_from_definition(definition: Element, year: int) -> TimeZoneRules | None:
    """Rules out of a ``t:TimeZoneDefinitionType``'s inline Periods/Transitions, or None.

    Uses the group (era) in effect in ``year``; two recurring transitions into two periods
    make the DST pair (the period with the smaller bias is daylight time), a single target
    period is a fixed-offset zone. Anything else is unrepresentable here -> None.
    """
    periods = _periods(definition)
    if not periods:
        return None
    exact = _rules_from_year_changes(definition, periods, year)
    if exact is not None:
        return exact
    kind, target = _selected_group_or_period(definition, year)
    if kind == "Period" and target in periods:
        return rules_from_offsets(-periods[target][1])
    if kind != "Group":
        return rules_from_offsets(-next(iter(periods.values()))[1]) if len(periods) == 1 else None
    groups = first_child(definition, "TransitionsGroups")
    group = next(
        (
            g
            for g in (groups if groups is not None else ())
            if local_name(g.tag) == "TransitionsGroup" and (g.get("Id") or "") == target
        ),
        None,
    )
    if group is None:
        return None
    recurring: list[tuple[str, TransitionRule]] = []
    plain: list[str] = []
    for transition in group:
        to_kind, to_id = _transition_target(transition)
        if to_kind != "Period" or to_id not in periods:
            continue
        rule = _recurring_rule(transition, year)
        if rule is not None:
            recurring.append((to_id, rule))
        elif local_name(transition.tag) == "Transition":
            plain.append(to_id)
    if len(recurring) == 2:
        (id_a, rule_a), (id_b, rule_b) = recurring
        bias_a, bias_b = periods[id_a][1], periods[id_b][1]
        if bias_a == bias_b:
            return rules_from_offsets(-bias_a)
        # The periods say which is daylight time when they are named so (Exchange's own
        # definitions are, and so are ours): the clocks can go BACK for a spell (Morocco's
        # Ramadan), which the bias cannot tell. Otherwise the smaller bias (= further east) is it.
        names = (periods[id_a][0], periods[id_b][0])
        if names == ("Daylight", "Standard"):
            a_is_dst = True
        elif names == ("Standard", "Daylight"):
            a_is_dst = False
        else:
            a_is_dst = bias_a < bias_b
        (dst_id, dst_rule), (std_id, std_rule) = (
            ((id_a, rule_a), (id_b, rule_b)) if a_is_dst else ((id_b, rule_b), (id_a, rule_a))
        )
        try:
            return rules_from_offsets(-periods[std_id][1], -periods[dst_id][1], std_rule, dst_rule)
        except ValueError:
            return rules_from_offsets(-periods[std_id][1])
    if len(plain) == 1:
        return rules_from_offsets(-periods[plain[0]][1])
    return None


def zone_from_definition(definition: Element, year: int) -> CalendarZone | None:
    """The zone a ``t:TimeZoneDefinition``-typed element names (StartTimeZone, EndTimeZone,
    a TimeZoneContext's TimeZoneDefinition), or None when it names nothing usable."""
    zone_id = (definition.get("Id") or "").strip()
    display = (definition.get("Name") or "").strip()
    for candidate in (zone_id, display):
        known = zone_for_name(candidate, year) if candidate else None
        if known is not None:
            return known
    try:
        rules = _rules_from_definition(definition, year)
    except (ValueError, KeyError, IndexError):
        rules = None
    label = zone_id or display
    zone = zone_for_rules(rules, label) if rules is not None else None
    if zone is not None:
        return zone
    return name_only_zone(label) if label else None


def zone_from_meeting_timezone(element: Element, year: int) -> CalendarZone | None:
    """The zone a Exchange-2007 ``t:MeetingTimeZone`` names, or None."""
    name = (element.get("TimeZoneName") or "").strip()
    known = zone_for_name(name, year) if name else None
    if known is not None:
        return known
    try:
        rules = _rules_from_time_zone_type(element)
    except (ValueError, KeyError, IndexError):
        rules = None
    zone = zone_for_rules(rules, name) if rules is not None else None
    if zone is not None:
        return zone
    return name_only_zone(name) if name else None


def zone_from_id(text: str | None, year: int) -> CalendarZone | None:
    """The zone a bare ``StartTimeZoneId``/``EndTimeZoneId`` string names, or None."""
    label = (text or "").strip()
    if not label:
        return None
    return zone_for_name(label, year) or name_only_zone(label)


#: Zone-carrying CalendarItem children, in preference order for the item's single stored
#: zone: the start side wins, because the EAS item has one zone and Start anchors it.
START_ZONE_ELEMENTS = ("StartTimeZone", "StartTimeZoneId", "MeetingTimeZone")
END_ZONE_ELEMENTS = ("EndTimeZone", "EndTimeZoneId")
ZONE_ELEMENTS = frozenset(START_ZONE_ELEMENTS + END_ZONE_ELEMENTS)


def zone_from_element(element: Element, year: int) -> CalendarZone | None:
    """The zone one CalendarItem zone child (any of :data:`ZONE_ELEMENTS`) names."""
    name = local_name(element.tag)
    if name == "MeetingTimeZone":
        return zone_from_meeting_timezone(element, year)
    if name in ("StartTimeZone", "EndTimeZone"):
        return zone_from_definition(element, year)
    if name in ("StartTimeZoneId", "EndTimeZoneId"):
        return zone_from_id(element.text, year)
    return None


def item_zone(
    calendar_item: Element, year: int, *, prefer_end: bool = False
) -> CalendarZone | None:
    """The single zone to store for a t:CalendarItem, from its zone children.

    The start side (StartTimeZone, StartTimeZoneId, MeetingTimeZone) wins over the end side,
    because the stored item has ONE zone and Start anchors it; ``prefer_end`` flips the order
    (the zone zone-less End values are read in).
    """
    order = (
        (*END_ZONE_ELEMENTS, *START_ZONE_ELEMENTS)
        if prefer_end
        else (
            *START_ZONE_ELEMENTS,
            *END_ZONE_ELEMENTS,
        )
    )
    for wanted in order:
        child = first_child(calendar_item, wanted)
        if child is not None:
            zone = zone_from_element(child, year)
            if zone is not None:
                return zone
    return None


def context_zone(header_definition: Element | None, year: int) -> CalendarZone | None:
    """The zone of a ``t:TimeZoneContext`` header's ``t:TimeZoneDefinition`` (or the header
    element itself when a client omits the wrapper), or None."""
    if header_definition is None:
        return None
    return zone_from_definition(header_definition, year)


# --------------------------------------------------------------------------- #
# Zone-less dateTime values
# --------------------------------------------------------------------------- #

_HAS_OFFSET = re.compile(r"(Z|[+-]\d{2}:\d{2})$")


def is_zone_less(value: str) -> bool:
    """Whether an ``xs:dateTime`` carries no ``Z`` / offset (a date is not a date-time at all)."""
    text = value.strip()
    return "T" in text and _HAS_OFFSET.search(text) is None


def localize_naive(value: str, zone: CalendarZone | None) -> str:
    """An offset-less ``xs:dateTime`` read as local to ``zone``, as a UTC (``...Z``) value.

    Values that already carry ``Z``/an offset, are dates, or do not parse pass through
    untouched (the caller's strict parser then accepts or rejects them as before), and so does
    everything when no zone is known — zone-less values stay UTC, the pre-existing reading.
    """
    text = value.strip()
    if zone is None or "T" not in text or _HAS_OFFSET.search(text):
        return value
    try:
        naive = datetime.fromisoformat(text)
    except ValueError:
        return value
    if naive.tzinfo is not None:
        return value
    try:
        utc = local_to_utc_compact(timefmt.strftime(naive, "%Y%m%dT%H%M%S"), zone)
        converted = datetime.strptime(utc, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:  # at the very edge of the calendar the zone's offset leaves no instant
        return value
    return timefmt.strftime(converted, "%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# Emission
# --------------------------------------------------------------------------- #


def _offset_label(rules: TimeZoneRules) -> str:
    minutes = -(rules.bias + rules.standard_bias)
    sign = "+" if minutes >= 0 else "-"
    hours, mins = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours:02d}:{mins:02d}"


def _recurring_transition(to_period: str, rule: TransitionRule) -> str:
    """One t:RecurringDayTransition into ``to_period`` from a Windows-style rule.

    The SYSTEMTIME week 1-4 is the [MS-OXWSGTZ] Occurrence directly; week 5 ("last") is
    Occurrence -1. TimeOffset is the rule's local wall time from midnight, expressed in the
    offset in effect before the transition — the convention both encodings share.
    """
    occurrence = -1 if rule.week == 5 else rule.week
    return (
        "<t:RecurringDayTransition>"
        f'<t:To Kind="Period">{to_period}</t:To>'
        f"<t:TimeOffset>{xs_duration(rule.hour * 60 + rule.minute)}</t:TimeOffset>"
        f"<t:Month>{rule.month}</t:Month>"
        f"<t:DayOfWeek>{DAY_NAMES[rule.day_of_week]}</t:DayOfWeek>"
        f"<t:Occurrence>{occurrence}</t:Occurrence>"
        "</t:RecurringDayTransition>"
    )


def definition_xml(
    tag: str,
    zone_id: str,
    name: str,
    rules: TimeZoneRules | None,
    *,
    full: bool = True,
    runs: Sequence[tuple[int, TimeZoneRules]] | None = None,
    changes: Mapping[int, Sequence[OffsetChange]] | None = None,
) -> str:
    """A ``t:TimeZoneDefinitionType`` element named ``tag`` (``t:TimeZoneDefinition``,
    ``t:StartTimeZone``...). ``rules=None`` (or ``full=False``) renders the Id/Name-only form,
    which the XSD allows (the whole child sequence is optional).

    With rules: a Std (and, with DST, a Dlt) period, one recurring transitions group, and one
    group-selecting transition — the single-annual-rule shape :mod:`.operations.getservertimezones`
    has always served, now shared so EAS, GetServerTimeZones and item zones agree.

    With ``runs`` (a zone whose rules change between years, from
    :func:`~pyexchangeserver.content.calzone.year_runs`): the [MS-OXWSGTZ] form with one
    transitions group per run of years, see :func:`_multi_group_xml`. ``rules`` is then the rule
    of the first run (the item's own year), which the first group says.

    ``changes`` (from :func:`~pyexchangeserver.content.calzone.year_changes`) names the years of
    ``runs`` that one annual rule cannot say; such a year is a run of its own, and is said as the
    exact changes of its offset, see :func:`_multi_group_xml`.
    """
    head = f"<{tag} Id={quoteattr(zone_id)} Name={quoteattr(name)}"
    if rules is None or not full:
        return head + "/>"
    if runs:
        return _multi_group_xml(head, tag, runs, changes or {})
    periods = (
        f'<t:Period Bias="{xs_duration(rules.bias + rules.standard_bias)}"'
        ' Name="Standard" Id="Std"/>'
    )
    if rules.has_dst:
        periods += (
            f'<t:Period Bias="{xs_duration(rules.bias + rules.daylight_bias)}"'
            ' Name="Daylight" Id="Dlt"/>'
        )
        group_body = _recurring_transition("Dlt", rules.daylight_date) + _recurring_transition(
            "Std", rules.standard_date
        )
    else:
        group_body = '<t:Transition><t:To Kind="Period">Std</t:To></t:Transition>'
    return (
        f"{head}>"
        f"<t:Periods>{periods}</t:Periods>"
        f'<t:TransitionsGroups><t:TransitionsGroup Id="0">{group_body}</t:TransitionsGroup>'
        "</t:TransitionsGroups>"
        '<t:Transitions><t:Transition><t:To Kind="Group">0</t:To></t:Transition></t:Transitions>'
        f"</{tag}>"
    )


def _multi_group_xml(
    head: str,
    tag: str,
    runs: Sequence[tuple[int, TimeZoneRules]],
    changes: Mapping[int, Sequence[OffsetChange]],
) -> str:
    """The definition of a zone whose rules change between years ([MS-OXWSGTZ] 2.2.4.12).

    One ``t:TransitionsGroup`` per run of years with the same rule, numbered from 0; the
    top-level ``t:Transitions`` is a ``t:Transition`` to group 0 and an
    ``t:AbsoluteDateTransition`` to each later group at 1 January (local) of the run's first year,
    the way eras such as the 2007 US DST change are encoded (:func:`_selected_group_or_period`
    reads it back). The last group goes on for ever. Every period a group needs is listed once,
    under a unique Id (``Std``, ``Dlt``, then ``Std1``, ``Dlt1``...): a period is its Bias.

    A year in ``changes`` is one that no annual rule can say (Morocco 2026: the clocks go back
    for Ramadan, forward after it, and back for good on 20 September). Each constant spell of it
    is a group of its own holding one ``t:Transition`` to the period (the body of a run without
    DST; a period shared by two spells is one group), and the top-level transitions switch
    between them: one to the group in effect on 1 January, and an ``t:AbsoluteDateTransition`` to
    the group of each change of the offset, at the wall-clock time of the change read in the
    offset before it (the convention of ``t:TimeOffset``). The top level only ever names
    groups, as Exchange's own definitions do.
    """
    periods: dict[tuple[str, int], str] = {}

    def period(kind: str, bias: int) -> str:
        known = periods.get((kind, bias))
        if known is None:
            seen = sum(1 for k, _b in periods if k == kind)
            known = periods[(kind, bias)] = ("Std" if kind == "Standard" else "Dlt") + (
                str(seen) if seen else ""
            )
        return known

    def absolute(to: str, kind: str, when: str) -> str:
        return (
            f'<t:AbsoluteDateTransition><t:To Kind="{kind}">{to}</t:To>'
            f"<t:DateTime>{when}</t:DateTime></t:AbsoluteDateTransition>"
        )

    groups: list[str] = []
    transitions: list[str] = []
    spell_groups: dict[str, str] = {}  # period Id -> the group holding just that period

    def spell(period_id: str) -> str:
        known = spell_groups.get(period_id)
        if known is None:
            known = spell_groups[period_id] = str(len(groups))
            body = f'<t:Transition><t:To Kind="Period">{period_id}</t:To></t:Transition>'
            groups.append(f'<t:TransitionsGroup Id="{known}">{body}</t:TransitionsGroup>')
        return known

    for index, (first_year, rules) in enumerate(runs):
        standard = period("Standard", rules.bias + rules.standard_bias)
        exact = changes.get(first_year)
        if exact:
            standard_offset = -(rules.bias + rules.standard_bias)

            def period_at(offset: int, standard_offset: int = standard_offset) -> str:
                return period("Standard" if offset == standard_offset else "Daylight", -offset)

            start = spell(period_at(exact[0].before))
            if index:
                transitions.append(absolute(start, "Group", f"{first_year:04d}-01-01T00:00:00"))
            else:
                transitions.append(
                    f'<t:Transition><t:To Kind="Group">{start}</t:To></t:Transition>'
                )
            for change in exact:
                when = f"{change.local:%Y-%m-%dT%H:%M:%S}"
                transitions.append(absolute(spell(period_at(change.after)), "Group", when))
            continue
        if rules.has_dst:
            daylight = period("Daylight", rules.bias + rules.daylight_bias)
            body = _recurring_transition(daylight, rules.daylight_date) + _recurring_transition(
                standard, rules.standard_date
            )
        else:
            body = f'<t:Transition><t:To Kind="Period">{standard}</t:To></t:Transition>'
        group = len(groups)
        groups.append(f'<t:TransitionsGroup Id="{group}">{body}</t:TransitionsGroup>')
        if index:
            transitions.append(absolute(str(group), "Group", f"{first_year:04d}-01-01T00:00:00"))
        else:
            transitions.append(f'<t:Transition><t:To Kind="Group">{group}</t:To></t:Transition>')
    period_xml = "".join(
        f'<t:Period Bias="{xs_duration(bias)}" Name="{kind}" Id="{period_id}"/>'
        for (kind, bias), period_id in periods.items()
    )
    return (
        f"{head}>"
        f"<t:Periods>{period_xml}</t:Periods>"
        f"<t:TransitionsGroups>{''.join(groups)}</t:TransitionsGroups>"
        f"<t:Transitions>{''.join(transitions)}</t:Transitions>"
        f"</{tag}>"
    )


def _time_change_xml(tag: str, rule: TransitionRule, offset_minutes: int) -> str:
    return (
        f"<t:{tag}><t:Offset>{xs_duration(offset_minutes)}</t:Offset>"
        "<t:RelativeYearlyRecurrence>"
        f"<t:DaysOfWeek>{DAY_NAMES[rule.day_of_week]}</t:DaysOfWeek>"
        f"<t:DayOfWeekIndex>{_WEEK_NAMES[rule.week]}</t:DayOfWeekIndex>"
        f"<t:Month>{MONTH_NAMES[rule.month - 1]}</t:Month>"
        "</t:RelativeYearlyRecurrence>"
        f"<t:Time>{rule.hour:02d}:{rule.minute:02d}:00</t:Time></t:{tag}>"
    )


#: How plain UTC is presented: Id ``UTC`` and the Windows display name of that zone.
UTC_IDENTITY = ZoneIdentity("UTC", "(UTC) Coordinated Universal Time", True)


def zone_description(zone: CalendarZone, year: int) -> str:
    """The text description of a zone ``t:TimeZone`` carries ([MS-OXWSMTGS] 2.2.4.6 / 2.2.4.17:
    "a text description of a time zone"): the Windows display name Exchange gives it, e.g.
    ``(UTC) Coordinated Universal Time``."""
    ident = UTC_IDENTITY if zone.is_plain_utc else identify(zone, year)
    return ident.display_name


def meeting_time_zone_xml(zone: CalendarZone, ident: ZoneIdentity) -> str:
    """``t:MeetingTimeZone`` (Exchange 2007): TimeZoneName + BaseOffset + Standard/Daylight.

    One rule is all this shape holds ([MS-OXWSMTGS] ``t:TimeZoneType``), so a zone whose rules
    change between years is spelled with the rule of the item's own year (the blob's), as is the
    EAS ``Timezone`` blob macOS reads. The 2010+ definition (:func:`definition_xml`) says more."""
    head = f"<t:MeetingTimeZone TimeZoneName={quoteattr(ident.id)}"
    if not ident.rules_known:
        return head + "/>"
    rules = zone.rules
    parts = [f"<t:BaseOffset>{xs_duration(rules.bias)}</t:BaseOffset>"]
    if rules.has_dst:
        parts.append(_time_change_xml("Standard", rules.standard_date, rules.standard_bias))
        parts.append(_time_change_xml("Daylight", rules.daylight_date, rules.daylight_bias))
    return f"{head}>{''.join(parts)}</t:MeetingTimeZone>"


def zone_elements_xml(
    zone: CalendarZone, generation: int, year: int
) -> tuple[list[str], list[str]]:
    """The zone children for a CalendarItem as ``(before_tail, after_tail)``.

    ``before_tail`` sits between ``t:Recurrence`` and ``t:AllowNewTimeProposal`` in the
    CalendarItemType sequence (MeetingTimeZone for a 2007 request; StartTimeZone then
    EndTimeZone for 2010+); ``after_tail`` follows AllowNewTimeProposal (StartTimeZoneId then
    EndTimeZoneId, 2013+). An anonymous plain-UTC zone (an item with no zone information) is
    named ``UTC``, as Exchange names the zone of an item made in it.
    """
    ident = UTC_IDENTITY if zone.is_plain_utc else identify(zone, year)
    if generation <= 2007:
        return [meeting_time_zone_xml(zone, ident)], []
    rules = zone.rules if ident.rules_known else None
    # A zone whose rules change between this year and ten years on says each year's rules (the
    # 2010+ definition can); the 2007 t:MeetingTimeZone above, like the EAS blob, holds one rule
    # and keeps the rule of the item's own year -- a limit of those formats, not of this server.
    runs = year_runs(zone, year) if rules is not None else None
    changes = year_changes(zone, year) if runs else None
    before = [
        definition_xml(f"t:{tag}", ident.id, ident.display_name, rules, runs=runs, changes=changes)
        for tag in ("StartTimeZone", "EndTimeZone")
    ]
    after: list[str] = []
    if generation >= 2013:
        after = [
            f"<t:{tag}>{escape(ident.id)}</t:{tag}>" for tag in ("StartTimeZoneId", "EndTimeZoneId")
        ]
    return before, after
