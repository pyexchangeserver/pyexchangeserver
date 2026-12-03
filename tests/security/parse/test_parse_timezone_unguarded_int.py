"""Unguarded int()/float() on client numeric attributes in EWS timezone parsing.

Attacker: (3) another signed-in account, via a client-supplied timezone element
(``t:SerializableTimeZone`` on GetUserAvailability, or a duration string anywhere
``duration_minutes`` reads one -- BaseOffset/Offset in a 2007-style MeetingTimeZone, Period Bias
in an inline TimeZoneDefinition). Both entry points document themselves as never raising
(``rules_from_serializable_time_zone``: "Never raises: anything unreadable is None";
``ews/timezones.py``'s module docstring: "Parsing is permissive and never raises") but contain a
bare ``int()``/``float()`` call with no guard:

(a) ``_serializable_transition`` (:251-ish) checks ``order.isdigit()`` (true for an all-digit
    string of any length) and then calls bare ``int(order)`` -- CPython's integer-string
    conversion limit (the CVE-2020-10735 guard, ~4300 digits) raises ``ValueError`` for an
    oversized ``DayOrder``, uncaught by this function or its only caller
    (``rules_from_serializable_time_zone``, which wraps only its own ``Bias`` parse in try/except).

(b) ``duration_minutes`` computes ``int(float(match["seconds"]) // 60)`` on an unbounded
    ``\\d+`` regex group with no guard: a long enough digit run makes ``float()`` overflow to
    ``inf``, ``inf // 60`` becomes ``nan`` (an IEEE-754 ``fmod`` edge case), and ``int(nan)``
    raises ``ValueError`` -- again with no try/except around it.

Either escapes as an unhandled exception from deep inside EWS request processing: the EWS
transport (``ews/transport.py``) catches only ``AuthError`` / ``SoapParseError`` /
``OperationNotSupportedError`` / ``ImpersonationDeniedError``, so this would reach the client as
an HTTP 500 on its own request (no traceback leak: aiohttp's default 500 page, no debug mode).

Secure behaviour asserted: both functions must honor their own "never raises" contracts for a
client-supplied digit string long enough to hit these limits -- degrading to ``None``/0 like
every other unreadable value, not propagating ValueError. Tiny, constant-time inputs; no sizing
concern.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from xml.etree.ElementTree import Element, fromstring

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from pyexchangeserver.content.calzone import CalendarZone, zone_for_rules
from pyexchangeserver.content.wintz import TimeZoneRules, TransitionRule
from pyexchangeserver.ews.soap import NS_M, build_request_envelope
from pyexchangeserver.ews.timezones import (
    duration_minutes,
    rules_from_serializable_time_zone,
    zone_from_definition,
    zone_from_meeting_timezone,
)
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

#: Past CPython's default int-string conversion limit (sys.int_info.default_max_str_digits, 4300).
_HUGE_DIGITS = "9" * 5000


def test_6a_serializable_time_zone_never_raises_on_an_oversized_day_order() -> None:
    element = fromstring(
        '<t:TimeZone xmlns:t="x"><t:Bias>480</t:Bias>'
        "<t:StandardTime><t:Bias>0</t:Bias><t:Time>02:00:00</t:Time>"
        f"<t:Month>11</t:Month><t:DayOrder>{_HUGE_DIGITS}</t:DayOrder>"
        "<t:DayOfWeek>Sunday</t:DayOfWeek></t:StandardTime>"
        "<t:DaylightTime><t:Bias>-60</t:Bias><t:Time>02:00:00</t:Time>"
        "<t:Month>3</t:Month><t:DayOrder>1</t:DayOrder>"
        "<t:DayOfWeek>Sunday</t:DayOfWeek></t:DaylightTime></t:TimeZone>"
    )
    # Must not raise ValueError: a GetUserAvailability request carrying this must degrade
    # gracefully (None, or usable rules), per the function's own "never raises" docstring.
    rules_from_serializable_time_zone(element)


def test_6b_duration_minutes_never_raises_on_an_overflowing_seconds_component() -> None:
    # Must not raise ValueError/OverflowError: duration_minutes documents itself as returning
    # None for anything that does not parse, never propagating an exception.
    result = duration_minutes(f"PT{_HUGE_DIGITS}S")
    assert result is None or isinstance(result, int)


# --------------------------------------------------------------------------- #
# The fix reaches the whole family: the same absurd number met anywhere a client states a zone.
# --------------------------------------------------------------------------- #

#: A plain int() for Python, but more than the 32 bits a zone's blob holds each offset in.
_PAST_32_BITS = "9" * 12


def _zone_fields(
    *, std_bias: str = "0", daylight_bias: str = "-60", month: str = "11", order: str = "1"
) -> str:
    """The members of a Pacific-style ``t:TimeZone`` (Bias 480; to standard time on the first Sunday
    of ``month`` and to daylight time on the second Sunday of March); the arguments are the values
    the tests spoil."""
    return (
        "<t:Bias>480</t:Bias>"
        f"<t:StandardTime><t:Bias>{std_bias}</t:Bias><t:Time>02:00:00</t:Time>"
        f"<t:Month>{month}</t:Month><t:DayOrder>{order}</t:DayOrder>"
        "<t:DayOfWeek>Sunday</t:DayOfWeek></t:StandardTime>"
        f"<t:DaylightTime><t:Bias>{daylight_bias}</t:Bias><t:Time>02:00:00</t:Time>"
        "<t:Month>3</t:Month><t:DayOrder>2</t:DayOrder>"
        "<t:DayOfWeek>Sunday</t:DayOfWeek></t:DaylightTime>"
    )


def _serializable(**spoiled: str) -> Element:
    return fromstring(f'<t:TimeZone xmlns:t="x">{_zone_fields(**spoiled)}</t:TimeZone>')


_SPOILED_TRANSITIONS = [
    pytest.param({"order": _HUGE_DIGITS}, id="day-order-past-int-limit"),
    pytest.param({"month": _HUGE_DIGITS}, id="month-past-int-limit"),
    pytest.param({"month": "\u00b2"}, id="month-superscript-two"),
    pytest.param({"order": "\u00b2"}, id="day-order-superscript-two"),
    pytest.param({"std_bias": _PAST_32_BITS}, id="standard-bias-past-32-bits"),
    pytest.param({"std_bias": _HUGE_DIGITS}, id="standard-bias-past-int-limit"),
    pytest.param({"daylight_bias": f"-{_PAST_32_BITS}"}, id="daylight-bias-past-32-bits"),
]


@pytest.mark.parametrize(
    ("text", "minutes"),
    [("PT8H", 480), ("-PT8H", -480), ("P1DT1H", 1500), ("PT90S", 1), ("PT0.5S", 0), ("P0D", 0)],
)
def test_6c_an_ordinary_duration_is_read_as_before(text: str, minutes: int) -> None:
    assert duration_minutes(text) == minutes


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f"PT{_HUGE_DIGITS}S", id="seconds-past-float-range"),
        pytest.param(f"PT{'9' * 400}.5S", id="seconds-400-digits"),
        pytest.param(f"P{_HUGE_DIGITS}D", id="days-past-int-limit"),
        pytest.param(f"PT{_HUGE_DIGITS}H", id="hours-past-int-limit"),
        pytest.param(f"-PT{_HUGE_DIGITS}M", id="minutes-past-int-limit"),
    ],
)
def test_6c_an_absurd_duration_does_not_parse(text: str) -> None:
    assert duration_minutes(text) is None


def test_6d_an_ordinary_serializable_time_zone_is_read_as_before() -> None:
    assert rules_from_serializable_time_zone(_serializable()) == TimeZoneRules(
        480, 0, -60, TransitionRule(11, 0, 1, 2, 0), TransitionRule(3, 0, 2, 2, 0)
    )


@pytest.mark.parametrize("spoiled", _SPOILED_TRANSITIONS)
def test_6d_an_unreadable_transition_reads_as_no_transition(spoiled: dict[str, str]) -> None:
    """As a non-numeric one already did: the zone is fixed at its Bias -- and it can be built."""
    rules = rules_from_serializable_time_zone(_serializable(**spoiled))
    assert rules is not None and rules.bias == 480 and not rules.has_dst
    assert zone_for_rules(rules) is not None


@pytest.mark.parametrize(("bias", "readable"), [("1440", True), ("-1440", True), ("1441", False)])
def test_6d_a_transition_bias_is_read_up_to_a_day(bias: str, readable: bool) -> None:
    rules = rules_from_serializable_time_zone(_serializable(std_bias=bias))
    assert rules is not None and rules.has_dst is readable


def _meeting_time_zone(offset: str) -> Element:
    return fromstring(
        '<t:MeetingTimeZone xmlns:t="x" TimeZoneName="Nowhere Standard Time">'
        f"<t:BaseOffset>{offset}</t:BaseOffset></t:MeetingTimeZone>"
    )


def _time_zone_definition(offset: str) -> Element:
    return fromstring(
        '<t:StartTimeZone xmlns:t="x" Id="Nowhere Standard Time">'
        f'<t:Periods><t:Period Bias="{offset}" Name="Standard" Id="std"/></t:Periods>'
        '<t:Transitions><t:Transition><t:To Kind="Period">std</t:To></t:Transition></t:Transitions>'
        "</t:StartTimeZone>"
    )


#: The two EWS shapes that state a zone's offset as an xs:duration, each with its reader.
_OFFSET_ZONES = [
    pytest.param(_meeting_time_zone, zone_from_meeting_timezone, id="meeting-time-zone"),
    pytest.param(_time_zone_definition, zone_from_definition, id="time-zone-definition"),
]


@pytest.mark.parametrize(("build", "read"), _OFFSET_ZONES)
def test_6e_an_ordinary_zone_offset_is_read_as_before(
    build: Callable[[str], Element], read: Callable[[Element, int], CalendarZone | None]
) -> None:
    zone = read(build("PT8H"), 2026)
    assert zone is not None and zone.rules_known and zone.rules.bias == 480


@pytest.mark.parametrize(("build", "read"), _OFFSET_ZONES)
@pytest.mark.parametrize(
    "offset",
    [
        pytest.param(f"PT{_HUGE_DIGITS}S", id="seconds-past-float-range"),
        pytest.param(f"P{_HUGE_DIGITS}D", id="days-past-int-limit"),
        pytest.param(f"P{_PAST_32_BITS}D", id="days-past-32-bits"),
        pytest.param(f"-PT{_PAST_32_BITS}H", id="hours-past-32-bits"),
        pytest.param("PT24H1M", id="a-minute-over-a-day"),
    ],
)
def test_6e_an_absurd_zone_offset_leaves_a_zone_known_by_its_name_only(
    build: Callable[[str], Element],
    read: Callable[[Element, int], CalendarZone | None],
    offset: str,
) -> None:
    zone = read(build(offset), 2026)
    assert zone is not None and zone.name == "Nowhere Standard Time" and not zone.rules_known


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[TestClient]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "mallory@example.com", "pw")  # whoever sends the odd time zone
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield client
    finally:
        await client.close()
        engine.dispose()


@pytest.mark.parametrize(
    "spoiled", [pytest.param({}, id="ordinary-control"), *_SPOILED_TRANSITIONS]
)
async def test_6f_get_user_availability_answers_a_request_with_an_absurd_time_zone(
    ews: TestClient, spoiled: dict[str, str]
) -> None:
    """The caller gets the ordinary answer (the zone it sent is simply read as having no change),
    not the HTTP 500 of an exception out of the zone parser."""
    body = build_request_envelope(
        "<m:GetUserAvailabilityRequest>"
        f"<t:TimeZone>{_zone_fields(**spoiled)}</t:TimeZone>"
        "<m:MailboxDataArray><t:MailboxData><t:Email><t:Address>mallory@example.com</t:Address>"
        "</t:Email><t:AttendeeType>Required</t:AttendeeType></t:MailboxData></m:MailboxDataArray>"
        "<t:FreeBusyViewOptions><t:TimeWindow><t:StartTime>2026-08-01T00:00:00</t:StartTime>"
        "<t:EndTime>2026-08-02T00:00:00</t:EndTime></t:TimeWindow>"
        "<t:RequestedView>FreeBusy</t:RequestedView></t:FreeBusyViewOptions>"
        "</m:GetUserAvailabilityRequest>"
    )
    token = base64.b64encode(b"mallory@example.com:pw").decode("ascii")
    headers = {"Authorization": f"Basic {token}", "Content-Type": "text/xml"}
    response = await ews.post(EWS_PATH, data=body.encode("utf-8"), headers=headers)
    assert response.status == 200
    code = fromstring(await response.text()).find(f".//{{{NS_M}}}ResponseCode")
    assert code is not None and code.text == "NoError"
