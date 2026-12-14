"""GetServerTimeZones ([MS-OXWSGTZ] §3.1.4.1) — serve time zone definitions.

macOS Calendar fetches these to interpret the TimeZoneDefinition ids that
calendar items reference. Definitions are derived per zone from the same
single-annual-rule Windows DST approximation the EAS TimeZone blob uses
(:func:`~pyexchangeserver.eas.dataclasses.timezone.encode_timezone` decoded
through :mod:`pyexchangeserver.content.wintz`), evaluated for the current year,
so EAS and EWS describe a zone identically.

Simplifications (documented, deliberate): the no-m:Ids default set (a small
curated set of common zones, `KNOWN_TIMEZONE_IDS`) always echoes IANA keys,
never Windows display strings (r5d-item-05 DECLINE, OUT-fence); each zone
carries exactly one t:TransitionsGroup of recurring day rules (no historical
transition list — the [MS-OXWSGTZ] schema allows this minimal shape) evaluated for
the current year -- unless its rules change within the next ten years (Cuba under
tzdata 2026f, Morocco's Ramadan clock): then one group per run of years, switched at
1 January by an AbsoluteDateTransition. A year that no annual rule can say (Morocco 2026,
three changes of the offset) is a group per constant spell (one Transition to a period), switched
by AbsoluteDateTransitions to groups at the exact wall-clock time of each change. An
explicitly-requested id (`m:Ids`) may
be either a resolvable IANA key OR a Windows display Id from the complete CLDR
table (see :mod:`pyexchangeserver.content.windows_zones`, ~139 Ids; it was widened
from a curated 20 — the no-m:Ids default set below is unchanged and still the 10
curated IANA zones, never the whole table) — a Windows Id is translated to
its IANA key to build the rules, then the response echoes back the *Windows*
Id/display name the client asked for (r5d-item-05, build-partial). Any other
unresolvable requested id is skipped rather than faulted, matching the
skip-don't-fail posture macOS expects, and logged at WARNING so a real client
sending an id this table doesn't know becomes visible in server logs.
ReturnFullTimeZoneData="false" returns Id/Name-only elements.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from functools import lru_cache
from xml.etree.ElementTree import Element
from xml.sax.saxutils import quoteattr

from ...content.calzone import key_year_changes, key_year_runs
from ...content.windows_zones import iana_for_windows, windows_for_iana
from ...content.wintz import decode_timezone_blob
from ...eas.dataclasses.timezone import encode_timezone
from ..soap import first_child, local_name, operation_response, response_message
from ..timezones import definition_xml as render_definition
from .base import EwsContext, operation

logger = logging.getLogger(__name__)

#: The curated "all zones" set served when the request carries no m:Ids.
KNOWN_TIMEZONE_IDS: tuple[str, ...] = (
    "UTC",
    "America/New_York",
    "America/Chicago",
    "America/Denver",
    "America/Los_Angeles",
    "Europe/London",
    "Europe/Paris",
    "Asia/Tokyo",
    "Asia/Shanghai",
    "Australia/Sydney",
)


def _offset_label(offset_minutes: int) -> str:
    """The ``UTC±HH:MM`` label for a local-minus-UTC offset (display name part)."""
    sign = "+" if offset_minutes >= 0 else "-"
    hours, mins = divmod(abs(offset_minutes), 60)
    return f"UTC{sign}{hours:02d}:{mins:02d}"


@lru_cache(maxsize=512)
def _definition_xml(zone_id: str, year: int, full: bool) -> str:
    """The t:TimeZoneDefinition for an IANA zone, or "" when the key is unknown.

    Derives Windows-style rules by round-tripping the EAS blob encoder through
    the wintz decoder (single-sourcing the DST approximation), then renders the
    Periods/TransitionsGroups/Transitions triple: a Std (and, with DST, a Dlt)
    period, one recurring transitions group, and one group-selecting transition.
    Cached per (zone, year, shape) — the encoder scans the year hour-by-hour.
    """
    try:
        rules = decode_timezone_blob(encode_timezone(zone_id, year=year))
    except (KeyError, ValueError, OSError):  # ZoneInfoNotFoundError is a KeyError;
        # Windows raises OSError(EINVAL) instead when the id contains
        # path-invalid characters (tzdata resolves ids as file paths)
        return ""
    std_offset = -(rules.bias + rules.standard_bias)
    name = f"({_offset_label(std_offset)}) {zone_id}"
    # A zone whose rules change between this year and ten years on: one group per run of years.
    runs = key_year_runs(zone_id, year) if full else None
    changes = key_year_changes(zone_id, year) if runs else None
    return render_definition(
        "t:TimeZoneDefinition", zone_id, name, rules, full=full, runs=runs, changes=changes
    )


#: The root `<t:TimeZoneDefinition Id="..." Name="...">` attribute pair as
#: `_definition_xml` renders it — anchored at the very start of the string so
#: substitution never touches a nested `t:Period`/`t:TransitionsGroup` Id/Name.
_ROOT_ATTRS_RE = re.compile(
    r"""^<t:TimeZoneDefinition Id=(?:"[^"]*"|'[^']*') Name=(?:"[^"]*"|'[^']*')"""
)


