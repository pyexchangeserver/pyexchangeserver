"""The linear HTML join returns what the quadratic one returned, for any text.

``content/mime.py`` joins a message's ``text/html`` parts with ``_join_html`` -> ``_body_inner``.
The fix for the freeze (``test_content_html_join_redos.py``) replaced the regexes that restarted
an unbounded scan at every ``<head`` / ``<body`` (``<body\\b[^>]*>``, ``<head\\b.*?</head\\s*>``,
...) by one pass that finds where a tag starts and then where it ends. That is only a fix if no
text reads differently, so this file keeps a frozen copy of the three regexes and two functions as
they were (``d695fcd``) and asserts the new ones give the same string:

* explicit cases, with the expected string written out (the Apple Mail ``mixed(html, pdf, html)``
  shape, documents with and without ``<body>``, a missing ``</head>``, ``</html >``, ...);
* every sequence of up to five tag pieces (a sweep, not a sample);
* random texts built from the pieces that matter (tags in any case, torn tags, Unicode spaces and
  word characters for ``\\s`` and ``\\b``), singly and as the lists of parts ``_join_html`` gets.

The frozen copy is quadratic on hostile text, so nothing here feeds it a long string.
"""

from __future__ import annotations

import itertools
import re

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from pyexchangeserver.content.mime import _body_inner, _join_html

# --------------------------------------------------------------------------- #
# The oracle: content/mime.py at d695fcd, unchanged
# --------------------------------------------------------------------------- #

_OLD_BODY_OPEN = re.compile(r"<body\b[^>]*>", re.IGNORECASE)
_OLD_BODY_CLOSE = re.compile(r"</body\s*>", re.IGNORECASE)
_OLD_DOCUMENT_FRAME = re.compile(
    r"<!doctype[^>]*>|</?html\b[^>]*>|<head\b.*?</head\s*>|<meta\b[^>]*>", re.IGNORECASE | re.DOTALL
)


def _old_body_inner(document: str) -> str:
    opened = _OLD_BODY_OPEN.search(document)
    if opened is None:
        return _OLD_DOCUMENT_FRAME.sub("", document)
    closes = list(_OLD_BODY_CLOSE.finditer(document, opened.end()))
    return document[opened.end() : closes[-1].start() if closes else len(document)]


def _old_join_html(chunks: list[str]) -> str | None:
    if not chunks:
        return None
    first = chunks[0]
    if len(chunks) == 1:
        return first
    rest = "".join(_old_body_inner(chunk) for chunk in chunks[1:])
    closes = list(_OLD_BODY_CLOSE.finditer(first))
    if closes:
        return first[: closes[-1].start()] + rest + first[closes[-1].start() :]
    return first + rest


# --------------------------------------------------------------------------- #
# Explicit cases (each: the text, and what `_body_inner` makes of it)
# --------------------------------------------------------------------------- #

EM_SPACE = "\N{EM SPACE}"  # white space to ``\s``, outside ASCII
E_ACUTE = "\N{LATIN SMALL LETTER E WITH ACUTE}"  # a word character to ``\b``, outside ASCII

FULL_DOCUMENT = (
    '<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset=utf-8>\n<title>t</title>\n</head>\n'
    "<body class=x>\n<p>hi</p>\n</body>\n</html>\n"
)

