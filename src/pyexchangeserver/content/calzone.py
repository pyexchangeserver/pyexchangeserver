"""Calendar time zones: names and rule sets <-> the stored EAS TimeZone blob.

A calendar item's zone is stored ONCE, as the EAS ``eas:Calendar:Timezone`` blob (a base64
172-byte TIME_ZONE_INFORMATION, [MS-ASDTYPE] 2.7.6) — the key the EAS serializer already emits
and ``meetings.enqueue_invite`` already derives a VTIMEZONE from. Three producers feed it:

* an inbound iMIP ``TZID`` (:mod:`pyexchangeserver.content.imip`): an IANA key, a Windows zone
  Id, or a zone the invite's own VTIMEZONE defines;
* an EWS ``t:MeetingTimeZone`` / ``t:StartTimeZone`` / ``t:EndTimeZone`` /
  ``t:StartTimeZoneId`` / ``t:TimeZoneContext`` (:mod:`pyexchangeserver.ews.timezones`);
* an EAS client (the blob it sends).

This module is the shared resolution layer between them. A :class:`CalendarZone` pairs the
blob with its decoded rules and the *zone Id* it was built from (the Windows Id such as
``GMT Standard Time``, an IANA key, or a client-supplied custom Id), which is carried in the
blob's optional StandardName field — so the identity survives in the one stored value, can
never drift from the rules, and an EAS client that overwrites the blob replaces both together.

Resolution never raises: an unknown name yields ``None`` (callers fall back to UTC, the
pre-existing behaviour for an item with no zone information), and a name with no rules
behind it becomes a *name-only* zone (:attr:`CalendarZone.rules_known` False) so EWS can
still echo the Id the client chose.

This sits in the content layer (like :mod:`~pyexchangeserver.content.wintz`) and must not
import the EAS/EWS packages: ``delivery.py`` imports :mod:`~pyexchangeserver.content.imip`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from . import timefmt
from .tzblob import blob_standard_name, encode_rules, encode_timezone, utc_blob, with_name
from .windows_zones import WINDOWS_TZ, iana_for_windows, is_golden_key, windows_for_iana
from .wintz import (
    OffsetChange,
    TimeZoneRules,
    decode_timezone_blob,
    local_compact,
    parse_compact,
    tzid_for,
    utc_from_local,
    utc_offset_minutes,
)

#: Windows Ids / IANA keys that mean "plain UTC" (the blob carries no DST and zero bias).
_UTC_NAMES = frozenset({"UTC", "Etc/UTC", "Etc/GMT", "GMT", "Zulu", "Universal", "Etc/Universal"})


@dataclass(frozen=True, slots=True)
class CalendarZone:
    """A calendar time zone: the stored blob, its rules, and the Id it was built from."""

    #: Base64 172-byte TIME_ZONE_INFORMATION (what ``eas:Calendar:Timezone`` stores).
    blob: str
    rules: TimeZoneRules
    #: The zone Id carried in the blob's StandardName ("" when anonymous).
    name: str = ""
    #: False when only the Id is known (an unrecognized name with no rules behind it): the
    #: rules are the UTC placeholder and must not be presented as the zone's real rules.
    rules_known: bool = True

    @property
    def is_plain_utc(self) -> bool:
        """True for UTC with nothing to say beyond that (the legacy "no zone" blob)."""
        return self.rules.is_utc and not self.name


@dataclass(frozen=True, slots=True)
class ZoneIdentity:
    """How a zone is presented on the EWS wire: ``Id`` and ``Name`` of a definition."""

    id: str
    display_name: str
    rules_known: bool


# --------------------------------------------------------------------------- #
# Building zones
# --------------------------------------------------------------------------- #


@lru_cache(maxsize=4096)  # 139 Windows zones x the 11 years of an EWS definition window
def _iana_blob(key: str, year: int) -> str | None:
    """The unnamed blob for an IANA key in a reference year, or None when unknown.

    Cached: the encoder scans the year hour by hour.
    """
    try:
        return encode_timezone(key, year=year)
    except (KeyError, ValueError, OSError):  # ZoneInfoNotFoundError is a KeyError
        return None


def zone_for_iana(key: str, year: int, *, name: str | None = None) -> CalendarZone | None:
    """The zone for an IANA key under ``year``'s rules, or None for an unknown key.

    ``name`` overrides the Id carried in the blob; by default it is the Windows Id when ``key``
    is that Id's golden key (``Europe/London`` -> ``GMT Standard Time``), else the IANA key
    itself (``Europe/Amsterdam`` stays so — it keeps its own city as an outbound TZID, and
    :func:`identify` still presents it under its Windows Id).
    """
    blob = _iana_blob(key, year)
    if blob is None:
        return None
    if name is None:
        name = _default_id(key)
    named = with_name(blob, name)
    return CalendarZone(named, decode_timezone_blob(named), name)


def _is_iana_key(name: str) -> bool:
    if not name or name.startswith("/") or ".." in name:
        return False
    try:
        ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        return False
    return True


def iana_for_windows_name(name: str) -> str | None:
    """The IANA key a Windows zone Id (``GMT Standard Time``) or its display string
    (``(UTC+00:00) Dublin, Edinburgh, Lisbon, London``) denotes, or None for anything else."""
    text = name.strip()
    if not text:
        return None
    iana = iana_for_windows(text)
    if iana is not None:
        return iana
    return next((row.iana_key for row in WINDOWS_TZ if row.windows_display_name == text), None)


def zone_for_name(name: str, year: int) -> CalendarZone | None:
    """The zone a name denotes, or None when the name is not recognized.

    Accepts a Windows zone Id (``GMT Standard Time``), its display string
    (``(UTC+00:00) Dublin, Edinburgh, Lisbon, London``) or an IANA key; the result keeps the
    Windows Id (or the name the caller used) as its Id.
    """
    text = name.strip()
    if not text:
        return None
    iana = iana_for_windows(text)
    if iana is not None:
        return zone_for_iana(iana, year, name=text)
    for row in WINDOWS_TZ:
        if row.windows_display_name == text:
            return zone_for_iana(row.iana_key, year, name=row.windows_id)
    if _is_iana_key(text):
        return zone_for_iana(text, year)
    return None


def zone_for_rules(rules: TimeZoneRules, name: str = "") -> CalendarZone | None:
    """A zone from decoded rules (an inbound VTIMEZONE or an EWS definition), or None when
    the rules cannot be encoded as a valid TimeZone blob (an out-of-range transition)."""
    label = _canonical_id(name)
    blob = encode_rules(rules, name=label)
    try:
        decoded = decode_timezone_blob(blob)  # range-validates every SYSTEMTIME rule
    except ValueError:
        return None
    return CalendarZone(blob, decoded, label)


def name_only_zone(name: str) -> CalendarZone:
    """A zone known only by its Id: UTC placeholder rules, flagged ``rules_known=False``."""
    label = name.strip()
    blob = with_name(utc_blob(), label) if label else utc_blob()
    return CalendarZone(blob, decode_timezone_blob(blob), label, rules_known=False)


def _default_id(key: str) -> str:
    """The Id to carry for an IANA key: its Windows Id if the key is that Id's golden key."""
    mapped = windows_for_iana(key) if is_golden_key(key) else None
    return mapped[0] if mapped is not None else key


