"""Content that comes from outside is read in time linear in its size.

Five readers did work that grew with the square of the input, with the GIL held, so one message
from anyone stalled every protocol of the process: the subject-marker pattern behind
``thread_topic`` (eas-send-1), the stdlib ``punycode`` text codec named as a body charset
(content-mime-1), the HTML rewrite of ``GetItem`` that copied the whole document once per edit
(content-mime-2), the webmail linkifier's unanchored address alternative (lens-injection-2), and
one time-zone blob built for every VEVENT of an invitation (content-calendar-1).

Each test sends an input that took seconds before the fix and asserts a generous bound (a few
seconds), so a slow machine does not fail it and a quadratic reader still does.
"""

from __future__ import annotations

import base64
import time
from email import message_from_bytes, policy

from pyexchangeserver.content.conversation import thread_topic
from pyexchangeserver.content.htmlbody import transform_html
from pyexchangeserver.content.imip import parse_vcalendar
from pyexchangeserver.content.mime import part_text
from pyexchangeserver.content.reading import MessageReading
from pyexchangeserver.web.apps.mail.sanitize import plain_to_html

LIMIT_SECONDS = 2.0


def _took(work) -> float:
    started = time.perf_counter()
    work()
    return time.perf_counter() - started


def test_a_subject_of_a_marker_and_blanks_without_a_colon_is_read_in_linear_time() -> None:
    subject = "re" + " " * 30_000 + "x"
    assert _took(lambda: thread_topic(subject)) < LIMIT_SECONDS
    assert thread_topic("Re[2]: Fwd : AW:  Lunch") == "Lunch"
    assert thread_topic(subject) == subject


def test_a_body_in_the_punycode_charset_is_not_decoded_with_that_codec() -> None:
    body = base64.b64encode(b"-" + b"zz" * 200_000)
    raw = (
        b"From: a@example.net\r\nTo: b@example.com\r\nSubject: x\r\n"
        b"Content-Type: text/plain; charset=punycode\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + body + b"\r\n"
    )
    assert _took(lambda: MessageReading.of(raw)) < LIMIT_SECONDS
    part = message_from_bytes(raw, policy=policy.default)
    assert _took(lambda: part_text(part)) < LIMIT_SECONDS
    assert part_text(part)  # the bytes read as a charset that is not known: not empty


def test_the_html_rewrite_of_a_body_with_many_tags_is_linear() -> None:
    metas = '<meta charset="x">' * 40_000
    anchors = '<a href="http://example.net/">l</a>' * 30_000
    assert _took(lambda: transform_html(metas, convert_to_utf8=True)) < LIMIT_SECONDS
    assert _took(lambda: transform_html(anchors, blank_targets=True)) < LIMIT_SECONDS
    out = transform_html('<head><meta charset="x"></head><a href="u">l</a>', convert_to_utf8=True)
    assert out.count("charset") == 1 and "utf-8" in out.lower()
    assert 'target="_blank"' in transform_html('<a href="u">l</a>', blank_targets=True)


def test_the_linkifier_reads_a_long_line_without_an_at_sign_in_linear_time() -> None:
    line = "a" * 60_000
    assert _took(lambda: plain_to_html(line)) < LIMIT_SECONDS
    assert 'href="mailto:ada@example.net"' in plain_to_html("write ada@example.net now")
    assert 'href="https://example.net/x"' in plain_to_html("see https://example.net/x.")


def test_an_invitation_of_many_events_builds_one_time_zone_blob() -> None:
    zones = [
        "Europe/Paris",
        "Europe/Berlin",
        "Europe/Rome",
        "Europe/Madrid",
        "America/Chicago",
        "America/Denver",
        "Asia/Tokyo",
        "Australia/Sydney",
    ]
    events = []
    for year in range(2040, 2100):
        for zone in zones:
            events.append(
                "BEGIN:VEVENT\r\nUID:u@example.net\r\n"
                f"DTSTART;TZID={zone}:{year}0601T100000\r\n"
                f"DTEND;TZID={zone}:{year}0601T110000\r\nSUMMARY:x\r\nEND:VEVENT\r\n"
            )
    text = "BEGIN:VCALENDAR\r\nMETHOD:REQUEST\r\n" + "".join(events) + "END:VCALENDAR\r\n"
    result: dict[str, str] = {}
    assert _took(lambda: result.update(parse_vcalendar(text))) < LIMIT_SECONDS
    assert result["tzid"] == "Europe/Paris" and result["timezone"]
