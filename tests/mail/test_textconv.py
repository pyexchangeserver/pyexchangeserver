"""The shared HTML <-> plain-text converter.

One implementation serves EAS mail and PIM bodies, EAS notes, EWS ``t:Body`` and the delivery-time
preview: plain text asked for as HTML is escaped and keeps its line breaks; HTML asked for as plain
text loses its head, style and script content, decodes entities and keeps line and paragraph
breaks and list bullets. (The surfaces that use it: ``test_body_conversion_surfaces.py``.)
"""

from __future__ import annotations

import pytest

from pyexchangeserver.content.textconv import html_to_text, text_to_html

# --- html_to_text ------------------------------------------------------------------------------


def test_head_style_script_and_title_text_is_dropped() -> None:
    markup = (
        "<html><head><title>Ignored title</title><style>p{color:red}</style>"
        "<script>var x = '<b>';</script></head>"
        "<body><p>Hello</p><style>.late{}</style><script>alert(1)</script><p>World</p></body></html>"
    )
    assert html_to_text(markup) == "Hello\n\nWorld"


def test_entities_are_decoded_and_nbsp_becomes_a_space() -> None:
    assert html_to_text("<p>Tom &amp; Jerry &lt;3 caf&eacute;&nbsp;visit &#8364;5</p>") == (
        "Tom & Jerry <3 café visit €5"
    )


def test_line_and_paragraph_breaks_are_kept() -> None:
    markup = "<p>Agenda:<br>1. Budget<br>2. Plan</p><p>Next</p><div>one</div><div>two</div>"
    assert html_to_text(markup) == "Agenda:\n1. Budget\n2. Plan\n\nNext\n\none\ntwo"


def test_source_whitespace_is_collapsed_but_pre_is_kept() -> None:
    assert html_to_text("<p>a\n   b \t c</p>") == "a b c"
    assert html_to_text("<pre>  keep\n   this</pre><p>after</p>") == "  keep\n   this\n\nafter"


def test_lists_get_bullets_and_numbers() -> None:
    markup = (
        "<ul><li>one</li><li>two<ul><li>nested</li></ul></li></ul><ol><li>a</li><li>b</li></ol>"
    )
    assert html_to_text(markup) == "• one\n• two\n  • nested\n1. a\n2. b"


def test_table_cells_on_one_row_are_tab_separated() -> None:
    markup = (
        "<table><tr><td>Name</td><td></td><td>Tom</td></tr><tr><td>Age</td><td>3</td></tr></table>"
    )
    assert html_to_text(markup) == "Name\tTom\nAge\t3"


def test_a_link_whose_text_is_not_its_address_is_followed_by_the_address() -> None:
    markup = (
        '<p><a href="https://meet.example/j?x=1">Join</a> or '
        '<a href="https://x.example/a">https://x.example/a</a> or '
        '<a href="mailto:bob@example.com">bob@example.com</a> or '
        '<a href="javascript:void(0)">menu</a></p>'
    )
    assert html_to_text(markup) == (
        "Join (https://meet.example/j?x=1) or https://x.example/a or bob@example.com or menu"
    )
    assert html_to_text(markup, links=False).startswith("Join or https://x.example/a")


def test_zero_width_padding_and_comments_do_not_show() -> None:
    markup = "<!--[if mso]><p>outlook only</p><![endif]--><div>‌ ‌ Hi</div>"
    assert html_to_text(markup).strip() == "Hi"  # padding nbsp stay spaces: only invisibles go


def test_malformed_and_empty_input_never_raises() -> None:
    assert html_to_text("") == ""
    assert html_to_text("<p>unclosed <b>bold <div>tags") == "unclosed bold\ntags"
    assert html_to_text("<<<>>> & < > </") != ""
    assert html_to_text("<script>never closed text") == ""


def test_limit_stops_reading_a_large_document_early() -> None:
    markup = (
        "<html><body>"
        + "<p>The quick brown fox jumps over the lazy dog.</p>\n" * 20000
        + "</body></html>"
    )
    full = html_to_text(markup)
    early = html_to_text(markup, limit=500)
    assert full.startswith(early[:500]) and 500 <= len(early) < len(full) // 4
    assert html_to_text("<p>short</p>", limit=500) == "short"


def test_a_stray_less_than_is_text_not_a_tag() -> None:
    assert html_to_text("a < b, c <3 d, e <> f, <1>") == "a < b, c <3 d, e <> f, <1>"
    assert html_to_text("<" * 5000) == "<" * 5000


def test_plain_text_without_markup_passes_through() -> None:
    assert html_to_text("just text, 3 < 4") == "just text, 3 < 4"


# --- text_to_html ------------------------------------------------------------------------------


def test_text_is_escaped_and_keeps_its_line_breaks() -> None:
    html = text_to_html('Hi Bob,\r\n\r\nSee <http://x.example/a?b=1&c=2> and a < b "now".\r\n')
    assert html.startswith("<html><body>") and html.endswith("</body></html>")
    assert "&lt;http://x.example/a?b=1&amp;c=2&gt;" in html
    assert html.count("<br>") == 3
    assert "<http" not in html and "a &lt; b" in html


def test_indentation_survives_as_non_breaking_spaces() -> None:
    html = text_to_html("a\n  indented\n\ttab\nx  y")
    assert "&nbsp;&nbsp;indented" in html
    assert "&nbsp;&nbsp;&nbsp;&nbsp;tab" in html
    assert "x &nbsp;y" in html


@pytest.mark.parametrize(
    "text",
    [
        "one line",
        "two\nlines",
        "para one\n\npara two",
        "  indented first\n    deeper\nback",
        "a < b && c > d",
        "café 中文",
        "> quoted\n> text",
    ],
)
def test_plain_text_round_trips_through_html(text: str) -> None:
    assert html_to_text(text_to_html(text)) == text