def _canonical_id(name: str) -> str:
    """The Id to carry for ``name``: the Windows Id for a golden IANA key, else as is."""
    return _default_id(name.strip())


def zone_from_blob(blob_b64: str) -> CalendarZone | None:
    """The zone a stored ``eas:Calendar:Timezone`` blob describes, or None when unreadable."""
    try:
        rules = decode_timezone_blob(blob_b64)
    except ValueError:
        return None
    name = blob_standard_name(blob_b64)
    # A UTC-rule blob that carries a non-UTC Id is a name-only zone (an Id we could not
    # resolve to rules when it was stored); a recognised UTC alias (a Windows Id from the
    # table such as "UTC", or an IANA key such as Atlantic/Reykjavik) stays plain UTC.
    name_only = (
        rules.is_utc
        and bool(name)
        and name not in _UTC_NAMES
        and iana_for_windows(name) is None
        and not _is_iana_key(name)
    )
    return CalendarZone(blob_b64, rules, name, rules_known=not name_only)


def _utc_zone() -> CalendarZone:
    zone = zone_from_blob(with_name(utc_blob(), "UTC"))
    assert zone is not None  # the all-zero blob decodes
    return zone


#: Plain UTC under its Windows Id: the zone of an item nobody named a zone for. EWS says ``UTC``
#: for such an item ([MS-OXWSMTGS] StartTimeZone), where an anonymous blob would carry no Id.
UTC_ZONE = _utc_zone()


