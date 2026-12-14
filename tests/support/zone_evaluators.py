"""What a client makes of a zone's wire forms, evaluated instant by instant.

The tests of a zone whose rules change between years compare what the server SAYS (an EWS
``TimeZoneDefinition``, an iCalendar ``VTIMEZONE``) with what ``zoneinfo`` KNOWS, so what the
server says is read here the way a client reads it, by code that shares nothing with the server's
own readers:

* :func:`definition_offset`: a ``t:TimeZoneDefinition`` ([MS-OXWSGTZ]): periods, the groups of
  recurring transitions, and the top-level transitions that choose among them (a transition to a
  group or period, then an ``AbsoluteDateTransition`` to the next);
* :func:`vtimezone_offset`: a ``VTIMEZONE`` (RFC 5545 section 3.6.5): every onset of every
  STANDARD / DAYLIGHT observance (its DTSTART, its RDATEs and its yearly RRULE), each in the
  local time of the offset before it, the last onset before the instant deciding.

Offsets are minutes, local minus UTC. Instants are naive UTC datetimes.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from xml.etree.ElementTree import Element

_DAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
_ICAL_DAYS = {"SU": 6, "MO": 0, "TU": 1, "WE": 2, "TH": 3, "FR": 4, "SA": 5}  # Monday = 0


def _name(element: Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _child(element: Element, name: str) -> Element | None:
    return next((c for c in element if _name(c) == name), None)


def _children(element: Element | None, name: str) -> list[Element]:
    return [c for c in element if _name(c) == name] if element is not None else []


def _text(element: Element, name: str) -> str:
    child = _child(element, name)
    return (child.text or "").strip() if child is not None else ""


def _minutes(duration: str) -> int:
    """An xs:duration (``PT1H0M``, ``-PT1H0M``) in minutes."""
    match = re.fullmatch(r"(-)?PT(?:(\d+)H)?(?:(\d+)M)?", duration)
    assert match, duration
    total = int(match[2] or 0) * 60 + int(match[3] or 0)
    return -total if match[1] else total


def _nth_weekday(year: int, month: int, weekday: int, nth: int) -> datetime:
    """The ``nth`` (``-1``: last) weekday (Monday = 0) of a month, at midnight."""
    if nth > 0:
        first = datetime(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (nth - 1))
    last = datetime(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


# --------------------------------------------------------------------------- #
# EWS TimeZoneDefinition
# --------------------------------------------------------------------------- #


class _Definition:
    def __init__(self, element: Element) -> None:
        self.offsets: dict[str, int] = {
            p.get("Id") or "": -_minutes(p.get("Bias") or "PT0M")
            for p in _children(_child(element, "Periods"), "Period")
        }
        self.groups: dict[str, list[Element]] = {
            g.get("Id") or "": list(g)
            for g in _children(_child(element, "TransitionsGroups"), "TransitionsGroup")
        }
        transitions = _child(element, "Transitions")
        self.transitions = list(transitions) if transitions is not None else []

    def _target(self, transition: Element) -> tuple[str, str]:
        to = _child(transition, "To")
        assert to is not None
        return to.get("Kind") or "", (to.text or "").strip()

    def group_offset(self, group: str, utc: datetime) -> int:
        """The offset of a group of recurring transitions at an instant: each transition is a
        local time (in the offset before it) in a month; the one before the instant decides."""
        members = self.groups[group]
        if len(members) == 1 and _name(members[0]) == "Transition":
            return self.offsets[self._target(members[0])[1]]
        for member in members:
            assert _name(member) in {"RecurringDayTransition", "RecurringDateTransition"}, (
                f"group {group}: {_name(member)} is not read here"
            )
        found: list[tuple[datetime, str]] = []  # (local wall time, period it goes to)
        for year in (utc.year - 1, utc.year, utc.year + 1):
            for member in members:
                clock = _minutes(_text(member, "TimeOffset"))
                month = int(_text(member, "Month"))
                if _name(member) == "RecurringDayTransition":
                    weekday = (_DAYS.index(_text(member, "DayOfWeek")) - 1) % 7
                    day = _nth_weekday(year, month, weekday, int(_text(member, "Occurrence")))
                else:
                    day = datetime(year, month, int(_text(member, "Day")))
                found.append((day + timedelta(minutes=clock), self._target(member)[1]))
        found.sort()
        # The offset before a change is the one the change before it went to (the list is three
        # years long, so the first change's predecessor is the last of the year before).
        state = self.offsets[found[0][1]]
        for index in range(1, len(found)):
            local, target = found[index]
            before = self.offsets[found[index - 1][1]]
            if local - timedelta(minutes=before) > utc:
                break
            state = self.offsets[target]
        return state

    def state_offset(self, state: tuple[str, str], utc: datetime) -> int:
        kind, target = state
        return self.offsets[target] if kind == "Period" else self.group_offset(target, utc)

    def offset(self, utc: datetime) -> int:
        """The offset at ``utc``: the first top-level transition gives the start; each
        ``AbsoluteDateTransition`` switches at its (local) date-time, read in the offset the
        state before it had."""
        first, *rest = self.transitions
        assert _name(first) == "Transition", _name(first)
        state = self._target(first)
        for transition in rest:
            assert _name(transition) == "AbsoluteDateTransition", _name(transition)
            local = datetime.fromisoformat(_text(transition, "DateTime"))
            guess = local - timedelta(minutes=self.state_offset(state, local))
            at = local - timedelta(minutes=self.state_offset(state, guess))
            if at <= utc:
                state = self._target(transition)
        return self.state_offset(state, utc)


def definition_offset(definition: Element, utc: datetime) -> int:
    """The UTC offset (minutes) a ``t:TimeZoneDefinition`` element gives at a naive-UTC instant."""
    return _Definition(definition).offset(utc)


def definition_evaluator(definition: Element):  # noqa: ANN201 - a closure over a parsed definition
    parsed = _Definition(definition)
    return parsed.offset


# --------------------------------------------------------------------------- #
# iCalendar VTIMEZONE
# --------------------------------------------------------------------------- #


def _ical_offset(text: str) -> int:
    match = re.fullmatch(r"([+-])(\d{2})(\d{2})(\d{2})?", text.strip())
    assert match, text
    minutes = int(match[2]) * 60 + int(match[3])
    return -minutes if match[1] == "-" else minutes


def _ical_local(text: str) -> datetime:
    return datetime.strptime(text.strip()[:15], "%Y%m%dT%H%M%S")


def _onsets(props: dict[str, list[str]], last_year: int) -> list[datetime]:
    """The local onsets of one observance: DTSTART, the RDATEs, and the yearly RRULE's."""
    start = _ical_local(props["DTSTART"][0])
    found = [start]
    for rdate in props.get("RDATE", []):
        found += [_ical_local(part) for part in rdate.split(",")]
    for rrule in props.get("RRULE", []):
        parts = dict(part.split("=", 1) for part in rrule.split(";"))
        assert parts["FREQ"] == "YEARLY", rrule
        until = None
        if "UNTIL" in parts:
            until = _ical_local(parts["UNTIL"])  # in UTC: compared below in UTC
        offset_from = _ical_offset(props["TZOFFSETFROM"][0])
        for year in range(start.year, last_year + 1):
            month = int(parts["BYMONTH"])
            if "BYDAY" in parts:
                match = re.fullmatch(r"(-?\d)?([A-Z]{2})", parts["BYDAY"])
                assert match, rrule
                day = _nth_weekday(year, month, _ICAL_DAYS[match[2]], int(match[1] or 1))
            else:
                day = datetime(year, month, int(parts["BYMONTHDAY"]))
            onset = day + timedelta(hours=start.hour, minutes=start.minute)
            if onset < start:
                continue
            if until is not None and onset - timedelta(minutes=offset_from) > until:
                continue
            if onset != start:
                found.append(onset)
    return found


