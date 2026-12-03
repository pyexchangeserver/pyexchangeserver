"""EAS TimeZone blob encoder ([MS-ASDTYPE] 2.7 / Win32 TIME_ZONE_INFORMATION).

EAS carries a calendar item's time zone as a base64-encoded 172-byte
TIME_ZONE_INFORMATION struct. This builds one from an IANA zone using a
single-annual-rule DST approximation (the documented acceptable simplification),
computing the transition SYSTEMTIMEs for a reference year, or from already
decoded :class:`~pyexchangeserver.content.wintz.TimeZoneRules` (an inbound
VTIMEZONE or an EWS time-zone definition).

Lives in the content layer (not :mod:`pyexchangeserver.eas.dataclasses`) so the
iMIP/delivery layer can build blobs without importing the EAS package;
:mod:`pyexchangeserver.eas.dataclasses.timezone` re-exports it unchanged. The two
optional 32-WCHAR name fields are used to carry a zone identity (the Windows
zone Id, e.g. ``GMT Standard Time``) so EWS can echo the zone a client named;
[MS-ASDTYPE] 2.7.6 defines them as an optional description and clients ignore
them.

Layout (all little-endian):
    Bias            LONG (4)     minutes; Bias = UTC - local
    StandardName    32x WCHAR (64) — ignored by clients
    StandardDate    SYSTEMTIME (16)
    StandardBias    LONG (4)     usually 0
    DaylightName    32x WCHAR (64)
    DaylightDate    SYSTEMTIME (16)
    DaylightBias    LONG (4)     usually -60
SYSTEMTIME: wYear, wMonth, wDayOfWeek, wDay(=week 1-5, 5=last), wHour, wMinute,
    wSecond, wMilliseconds — each u16. A recurring rule uses wYear=0; wMonth=0
    means "no transition".
"""

from __future__ import annotations

import base64
import calendar as _calendar
import struct
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from .wintz import (
    TimeZoneRules,
    TransitionRule,
    is_year_end_rule,
    year_end_rule,
    year_start_rule,
)

_ZERO = timedelta(0)
_NAME = b"\x00" * 64  # 32 WCHARs
_NAME_CHARS = 31  # 32 WCHARs including the terminating NUL


def _systemtime(
    month: int = 0, dow: int = 0, week: int = 0, hour: int = 0, minute: int = 0
) -> bytes:
    return struct.pack("<8H", 0, month, dow, week, hour, minute, 0, 0)