# --------------------------------------------------------------------------- #
# Identity (the EWS Id / Name of a stored zone)
# --------------------------------------------------------------------------- #


def _loose_key(rules: TimeZoneRules) -> tuple[object, ...]:
    """Offsets plus transition month/weekday/week — the hour is where encoders differ."""
    return (
        rules.bias,
        rules.standard_bias,
        rules.daylight_bias,
        (rules.standard_date.month, rules.standard_date.day_of_week, rules.standard_date.week),
        (rules.daylight_date.month, rules.daylight_date.day_of_week, rules.daylight_date.week),
    )


def _offset_label(rules: TimeZoneRules) -> str:
    minutes = -(rules.bias + rules.standard_bias)
    sign = "+" if minutes >= 0 else "-"
    hours, mins = divmod(abs(minutes), 60)
    return f"UTC{sign}{hours:02d}:{mins:02d}"


_ROWS = {row.windows_id: row for row in WINDOWS_TZ}


def _windows_identity(name: str) -> ZoneIdentity | None:
    """The Windows identity of ``name`` when it is a Windows Id or an IANA key CLDR lists."""
    if name not in _ROWS:
        mapped = windows_for_iana(name)
        if mapped is None:
            return None
        name = mapped[0]
    row = _ROWS[name]
    return ZoneIdentity(row.windows_id, row.windows_display_name, True)