BODY_INNER_CASES = [
    pytest.param("", "", id="empty"),
    pytest.param("just words", "just words", id="no-tags"),
    pytest.param("<p>hi</p>", "<p>hi</p>", id="fragment-no-frame"),
    pytest.param(FULL_DOCUMENT, "\n<p>hi</p>\n", id="full-document"),
    pytest.param("<BODY class=x>a</BODY >b</body>c", "a</BODY >b", id="upper-case-last-close-wins"),
    pytest.param("<body\nbgcolor=white\n>hi</body>", "hi", id="newlines-in-the-open-tag"),
    pytest.param("<body class=x<p>hi</p>", "hi</p>", id="open-tag-ends-at-the-first-gt"),
    pytest.param("<body class=x", "<body class=x", id="body-with-no-gt-is-no-body"),
    pytest.param("<html><body class=x<head", "<body class=x<head", id="no-gt-then-frame-is-cut"),
    pytest.param("<bodyx><body>hi</body>", "hi", id="word-continues-after-body"),
    pytest.param("<body <meta>x</body>", "x", id="frame-tag-inside-the-open-tag"),
    pytest.param(f"<body>x</body{EM_SPACE}>y", "x", id="unicode-space-in-the-close-tag"),
    pytest.param("<body>a</body", "a</body", id="close-tag-without-gt"),
    pytest.param("</body><body>a", "a", id="close-before-open"),
    pytest.param("<html><head><title>t</title></head><p>hi</p></html>", "<p>hi</p>", id="no-body"),
    pytest.param(
        "<html><head><title>t</title><p>hi</p></html>",
        "<head><title>t</title><p>hi</p>",
        id="no-head-close",
    ),
    pytest.param("<head><meta charset=x><p>hi</p>", "<head><p>hi</p>", id="no-head-close-meta-cut"),
    pytest.param("<head>a<head>b</head>c", "c", id="head-runs-to-the-first-close"),
    pytest.param("<head></head>a<head></head>b", "ab", id="two-heads"),
    pytest.param('<head profile="x">\n<meta>\n</head\n>z', "z", id="head-close-with-newline"),
    pytest.param(f"<head>a</head{EM_SPACE}>z", "z", id="head-close-with-unicode-space"),
    pytest.param("<p>a</p></html >", "<p>a</p>", id="html-close-with-space"),
    pytest.param("<!DOCTYPE html>", "", id="doctype"),
    pytest.param("<!doctypehtml>x", "x", id="doctype-needs-no-word-break"),
    pytest.param("<meta charset=utf-8>", "", id="meta"),
    pytest.param("<htmlx>hi", "<htmlx>hi", id="html-word-continues"),
    pytest.param(f"<html{E_ACUTE}>hi", f"<html{E_ACUTE}>hi", id="html-then-a-letter"),
    pytest.param("<p>hi</p><head", "<p>hi</p><head", id="head-at-the-very-end"),
    pytest.param("<p>hi</p><meta", "<p>hi</p><meta", id="meta-at-the-very-end"),
    pytest.param("<meta <head <meta>x", "x", id="meta-reaches-the-first-gt"),
    pytest.param("<meta>a<head b<meta>x", "a<head bx", id="unclosed-head-between-metas"),
    pytest.param("<head " * 5 + "<meta>x", "<head " * 5 + "x", id="many-unclosed-heads"),
]


@pytest.mark.parametrize(("document", "expected"), BODY_INNER_CASES)
def test_body_inner_explicit_cases(document: str, expected: str) -> None:
    assert _body_inner(document) == expected
    assert _body_inner(document) == _old_body_inner(document)


APPLE_FIRST = (
    '<html><head><meta http-equiv="content-type" content="text/html; charset=us-ascii"></head>'
    '<body style="overflow-wrap: break-word;"><div>hello</div></body></html>'
)
APPLE_LAST = (
    '<html><head><meta http-equiv="content-type" content="text/html; charset=us-ascii"></head>'
    '<body style="overflow-wrap: break-word;"><div>bye</div></body></html>'
)

JOIN_HTML_CASES = [
    pytest.param([], None, id="no-chunks"),
    pytest.param(["<p>only</p>"], "<p>only</p>", id="one-chunk-is-returned-as-it-is"),
    pytest.param(
        [
            "<html><head><meta charset=utf-8></head><body><p>hello</p></body></html>",
            "<html><head><meta charset=utf-8></head><body><p>bye</p></body></html>",
        ],
        "<html><head><meta charset=utf-8></head><body><p>hello</p><p>bye</p></body></html>",
        id="apple-mixed-html-pdf-html",
    ),
    pytest.param(
        [APPLE_FIRST, APPLE_LAST, APPLE_LAST],
        APPLE_FIRST.replace("hello</div>", "hello</div><div>bye</div><div>bye</div>"),
        id="apple-three-chunks",
    ),
    pytest.param(["<p>a</p>", "<p>b</p>"], "<p>a</p><p>b</p>", id="no-body-anywhere"),
    pytest.param(
        ["<body>a</body>z</body>", "<body>b</body>"], "<body>a</body>zb</body>", id="last-close"
    ),
    pytest.param(["<body>a", "<body>b</body>"], "<body>ab", id="first-has-no-close"),
    pytest.param(
        ["<body>a</body>", "<html><head><title>t</title><p>b</p></html>"],
        "<body>a<head><title>t</title><p>b</p></body>",
        id="second-has-no-body-and-no-head-close",
    ),
    pytest.param(
        ["<body>a</body>", "<head" * 1000],
        "<body>a" + "<head" * 1000 + "</body>",
        id="hostile-second",
    ),
    pytest.param(["<body>a</body>", ""], "<body>a</body>", id="empty-second"),
    pytest.param(["", "<body>b</body>"], "b", id="empty-first"),
]


@pytest.mark.parametrize(("chunks", "expected"), JOIN_HTML_CASES)
def test_join_html_explicit_cases(chunks: list[str], expected: str | None) -> None:
    assert _join_html(chunks) == expected
    assert _join_html(chunks) == _old_join_html(chunks)


# --------------------------------------------------------------------------- #
# Every short sequence of tag pieces
# --------------------------------------------------------------------------- #