def vtimezone_changes(lines: list[str], last_year: int = 2045) -> list[tuple[datetime, int, int]]:
    """Every onset of a VTIMEZONE as ``(UTC instant, offset before, offset after)``, in order.

    The lines are the unfolded content lines between ``BEGIN:VTIMEZONE`` and its end. Only the
    properties RFC 5545 defines for an observance are read: ``X-PYX-YEARS`` and the like are
    ignored, as any other client ignores them.
    """
    observances: list[dict[str, list[str]]] = []
    current: dict[str, list[str]] | None = None
    for line in lines:
        if line in ("BEGIN:STANDARD", "BEGIN:DAYLIGHT"):
            current = {}
        elif line in ("END:STANDARD", "END:DAYLIGHT"):
            assert current is not None
            observances.append(current)
            current = None
        elif current is not None:
            name, _sep, value = line.partition(":")
            current.setdefault(name.split(";")[0], []).append(value)
    changes: list[tuple[datetime, int, int]] = []
    for props in observances:
        before = _ical_offset(props["TZOFFSETFROM"][0])
        after = _ical_offset(props["TZOFFSETTO"][0])
        for local in _onsets(props, last_year):
            changes.append((local - timedelta(minutes=before), before, after))
    return sorted(changes)


def vtimezone_offset(lines: list[str], utc: datetime) -> int:
    """The UTC offset (minutes) a VTIMEZONE gives at a naive-UTC instant: the offset the last
    onset up to the instant goes to; before every onset, the offset the first came from."""
    changes = vtimezone_changes(lines)
    offset = changes[0][1]
    for at, _before, after in changes:
        if at > utc:
            break
        offset = after
    return offset


def vtimezone_evaluator(lines: list[str]):  # noqa: ANN201 - a closure over parsed onsets
    changes = vtimezone_changes(lines)

    def offset(utc: datetime) -> int:
        state = changes[0][1]
        for at, _before, after in changes:
            if at > utc:
                break
            state = after
        return state

    return offset