@lru_cache(maxsize=1024)
def _year_offsets(key: str, year: int) -> frozenset[int]:
    """The UTC offsets (minutes) a zone has in January and July of ``year``."""
    zone = ZoneInfo(key)
    offsets = (datetime(year, month, 1, 12, tzinfo=zone).utcoffset() for month in (1, 7))
    return frozenset(int(o.total_seconds() // 60) for o in offsets if o is not None)


@lru_cache(maxsize=512)
def identify(zone: CalendarZone, year: int) -> ZoneIdentity:
    """The ``Id``/``Name`` to present for a stored zone.

    Order: the Id carried in the blob when it resolves to a known zone whose offsets agree
    with the blob's rules; else the first Windows zone (the common ones lead the table) with
    the same rules in ``year`` (an EAS client's anonymous blob — zones sharing rules, such as
    the CET group, resolve to the first row); else the carried Id (a client-supplied custom
    zone) or a synthesized ``UTC±hhmm[-DST]`` Id.
    """
    if not zone.rules_known:
        return ZoneIdentity(zone.name, f"({_offset_label(zone.rules)}) {zone.name}", False)
    if zone.name:
        named = zone_for_name(zone.name, year)
        if named is not None and _loose_key(named.rules)[:3] == _loose_key(zone.rules)[:3]:
            known = _windows_identity(named.name)
            if known is not None:
                return known
            return ZoneIdentity(named.name, f"({_offset_label(named.rules)}) {named.name}", True)
    wanted = _loose_key(zone.rules)
    standard_offset = -(zone.rules.bias + zone.rules.standard_bias)
    for row in WINDOWS_TZ:
        # Cheap prefilter (the encoder scans a whole year): the row's zone must have the
        # blob's standard offset at some point in the year before its rules are built.
        if standard_offset not in _year_offsets(row.iana_key, year):
            continue
        candidate = zone_for_iana(row.iana_key, year)
        if candidate is not None and _loose_key(candidate.rules) == wanted:
            return ZoneIdentity(row.windows_id, row.windows_display_name, True)
    label = zone.name or tzid_for(zone.rules)
    return ZoneIdentity(label, f"({_offset_label(zone.rules)}) {label}", True)


def iana_for_zone(zone: CalendarZone) -> str | None:
    """The IANA key a named zone corresponds to (an outbound ``TZID``), or None.

    Only a zone whose Id is a Windows Id from the CLDR table, or itself an IANA key,
    names one; an anonymous blob has no TZID beyond the synthesized one.
    """
    if not zone.name or not zone.rules_known:
        return None
    iana = iana_for_windows(zone.name)
    if iana is not None:
        return iana
    return zone.name if _is_iana_key(zone.name) else None


# --------------------------------------------------------------------------- #
# Per-year rules
# --------------------------------------------------------------------------- #
#
# The stored blob holds ONE annual rule, built for a reference year. For a zone that is known by
# an IANA key the server does not need to live with that: every conversion below asks the zone's
# own rules for the year of the instant converted (``zoneinfo``), so a zone whose rules change
# between years (Cuba under tzdata 2026f, Morocco's Ramadan clock, any historic rule change)
# is right in every year. A zone known only by its rules (a client-supplied blob with no Id we
# resolve) keeps the single-rule arithmetic of :mod:`~pyexchangeserver.content.wintz`.
#
# What the wire can say is a separate matter: the EAS blob and the EWS 2007 t:MeetingTimeZone
# hold one rule, so they stay the rule of the event's year; the EWS 2010+ TimeZoneDefinition and
# the iCalendar VTIMEZONE can say a rule per year, from :func:`year_runs`. A year that no
# annual rule can say at all (more than two changes of the offset: Morocco 2026) is said as its
# exact changes, from :func:`year_changes`: ``AbsoluteDateTransition`` s in the EWS definition,
# onsets with ``RDATE`` s in the VTIMEZONE.

#: The years the ``zoneinfo`` arithmetic serves. Before 1970 the zone's own history (local mean
#: time, wartime offsets) is not what a calendar item means by its zone, and the last year
#: leaves room for the offset not to push an instant off the calendar: both ends keep the
#: single-rule arithmetic, as before.
_FIRST_ZONEINFO_YEAR = 1970
_LAST_ZONEINFO_YEAR = 9998


@lru_cache(maxsize=256)
def _known_offsets(key: str) -> frozenset[int]:
    """The UTC offsets (minutes) a zone has in January and July over a spread of years."""
    found: set[int] = set()
    for year in (2000, 2010, 2020, 2026, 2030):
        found |= _year_offsets(key, year)
    return frozenset(found)


@lru_cache(maxsize=1024)
def zone_key(zone: CalendarZone) -> str | None:
    """The IANA key whose own rules a zone's arithmetic follows, or None.

    A zone with an Id that resolves to an IANA zone (:func:`iana_for_zone`) and whose standard
    offset that zone really has. The offset check keeps a client's blob with a name that does not
    belong to its rules (a Berlin blob named ``Pacific Standard Time``) on its own rules.
    """
    key = iana_for_zone(zone)
    if key is None or zone.rules.is_utc:
        return None
    standard_offset = -(zone.rules.bias + zone.rules.standard_bias)
    return key if standard_offset in _known_offsets(key) else None


def _zoneinfo_year(key: str | None, year: int) -> ZoneInfo | None:
    if key is None or not _FIRST_ZONEINFO_YEAR <= year <= _LAST_ZONEINFO_YEAR:
        return None
    return ZoneInfo(key)


def zone_offset_minutes(zone: CalendarZone, utc: datetime) -> int:
    """The local-minus-UTC offset (minutes) of ``zone`` at a naive-UTC instant."""
    info = _zoneinfo_year(zone_key(zone), utc.year)
    if info is None:
        return utc_offset_minutes(zone.rules, utc)
    offset = utc.replace(tzinfo=UTC).astimezone(info).utcoffset()
    return int(offset.total_seconds() // 60) if offset is not None else 0


def local_to_utc_compact(local: str, zone: CalendarZone) -> str:
    """A local wall time (``yyyyMMddTHHmmss``) in ``zone`` -> compact UTC (``...Z``).

    The zone's own rules of the local time's year (see above); a time in the hour the clocks skip
    takes the offset before the gap, one in the hour they repeat the first, the way
    :func:`~pyexchangeserver.content.wintz.utc_from_local` reads the single rule.
    """
    naive = parse_compact(local)
    info = _zoneinfo_year(zone_key(zone), naive.year)
    if info is None:
        return utc_from_local(local, zone.rules)
    offset = naive.replace(tzinfo=info).utcoffset() or timedelta(0)
    try:
        return timefmt.strftime(naive - offset, "%Y%m%dT%H%M%SZ")
    except OverflowError as exc:  # the zone's offset pushes it past year 1 / 9999
        raise ValueError(f"{local!r} has no UTC instant in this zone: out of range") from exc


def utc_to_local_compact(utc: str, zone: CalendarZone) -> str:
    """Compact UTC -> the zone's local wall time (``yyyyMMddTHHmmss``, no Z)."""
    naive = parse_compact(utc)
    info = _zoneinfo_year(zone_key(zone), naive.year)
    if info is None:
        return local_compact(utc, zone.rules)
    try:
        local = naive.replace(tzinfo=UTC).astimezone(info).replace(tzinfo=None)
    except OverflowError as exc:  # the zone's offset pushes it past year 1 / 9999
        raise ValueError(f"{utc!r} has no local time in this zone: out of range") from exc
    return timefmt.strftime(local, "%Y%m%dT%H%M%S")


def local_date_of_utc(utc: str, zone: CalendarZone) -> str | None:
    """The zone-local calendar date (``YYYY-MM-DD``) of a compact UTC instant, or None."""
    try:
        local = utc_to_local_compact(utc, zone)
        return timefmt.strftime(datetime.strptime(local, "%Y%m%dT%H%M%S"), "%Y-%m-%d")
    except ValueError:
        return None


#: How many years after the item's own an EWS definition / VTIMEZONE spells out.
RULE_WINDOW_YEARS = 10


#: A year with more changes of the offset than this cannot be said by one annual rule (a standard
#: and a daylight onset): Morocco 2026 (the Ramadan spell, and 20 September the clocks stay at +00
#: for good), or a zone with two spells in one year (tzdata has them for the West Bank in 2040).
MAX_RULE_CHANGES = 2

#: How far apart the scan for changes samples a year: far shorter than any spell of a different
#: offset (the shortest in tzdata's recent years is Morocco's Ramadan, a month).
_CHANGE_SCAN_STEP = timedelta(days=1)


def _offset_at(zone: ZoneInfo, utc: datetime) -> int:
    offset = utc.replace(tzinfo=UTC).astimezone(zone).utcoffset()
    return int(offset.total_seconds() // 60) if offset is not None else 0


@lru_cache(maxsize=4096)
def _year_changes(key: str, year: int) -> tuple[OffsetChange, ...]:
    """Every change of the offset of an IANA zone in ``year``, in order, to the minute.

    Scans the year a day at a time, and bisects the day an offset differs from the one before
    it. (Two changes inside one day, which tzdata does not have, would show as their net.)
    """
    zone = ZoneInfo(key)
    minute = timedelta(minutes=1)
    cur = datetime(year, 1, 1)
    last = datetime(year + 1, 1, 1) - minute
    before = _offset_at(zone, cur)
    found: list[OffsetChange] = []
    while cur < last:
        probe = min(cur + _CHANGE_SCAN_STEP, last)
        after = _offset_at(zone, probe)
        if after != before:
            lo, hi = cur, probe  # the offset at lo is ``before``, the one at hi is not
            while hi - lo > minute:
                mid = lo + (hi - lo) / 2
                mid = mid.replace(second=0, microsecond=0)
                if mid <= lo:
                    mid = lo + minute
                if _offset_at(zone, mid) == before:
                    lo = mid
                else:
                    hi = mid
            found.append(OffsetChange(hi, _offset_at(zone, hi - minute), _offset_at(zone, hi)))
            before = after
        cur = probe
    return tuple(found)


def _pinned(key: str, year: int) -> tuple[OffsetChange, ...] | None:
    """The changes of ``year`` when one annual rule cannot say them, else None."""
    try:
        changes = _year_changes(key, year)
    except (OverflowError, ValueError):  # the scan left the calendar (year 0, year 10000)
        return None
    return changes if len(changes) > MAX_RULE_CHANGES else None


@lru_cache(maxsize=2048)
def _runs(key: str, first: int, last: int) -> tuple[tuple[int, TimeZoneRules], ...]:
    runs: list[tuple[int, TimeZoneRules]] = []
    for year in range(first, last + 1):
        try:
            blob = _iana_blob(key, year)
        except OverflowError:  # the scan left the calendar: no rule for this year
            blob = None
        if blob is None:
            return ()
        rules = decode_timezone_blob(blob)
        # A year with more changes than a rule can hold is a run of its own (its changes are
        # said one by one, see :func:`key_year_changes`), and so is the year after it.
        apart = _pinned(key, year) is not None or _pinned(key, year - 1) is not None
        if not runs or runs[-1][1] != rules or apart:
            runs.append((year, rules))
    return tuple(runs)


@lru_cache(maxsize=2048)
def _window_changes(
    key: str, first: int, last: int
) -> tuple[tuple[int, tuple[OffsetChange, ...]], ...]:
    pinned = ((year, _pinned(key, year)) for year in range(first, last + 1))
    return tuple((year, changes) for year, changes in pinned if changes is not None)


def key_year_runs(key: str, year: int) -> tuple[tuple[int, TimeZoneRules], ...] | None:
    """:func:`year_runs` for an IANA key: the runs of ``year`` .. ``year`` + 10, or None when the
    key is unknown or the zone's rules are the same in every year of the window."""
    last = min(year + RULE_WINDOW_YEARS, _LAST_ZONEINFO_YEAR)
    if year > last:
        return None
    runs = _runs(key, year, last)
    return runs if len(runs) > 1 else None


def key_year_changes(key: str, year: int) -> dict[int, tuple[OffsetChange, ...]]:
    """The years of ``year`` .. ``year`` + 10 that one annual rule cannot say, each with its
    changes of the offset (Morocco 2026: three). Empty for nearly every zone and year.

    :func:`key_year_runs` gives such a year a run of its own; the EWS definition says its changes
    as ``AbsoluteDateTransition`` s and the VTIMEZONE as onsets with ``RDATE`` s, which is exact.
    The EAS blob and the 2007 ``t:MeetingTimeZone`` hold one rule and keep the year's first two
    changes as that rule."""
    last = min(year + RULE_WINDOW_YEARS, _LAST_ZONEINFO_YEAR)
    return dict(_window_changes(key, year, last)) if year <= last else {}


def year_changes(zone: CalendarZone, year: int) -> dict[int, tuple[OffsetChange, ...]]:
    """:func:`key_year_changes` for an identified zone ({} for any other)."""
    key = zone_key(zone)
    return key_year_changes(key, year) if key is not None else {}


def year_runs(zone: CalendarZone, year: int) -> tuple[tuple[int, TimeZoneRules], ...] | None:
    """The annual rules of an identified zone over ``year`` .. ``year`` + 10, as runs of years.

    ``((first_year, rules), ...)``: each run holds from its first year until the next run's
    (the last run on, indefinitely); consecutive years with the same rules are one run. None
    when the zone is not known by an IANA key (its blob is all there is) or its rules are the
    same in every year of the window -- the caller then spells the zone's own rule, exactly as
    it always did.
    """
    key = zone_key(zone)
    return key_year_runs(key, year) if key is not None else None