SWEPT_PIECES = ["<body", "</body", "<head", "</head", "<html", "</html", "<meta", "<!doctype"]
SWEPT_PIECES += [">", " ", "x", "\n"]


def test_body_inner_every_sequence_of_up_to_five_tag_pieces() -> None:
    """12 pieces, 0 to 5 in a row: 271 453 texts, every way these tags can open, tear and end."""
    for length in range(6):
        for pieces in itertools.product(SWEPT_PIECES, repeat=length):
            document = "".join(pieces)
            assert _body_inner(document) == _old_body_inner(document), document


def test_join_html_every_pair_of_parts_of_up_to_two_tag_pieces() -> None:
    """157 parts (0 to 2 of the 12 pieces), every one of them first and every one second."""
    parts = ["".join(p) for n in range(3) for p in itertools.product(SWEPT_PIECES, repeat=n)]
    for chunks in itertools.product(parts, repeat=2):
        assert _join_html(list(chunks)) == _old_join_html(list(chunks)), chunks


# --------------------------------------------------------------------------- #
# Random texts from the pieces that decide where a tag starts and ends
# --------------------------------------------------------------------------- #


def _in_cases(text: str) -> list[str]:
    """``text`` in lower, upper, title and aLtErNaTiNg case (``</body``, ``</BODY``, ...)."""
    alternating = "".join(c.upper() if i % 2 else c.lower() for i, c in enumerate(text))
    return sorted({text.lower(), text.upper(), text.title(), alternating})


#: Whole tags, well formed (put together they make documents the frame and body rules must read).
TAGS = [
    "<!DOCTYPE html>",
    "<html>",
    "</html>",
    "</html >",
    "<head>",
    "</head>",
    "<meta charset=utf-8>",
    "<title>t</title>",
    "<body>",
    '<body class="x">',
    "</body>",
    "</body >",
]
#: Where a tag starts, and the bare words: put together at random they are torn, run together and
#: cut short, in any case.
TAG_STARTS = ["<head", "</head", "<html", "</html", "<meta", "<!doctype", "<body", "</body"]
FRAGMENTS = ["<", ">", "/", "!", "</", "<!", "doctype", "head", "html", "meta", "body"]
#: White space to ``\s`` (it ends a close tag's name): the ASCII ones, then some Unicode ones.
SPACES = [" ", "\n", "\t", "\r", "\x0b", "\x0c", "\x1c", "\x85", "\N{NO-BREAK SPACE}"]
SPACES += ["\N{EM SPACE}", "\N{LINE SEPARATOR}", "\N{IDEOGRAPHIC SPACE}"]
#: Word characters to ``\b`` (a tag name goes on after them), and the Unicode letters that
#: case-fold with ASCII ones: the Kelvin sign with k, the long s with s, the dotted and dotless i.
WORD = ["x", "hi", "_", "7", "=", '"', "\N{LATIN SMALL LETTER E WITH ACUTE}"]
WORD += ["\N{LATIN SMALL LETTER SHARP S}", "\N{CJK UNIFIED IDEOGRAPH-65E5}"]
WORD += ["\N{ARABIC-INDIC DIGIT THREE}", "\N{KELVIN SIGN}", "\N{LATIN SMALL LETTER LONG S}"]
WORD += ["\N{LATIN CAPITAL LETTER I WITH DOT ABOVE}", "\N{LATIN SMALL LETTER DOTLESS I}"]


def _pieces() -> list[str]:
    """The pieces a random text is made of, weighted towards the tags: about four in five."""
    pieces = TAGS * 2 + SPACES + WORD
    for start in TAG_STARTS:
        pieces += _in_cases(start) * 2
    for fragment in FRAGMENTS:
        pieces += _in_cases(fragment)
    return pieces


#: Few pieces to choose from, so that a long run of them is likely: a head closed and another
#: opened, a body closed twice, a tag torn in the middle of a document.
STRUCTURE = ["<head>", "</head>", "<body>", "</body>", "<html>", "</html>", "<meta>", "<!doctype>"]
STRUCTURE += ["<head", "</head", "<body", "</body", ">", " ", "x", "\N{EM SPACE}"]

DOCUMENT = st.one_of(
    st.lists(st.sampled_from(STRUCTURE), max_size=16).map("".join),
    st.lists(st.sampled_from(_pieces()), max_size=30).map("".join),
)


@settings(max_examples=1500, deadline=None)
@given(DOCUMENT)
def test_body_inner_random_texts(document: str) -> None:
    assert _body_inner(document) == _old_body_inner(document)


@settings(max_examples=700, deadline=None)
@given(st.lists(DOCUMENT, max_size=4))
def test_join_html_random_lists_of_parts(chunks: list[str]) -> None:
    assert _join_html(chunks) == _old_join_html(chunks)
