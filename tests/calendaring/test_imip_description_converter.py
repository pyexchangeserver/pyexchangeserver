"""one HTML -> text converter for the iMIP DESCRIPTION (and a MeetingResponse comment).

An earlier change made ``content/textconv.py`` THE converter for every body surface; the invite's
DESCRIPTION (``meetings.plain_text``, used for outbound requests / replies / cancels and by
``eas/commands/meetingresponse.py``) still ran a private regex tag stripper, so the same notes read
differently in an invite than in Mail or Calendar (no link targets, no list bullets, no paragraph
spacing, entities decoded after the tags were stripped). ``plain_text`` now converts a Type 2 body
with ``html_to_text``; Type 1 still passes through, RTF / MIME yield nothing.
"""

from __future__ import annotations

import pytest

from pyexchangeserver.content.imip import Party, build_vcalendar
from pyexchangeserver.content.textconv import html_to_text
from pyexchangeserver.eas.commands.meetingresponse import _response_comment
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.meetings import plain_text

SAMPLES = [
    "<p>Hi</p>",
    "<html><head><title>t</title><style>p{color:red}</style></head><body><p>Hello&nbsp;<b>team"
    "</b></p><div>Line&#33;<br>Next &lt;line&gt;</div></body></html>",
    "<p>Agenda &amp; goals</p><p>Q&amp;A</p>",
    '<p>Join: <a href="https://zoom.us/j/123">the call</a></p>',
    "<ul><li>one</li><li>two<ul><li>nested</li></ul></li></ul><ol><li>a</li><li>b</li></ol>",
    "<table><tr><td>When</td><td>Noon</td></tr><tr><td>Where</td><td>Room 7</td></tr></table>",
    "<script>alert(1)</script>visible<!-- gone --><style>x{}</style>",
    "5 < 6 and 7 > 3 &amp; more",
]


@pytest.mark.parametrize("markup", SAMPLES)
def test_an_html_description_is_what_the_shared_converter_writes(markup: str) -> None:
    assert plain_text(markup, 2) == html_to_text(markup).strip()


def test_a_link_target_is_printed_after_its_text_and_lists_are_bulleted() -> None:
    link = plain_text('<p>Join: <a href="https://zoom.us/j/123">the call</a></p>', 2)
    assert link == "Join: the call (https://zoom.us/j/123)"  # the join link survives as text
    # A link that already shows its address is not repeated.
    bare = plain_text('<a href="https://example.com/x">https://example.com/x</a>', 2)
    assert bare == "https://example.com/x"
    listing = plain_text("<ul><li>one</li><li>two</li></ul>", 2)
    assert listing == "• one\n• two"


def test_paragraphs_keep_their_blank_line_and_head_style_script_are_dropped() -> None:
    markup = (
        "<html><head><title>Subject</title><style>p{color:red}</style></head><body>"
        "<script>track()</script><p>One</p><p>Two</p></body></html>"
    )
    assert plain_text(markup, 2) == "One\n\nTwo"


def test_entities_decode_once_and_no_stray_markup_remains() -> None:
    # "&lt;b&gt;" is the TEXT <b>, not a tag; it must not be stripped as one afterwards.
    assert plain_text("<p>a &lt;b&gt; c &amp;amp; d</p>", 2) == "a <b> c &amp; d"
    assert plain_text("<p>nbsp&nbsp;here too</p>", 2) == "nbsp here too"


def test_plain_text_and_rtf_and_empty_behave_as_before() -> None:
    assert plain_text("a\r\nb\rc  \n\n\n\nd", 1) == "a\nb\nc\n\nd"  # CRLF, trailing space, blanks
    assert plain_text("kept", None) == "kept"
    assert plain_text("kept", 0) == "kept"
    assert plain_text("\\rtf1 junk", 3) == ""  # RTF
    assert plain_text("--MIME--", 4) == ""  # MIME
    assert plain_text("", 2) == ""
    assert plain_text("  <p> </p>  ", 2) == ""


def test_the_description_in_an_invite_is_the_converted_text() -> None:
    notes = plain_text(
        '<p>Agenda</p><p>Dial in: <a href="https://meet.example/abc">the room</a></p>'
        "<ul><li>budget</li><li>hiring</li></ul>",
        2,
    )
    ical = build_vcalendar(
        uid="u1",
        dtstamp="20261014T120000Z",
        dtstart="20261020T100000Z",
        dtend="20261020T110000Z",
        summary="Planning",
        organizer=Party(email="alice@example.com", name="Alice"),
        attendees=[Party(email="bob@example.com", name="Bob")],
        description=notes,
    )
    unfolded = ical.replace("\r\n ", "")
    assert (
        "DESCRIPTION:Agenda\\n\\nDial in: the room (https://meet.example/abc)\\n\\n"
        "• budget\\n• hiring\r\n"
    ) in unfolded


def test_a_meeting_response_comment_in_html_reads_like_the_other_surfaces() -> None:
    request = Element("MeetingResponse", "Request")
    send = request.add(Element("MeetingResponse", "SendResponse"))
    body = send.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="2"))
    body.add(
        Element(
            "AirSyncBase",
            "Data",
            text='<p>Running late</p><p>See <a href="https://x.example/m">the map</a></p>',
        )
    )
    assert _response_comment(request) == "Running late\n\nSee the map (https://x.example/m)"
