"""How much of a calendar part is read while a message is being delivered.

Anybody can mail a calendar part, and it is read before the sender gets an answer. The work was not
in proportion to its size: a time zone of the invitation was worked out again for every date that
named it, and a line of many parameters was copied once for each. Both are read once now, and what
one part may hold has limits no calendar program comes near. Past them the message is ordinary mail.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from pyexchangeserver.content import imip
from pyexchangeserver.content.headerguard import DEFAULT_POLICY, parse_bytes
from pyexchangeserver.content.imip import (
    _content_line,
    calendar_parts,
    extract_meeting_request,
    parse_vcalendar,
    scheduling_method,
)
from scenarios.devices import World, start_world

CAROL = "carol@remote.example"
ZONE = [
    "BEGIN:VTIMEZONE",
    "TZID:House time",
    "BEGIN:STANDARD",
    "DTSTART:20001029T020000",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0000",
    "RRULE:FREQ=YEARLY;BYDAY=-1SU;BYMONTH=10",
    "END:STANDARD",
    "BEGIN:DAYLIGHT",
    "DTSTART:20000326T010000",
    "TZOFFSETFROM:+0000",
    "TZOFFSETTO:+0100",
    "RRULE:FREQ=YEARLY;BYDAY=-1SU;BYMONTH=3",
    "END:DAYLIGHT",
    "END:VTIMEZONE",
]


def _event(*lines: str, guests: int = 1) -> list[str]:
    return [
        "BEGIN:VEVENT",
        "UID:club-1@remote.example",
        "DTSTAMP:20260701T090000Z",
        *lines,
        "SUMMARY:Club",
        f"ORGANIZER:mailto:{CAROL}",
        "ATTENDEE;RSVP=TRUE:mailto:user-a@example.org",
        *(f"ATTENDEE;RSVP=TRUE:mailto:guest-{n}@remote.example" for n in range(1, guests)),
        "END:VEVENT",
    ]


def _calendar(*blocks: list[str]) -> str:
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "METHOD:REQUEST"]
    for block in blocks:
        lines += block
    return "\r\n".join([*lines, "END:VCALENDAR", ""])


def _daily(*deleted: str, guests: int = 1) -> list[str]:
    exdates = [f"EXDATE;TZID=House time:{day}T100000" for day in deleted]
    return _event(
        "DTSTART;TZID=House time:20260701T100000",
        "DTEND;TZID=House time:20260701T110000",
        "RRULE:FREQ=DAILY",
        *exdates,
        guests=guests,
    )


def test_a_time_zone_is_worked_out_once_for_all_the_dates_of_an_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = []
    read = imip._rules_from_vtimezone
    monkeypatch.setattr(
        imip, "_rules_from_vtimezone", lambda *args: asked.append(args) or read(*args)
    )
    days = [f"202607{day:02d}" for day in range(2, 30)]
    parsed = parse_vcalendar(_calendar(ZONE, _daily(*days)))
    assert set(json.loads(parsed["exceptions"])) == {f"{day}T090000Z" for day in days}
    assert len(asked) == 2  # is it a zone that can be read at all; what is it in July 2026


def test_a_block_that_names_no_zone_is_not_taken_for_part_of_the_next() -> None:
    nameless = [line for line in ZONE if not line.startswith("TZID")]
    other = [line.replace("+0100", "+0500") for line in nameless]
    parsed = parse_vcalendar(_calendar(other, ZONE, _daily()))
    assert parsed["dtstart"] == "20260701T090000Z"


@pytest.mark.parametrize(
    ("line", "read"),
    [
        ('X;A="1;2:3";B=4:v;w:x', ("X", {"A": "1;2:3", "B": "4"}, "v;w:x")),
        ('X;A="open;B=2:v', ("X", {"A": "open;B=2:v"}, "")),
        ("X;;A=1;:v", ("X", {"A": "1"}, "v")),
        (";" * 20 + "A=1:v", ("", {"A": "1"}, "v")),
    ],
)
def test_a_line_is_cut_outside_quotes_only(
    line: str, read: tuple[str, dict[str, str], str]
) -> None:
    assert _content_line(line) == read


def test_a_large_invitation_is_read_whole() -> None:
    """Larger than calendar programs make them: years of a daily meeting of a whole company."""
    deleted = [f"2026{month:02d}{day:02d}" for month in range(8, 13) for day in range(1, 29)]
    changed = [
        _event(
            f"RECURRENCE-ID;TZID=House time:202607{day:02d}T100000",
            f"DTSTART;TZID=House time:202607{day:02d}T140000",
            f"DTEND;TZID=House time:202607{day:02d}T150000",
            guests=50,
        )
        for day in range(2, 30)
    ]
    parsed = parse_vcalendar(_calendar(ZONE, _daily(*deleted, guests=400), *changed))
    exceptions = json.loads(parsed["exceptions"])
    assert len(exceptions) == len(deleted) + len(changed)
    assert exceptions["20260702T090000Z"]["StartTime"] == "20260702T130000Z"
    assert len(json.loads(parsed["attendees"])) == 400


#: Each limit made small, and a calendar that is just past it.
PAST: dict[str, tuple[str, int, str]] = {
    "events": ("MAX_EVENTS", 1, _calendar(ZONE, _daily(), _daily())),
    "observances of its zones": ("MAX_OBSERVANCES", 1, _calendar(ZONE, _daily())),
    "deleted days": ("MAX_EXDATES", 2, _calendar(ZONE, _daily("20260702", "20260703", "20260704"))),
    "guests": ("MAX_ATTENDEES", 2, _calendar(ZONE, _daily(guests=3))),
}


@pytest.mark.parametrize("what", list(PAST))
async def test_a_part_past_a_limit_leaves_an_ordinary_mail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, what: str
) -> None:
    limit, most, vcalendar = PAST[what]
    async with start_world(tmp_path / "server") as world:
        await _delivered(world, vcalendar)
        assert [item.subject for item in await world.mac.items("calendar")] == ["Club"]
    monkeypatch.setattr(imip, limit, most)
    async with start_world(tmp_path / "again") as world:
        with caplog.at_level(logging.WARNING):
            await _delivered(world, vcalendar)
        assert await world.mac.items("calendar") == []
        (mail,) = (await world.iphone.sync("Inbox")).added
        assert (mail.subject, mail.get("MessageClass")) == ("Club", "IPM.Note")
    assert any("past the limits" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize(
    ("header", "inside", "method"),
    [
        pytest.param("", "", "", id="an export"),
        pytest.param("", "METHOD:REQUEST\r\n", "REQUEST", id="an invitation"),
        pytest.param("; method=CANCEL", "", "CANCEL", id="named by its header"),
    ],
)
def test_a_part_past_a_limit_is_scheduling_traffic_when_it_says_so(
    monkeypatch: pytest.MonkeyPatch, header: str, inside: str, method: str
) -> None:
    """Scheduling traffic gets no automatic reply (``test_oof.py``). A whole calendar that somebody
    mails as a file is none, however many events it holds."""
    vcalendar = _calendar(_daily(), _daily()).replace("METHOD:REQUEST\r\n", inside)
    raw = f"MIME-Version: 1.0\r\nContent-Type: text/calendar{header}\r\n\r\n{vcalendar}".encode()
    assert scheduling_method(raw) == method
    monkeypatch.setattr(imip, "MAX_EVENTS", 1)
    assert scheduling_method(raw) == method
    assert extract_meeting_request(raw) is None


async def _delivered(world: World, vcalendar: str) -> None:
    world.deliver_ical(vcalendar, subject="Club", sender=CAROL)


def test_the_first_calendar_parts_of_a_message_are_looked_at(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(imip, "MAX_CALENDAR_PARTS", 2)
    part = (
        "--b\r\nContent-Type: text/calendar\r\n\r\nBEGIN:VCALENDAR\r\nX-N:{}\r\nEND:VCALENDAR\r\n"
    )
    raw = 'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="b"\r\n\r\n'
    raw += "".join(part.format(n) for n in range(5)) + "--b--\r\n"
    texts = [text for text, _method in calendar_parts(parse_bytes(raw.encode(), DEFAULT_POLICY))]
    assert ["X-N:0" in texts[0], "X-N:1" in texts[1], len(texts)] == [True, True, 2]