def _bias_minutes(offset: timedelta) -> int:
    return -int(offset.total_seconds() // 60)


#: How far apart the scan samples the year. A day is far shorter than any spell of DST (the
#: shortest in tzdata's recent years is Morocco's Ramadan, a month), and it makes the scan ~24
#: times cheaper than an hourly one: a calendar view needs the rules of 139 zones x 11 years.
_SCAN_STEP = timedelta(days=1)


def _find_transitions(zone: ZoneInfo, year: int) -> tuple[datetime | None, datetime | None]:
    """The exact UTC instants ``(on, off)`` in ``year`` where DST first turns on and off.

    Either may be None: a year can have only one of them (Cuba in tzdata 2026f starts DST on
    8 March 2026 and ends it only in 2027). Scans in UTC, a day at a time (wall-clock scanning
    misses/misplaces transitions because the skipped hour never occurs and the repeated hour
    occurs twice), then bisects the detected day to the minute -- zones with :30/:45 base
    offsets (Lord Howe, Chatham) transition off the whole UTC hour.
    """
    cur = datetime(year, 1, 1, tzinfo=UTC)
    last = datetime(year + 1, 1, 1, tzinfo=UTC) - timedelta(hours=1)  # the last hour sampled
    prev_dst = cur.astimezone(zone).dst() != _ZERO
    found: dict[bool, datetime] = {}
    while cur < last:
        before, cur = cur, min(cur + _SCAN_STEP, last)
        is_dst = cur.astimezone(zone).dst() != _ZERO
        if is_dst != prev_dst and is_dst not in found:
            found[is_dst] = _bisect_transition(zone, before, cur, to_dst=is_dst)
            if len(found) == 2:
                break
        prev_dst = is_dst
    return found.get(True), found.get(False)


def _bisect_transition(zone: ZoneInfo, lo: datetime, hi: datetime, *, to_dst: bool) -> datetime:
    """Narrow a transition to the minute: dst(lo) != to_dst, dst(hi) == to_dst."""
    while hi - lo > timedelta(minutes=1):
        mid = lo + (hi - lo) / 2
        mid = mid.replace(second=0, microsecond=0)
        if mid <= lo:
            mid += timedelta(minutes=1)
        if (mid.astimezone(zone).dst() != _ZERO) == to_dst:
            hi = mid
        else:
            lo = mid
    return hi


def _systemtime_for(dt: datetime) -> bytes:
    dow = (dt.weekday() + 1) % 7  # Python Mon=0..Sun=6 -> Win Sun=0..Sat=6
    week = (dt.day - 1) // 7 + 1
    if dt.day + 7 > _calendar.monthrange(dt.year, dt.month)[1]:
        week = 5  # last occurrence
    return _systemtime(month=dt.month, dow=dow, week=week, hour=dt.hour, minute=dt.minute)


def encode_timezone(zone_key: str, *, year: int) -> str:
    """Build the base64 TimeZone blob for an IANA zone in a reference year.

    A year whose DST changes only once (one transition in the year, the other in a
    neighbouring year) is written the way Windows' dynamic-DST data writes it: the missing
    transition is a date at the edge of the year -- see
    :func:`~pyexchangeserver.content.wintz.year_end_rule` (DST started and runs on) and
    :func:`~pyexchangeserver.content.wintz.year_start_rule` (DST was already running).
    """
    return encode_zoneinfo(ZoneInfo(zone_key), year=year)


def encode_zoneinfo(zone: ZoneInfo, *, year: int) -> str:
    """:func:`encode_timezone` for an already loaded zone (also how a test brings its own)."""
    try:
        dst_on, dst_off = _find_transitions(zone, year)
    except (OverflowError, ValueError):
        # Years 1 and 9999: the scan leaves the calendar. A zone with no DST that year never
        # needed the scan (it is the old "jan.dst() == jul.dst()" test); a zone with DST cannot
        # be described there, so the error reaches the caller as it always did.
        if (
            datetime(year, 1, 1, 12, tzinfo=zone).dst()
            != datetime(year, 7, 1, 12, tzinfo=zone).dst()
        ):
            raise
        dst_on = dst_off = None
    if (dst_on is None) != (dst_off is None):
        return _encode_unpaired(zone, year, dst_on, dst_off)

    jan = datetime(year, 1, 1, 12, tzinfo=zone)
    jul = datetime(year, 7, 1, 12, tzinfo=zone)

    if jan.dst() == jul.dst():
        if dst_on is None or dst_off is None:  # no DST
            standard = jan if jan.dst() == _ZERO else jul
            return _blob(
                _bias_minutes(standard.utcoffset() or _ZERO), _systemtime(), 0, _systemtime()
            )
        # Both changes in a year whose January and July agree: the clocks change for a spell
        # inside one half of the year (Morocco's Ramadan, tzdata's negative DST). The offsets
        # either side of the change are read at the change itself, not at the two sample dates.
        minute = timedelta(minutes=1)
        std_offset = (dst_on - minute).astimezone(zone).utcoffset() or _ZERO
        dl_offset = dst_on.astimezone(zone).utcoffset() or _ZERO
    else:
        standard = jan if jan.dst() == _ZERO else jul
        std_offset = standard.utcoffset() or _ZERO
        daylight = jul if standard is jan else jan
        dl_offset = daylight.utcoffset() or _ZERO
    bias = _bias_minutes(std_offset)
    dl_bias = -int((dl_offset - std_offset).total_seconds() // 60)
    # SYSTEMTIME transition rules carry the local wall time in the offset in
    # effect BEFORE the transition (Windows convention): DaylightDate is in
    # standard time, StandardDate in daylight time.
    daylight_date = (
        _systemtime_for((dst_on + std_offset).replace(tzinfo=None)) if dst_on else _systemtime()
    )
    standard_date = (
        _systemtime_for((dst_off + dl_offset).replace(tzinfo=None)) if dst_off else _systemtime()
    )
    return _blob(bias, standard_date, dl_bias, daylight_date)


def _encode_unpaired(
    zone: ZoneInfo, year: int, dst_on: datetime | None, dst_off: datetime | None
) -> str:
    """The blob of a year with exactly one DST transition (the other edge is a year edge)."""
    minute = timedelta(minutes=1)
    if dst_on is not None:
        std_offset = (dst_on - minute).astimezone(zone).utcoffset() or _ZERO
        dl_offset = dst_on.astimezone(zone).utcoffset() or _ZERO
        daylight_date = _systemtime_for((dst_on + std_offset).replace(tzinfo=None))
        standard_date = _rule_systemtime(year_end_rule(year))
    else:
        assert dst_off is not None
        dl_offset = (dst_off - minute).astimezone(zone).utcoffset() or _ZERO
        std_offset = dst_off.astimezone(zone).utcoffset() or _ZERO
        daylight_date = _rule_systemtime(year_start_rule(year))
        standard_date = _systemtime_for((dst_off + dl_offset).replace(tzinfo=None))
    dl_bias = -int((dl_offset - std_offset).total_seconds() // 60)
    return _blob(_bias_minutes(std_offset), standard_date, dl_bias, daylight_date)


def _name_field(name: str) -> bytes:
    """A 32-WCHAR little-endian name field (truncated to 31 chars, NUL padded)."""
    raw = name[:_NAME_CHARS].encode("utf-16-le", "ignore")
    return raw.ljust(64, b"\x00")


def _blob(
    bias: int,
    standard_date: bytes,
    daylight_bias: int,
    daylight_date: bytes,
    *,
    standard_bias: int = 0,
    standard_name: str = "",
    daylight_name: str = "",
) -> str:
    raw = (
        struct.pack("<l", bias)
        + (_name_field(standard_name) if standard_name else _NAME)
        + standard_date
        + struct.pack("<l", standard_bias)
        + (_name_field(daylight_name) if daylight_name else _NAME)
        + daylight_date
        + struct.pack("<l", daylight_bias)
    )
    assert len(raw) == 172
    return base64.b64encode(raw).decode("ascii")


def _rule_systemtime(rule: TransitionRule) -> bytes:
    if rule.month == 0:
        return _systemtime()
    if is_year_end_rule(rule):  # Windows' spelling of the end of the year: 23:59:59.999
        return struct.pack("<8H", 0, rule.month, rule.day_of_week, rule.week, 23, 59, 59, 999)
    return _systemtime(
        month=rule.month, dow=rule.day_of_week, week=rule.week, hour=rule.hour, minute=rule.minute
    )


def encode_rules(rules: TimeZoneRules, *, name: str = "") -> str:
    """Encode already-decoded rules as a TimeZone blob (the inverse of
    :func:`~pyexchangeserver.content.wintz.decode_timezone_blob`).

    ``name`` (a zone Id such as ``GMT Standard Time``) is written to the
    StandardName field so :func:`blob_standard_name` can recover it.
    """
    return _blob(
        rules.bias,
        _rule_systemtime(rules.standard_date),
        rules.daylight_bias,
        _rule_systemtime(rules.daylight_date),
        standard_bias=rules.standard_bias,
        standard_name=name,
    )


def with_name(blob_b64: str, name: str) -> str:
    """The same blob with its StandardName set to ``name`` (rules untouched)."""
    raw = bytearray(base64.b64decode(blob_b64, validate=True))
    if len(raw) != 172:
        raise ValueError(f"TimeZone blob is {len(raw)} bytes, expected 172")
    raw[4:68] = _name_field(name) if name else _NAME
    return base64.b64encode(bytes(raw)).decode("ascii")


def blob_standard_name(blob_b64: str) -> str:
    """The blob's StandardName text ("" when unset or the blob is unreadable), printable only."""
    try:
        raw = base64.b64decode(blob_b64, validate=True)
    except ValueError:
        return ""
    if len(raw) != 172:
        return ""
    name = raw[4:68].decode("utf-16-le", "ignore").split("\x00", 1)[0]
    # The field is client-controlled (an EAS device writes it) and later echoed into EWS XML;
    # keep printable characters only so a hostile name cannot make a response ill-formed.
    return "".join(char for char in name if char.isprintable())


def utc_blob() -> str:
    """A UTC time zone (Bias 0, no DST)."""
    return _blob(0, _systemtime(), 0, _systemtime())