def _with_windows_attrs(definition_xml: str, windows_id: str, windows_display_name: str) -> str:
    """Swap the root element's Id/Name for the Windows Id/display string.

    `definition_xml` was rendered (and cached) for the *translated* IANA key
    per (c) — this substitutes only the two leading root attributes so a
    Windows-requested zone echoes the Windows Id/name the client asked for,
    without disturbing the Std/Dlt Periods or RecurringDayTransitions built
    from the IANA-keyed rules.
    """
    if not definition_xml:
        return definition_xml
    replacement = (
        f"<t:TimeZoneDefinition Id={quoteattr(windows_id)} Name={quoteattr(windows_display_name)}"
    )
    return _ROOT_ATTRS_RE.sub(replacement, definition_xml, count=1)


def _resolve_zone(zone_id: str) -> tuple[str, str | None, str | None]:
    """Translate one requested id for the rule build; report Windows echo info.

    Returns ``(lookup_key, windows_id, windows_display_name)``: `lookup_key`
    is the IANA key to feed `_definition_xml` (translated when `zone_id` is a
    recognized Windows display Id, else `zone_id` unchanged — the declined
    default-set half never reaches the translated branch since none of
    KNOWN_TIMEZONE_IDS is a Windows Id string). `windows_id`/
    `windows_display_name` are None for an ordinary IANA-key request; when
    not None the caller must echo them back on the rendered definition.
    """
    iana_key = iana_for_windows(zone_id)
    if iana_key is None:
        return zone_id, None, None
    resolved = windows_for_iana(iana_key)
    windows_display_name = resolved[1] if resolved is not None else None
    return iana_key, zone_id, windows_display_name


def _requested_ids(request: Element) -> tuple[str, ...] | None:
    """m:Ids' t:Id texts (deduplicated, in order), or None when m:Ids is absent."""
    ids = first_child(request, "Ids")
    if ids is None:
        return None
    texts = (
        child.text.strip()
        for child in ids
        if local_name(child.tag) == "Id" and child.text and child.text.strip()
    )
    return tuple(dict.fromkeys(texts))


@operation("GetServerTimeZones")
def handle_get_server_timezones(ctx: EwsContext) -> str:
    full = (ctx.request.get("ReturnFullTimeZoneData") or "true").strip() not in ("false", "0")
    requested_ids = _requested_ids(ctx.request)
    # Windows-Id translation applies ONLY to an explicit m:Ids request (item
    # 05, build-partial) — the no-m:Ids default set (KNOWN_TIMEZONE_IDS,
    # which itself contains the plain string "UTC", also a recognized
    # Windows Id) must keep emitting IANA keys unchanged (declined half,
    # OUT-fence): gate translation on `requested_ids is not None`, never on
    # a per-id lookup alone.
    explicit_request = requested_ids is not None
    zone_ids = requested_ids if requested_ids is not None else KNOWN_TIMEZONE_IDS
    year = datetime.now(UTC).year
    rendered: dict[str, str] = {}
    for zone_id in zone_ids:
        if explicit_request:
            lookup_key, windows_id, windows_display_name = _resolve_zone(zone_id)
        else:
            lookup_key, windows_id, windows_display_name = zone_id, None, None
        xml = _definition_xml(lookup_key, year, full)
        if xml and windows_id is not None and windows_display_name is not None:
            xml = _with_windows_attrs(xml, windows_id, windows_display_name)
        rendered[zone_id] = xml
    skipped = tuple(zone_id for zone_id, xml in rendered.items() if not xml)
    if skipped:
        # The WARNING lives HERE, never inside the lru_cached _definition_xml —
        # the cache would fire it once per (zone, year, shape) per process and
        # hide exactly the client that polls repeatedly. %r of the tuple keeps
        # client-controlled ids newline-safe (one log line, no sanitizer).
        logger.warning("GetServerTimeZones skipped unresolvable timezone id(s): %r", skipped)
    definitions = "".join(rendered.values())
    inner = f"<m:TimeZoneDefinitions>{definitions}</m:TimeZoneDefinitions>"
    message = response_message("GetServerTimeZones", "Success", "NoError", inner)
    return operation_response("GetServerTimeZones", [message])
