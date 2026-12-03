"""Audit mail-read R1: the linear look at untrusted HTML before nh3 parses it.

html5ever is super-linear on unclosed nesting (95 KB of ``<i title=k>`` takes over a second) and
builds N*N/2 elements from ``<p><i title=k>`` repeated N times (18 KB in, 9 MB out). The guard
refuses such markup without parsing it; these tests pin what it refuses, what it must not refuse,
that it stays linear, and that its model of the parser does not fall behind the real one.
"""

from __future__ import annotations

import itertools
import random
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import nh3
import pytest

from pyexchangeserver.web.core import htmlguard
from pyexchangeserver.web.core.htmlguard import MAX_DEPTH, check, scan

from . import real_html

HOSTILE_CORPUS = sorted((Path(__file__).parent / "mail" / "fixtures" / "hostile").glob("*.html"))

# ---- what is refused ---------------------------------------------------------------------------

#: One repetition of each hostile shape (``k`` makes attributes differ, as an attacker would).
#: Every one is cheap to send and costs the sanitizer seconds or megabytes at 10-100 KB.
HOSTILE: dict[str, Callable[[int], str]] = {
    # the shapes the audit measured
    "deep div": lambda k: "<div>",
    "unclosed i with attributes": lambda k: f'<i title="{k}">',
    "misnested formatting": lambda k: "<b><i>",
    "p and i with attributes (N*N/2 elements)": lambda k: f'<p><i title="{k}">',
    "div and b with attributes (N*N/2 elements)": lambda k: f'<div><b title="{k}">x</div>',
    "nested tables": lambda k: "<table><tr><td>",
    "table without rows": lambda k: "<table><td>",
    "unclosed li": lambda k: "<ul><li>",
    "p in div": lambda k: "<div><p>",
    # end tags the parser ignores, so that a model crediting them would stay shallow
    "span, div and a stray </span>": lambda k: "<span><div></span>",
    "stray </tr> outside a table": lambda k: "<tr><ol><ol></tr>",
    "div and a </body>": lambda k: "<div></body>",
    "div and an </html>": lambda k: "<div></html><div>",
    "</form> leaves what is inside open": lambda k: "<form><span></form>",
    "div, table and a stray </div> in a cell": lambda k: "<div><table><tr><td></div>",
    "stray </br>": lambda k: "<div></br>",
    "stray end tag with a non-ASCII look-alike": lambda k: "<div></\u017fpan>",
    "stray </dt> after a form": lambda k: "<dl><dd></dt>",
    # markup the tokenizer does not read as tags
    "closer in a comment": lambda k: "<div><!-- </div> -->",
    "closer in a script": lambda k: "<div><script>x</div></script>",
    "closer in a style": lambda k: "<div><style></div></style>",
    "closer in a textarea": lambda k: "<div><textarea></div></textarea>",
    "closer in a title": lambda k: "<div><title></div></title>",
    "closer in a noscript": lambda k: "<div><noscript></div></noscript>",
    "closer in a bogus comment": lambda k: "<div><!bogus </div> >",
    "closer in a processing instruction": lambda k: "<div><? </div> >",
    "closer in an attribute value": lambda k: '<div title="a></div>">',
    "slash does not close a div": lambda k: "<div/>",
    # scope boundaries and implied elements
    "div in a caption": lambda k: "<table><caption><div></table><object><div>",
    "object": lambda k: "<object><div>",
    "marquee": lambda k: "<marquee><div>",
    "headings": lambda k: "<h1><div>",
    "options": lambda k: "<option><div>",
    "ruby": lambda k: "<ruby><rt><div>",
    "formatting opened again after a button": lambda k: "<s><button>",
    "nobr with attributes": lambda k: f'<nobr title="{k}"><div>',
    "a around a div": lambda k: f'<a href="http://x.example/{k}"><div>',
    "font and p": lambda k: f'<font color="{k}"><p>',
    "td and b": lambda k: f'<td><b title="{k}">',
    "dl": lambda k: "<dl><dd>",
    "center and pre": lambda k: "<center><pre>",
    "em in li": lambda k: f'<li><em title="{k}">',
    "tt in pre": lambda k: f'<pre><tt title="{k}"></pre>',
}


@pytest.mark.parametrize("name", list(HOSTILE))
def test_a_hostile_shape_is_refused_long_before_the_end_of_the_document(name: str) -> None:
    unit = HOSTILE[name]
    markup = "".join(unit(k) for k in range(3000))
    shape = scan(markup)
    assert not shape.ok, f"{name}: {len(markup):,} characters accepted"
    # it stops at the budget, not at the end: the cost does not grow with what the attacker sends
    assert shape.tags < 4000, (name, shape)
    assert check(markup).ok is False


@pytest.mark.parametrize("name", list(HOSTILE))
def test_a_small_amount_of_a_hostile_shape_is_not_refused(name: str) -> None:
    markup = "".join(HOSTILE[name](k) for k in range(60))
    assert scan(markup).ok, name


def test_a_document_with_few_tags_is_not_read_at_all() -> None:
    """Every element starts with a ``<``, so MAX_DEPTH of them cannot nest deeper than MAX_DEPTH."""
    markup = "<div>" * MAX_DEPTH
    shape = check(markup)
    assert shape.ok and shape.work == 0, "not scanned"
    assert not check(markup + "<div>").ok, "one more and it is"


def test_the_reasons_name_the_budget_that_broke(monkeypatch: pytest.MonkeyPatch) -> None:
    assert scan("<div>" * 600).reason == "depth"
    assert scan("<svg>" + "<g>" * 700).reason == "unsupported"
    monkeypatch.setattr(htmlguard, "MAX_TAGS", 200)
    assert scan("<b>x</b>" * 150).reason == "tags"
    monkeypatch.setattr(htmlguard, "MAX_WORK", 3000)
    # not deep, but every tag costs the sanitizer a walk down 50 levels
    assert scan("<div>" * 50 + "<br>" * 100).reason == "work"


def test_formatting_elements_opened_again_have_their_own_budget() -> None:
    """``<p><b>x</p>`` leaves the b listed; each later start tag opens a copy of it. With a
    hundred different ones listed, every paragraph costs a hundred elements."""
    listed = "".join(f'<p><i title="{k}">x</p>' for k in range(120))
    markup = listed + "<p>x</p>" * 20000
    shape = scan(markup)
    assert not shape.ok and shape.reason in ("work", "depth"), shape


# ---- what is not refused -----------------------------------------------------------------------


@pytest.mark.parametrize("name", list(real_html.REAL_WORLD))
def test_real_world_markup_is_not_refused(name: str) -> None:
    markup = real_html.REAL_WORLD[name]()
    assert markup.count("<") > MAX_DEPTH, "big enough that the guard has to read it"
    shape = scan(markup)
    assert shape.ok, (name, shape)
    assert shape.depth < MAX_DEPTH * 3 // 4, f"{name} is nowhere near the limit: {shape}"


def test_the_hostile_corpus_is_read_without_trouble() -> None:
    assert HOSTILE_CORPUS
    for path in HOSTILE_CORPUS:
        markup = path.read_text(encoding="utf-8")
        shape = scan(markup)
        # SVG, form controls and the like are what the model does not follow; the rest is ordinary
        lowered = markup.lower()
        markers = ("<svg", "<math", "<template", "<select", "<frameset", "<![cdata[")
        foreign = any(marker in lowered for marker in markers)
        assert shape.ok or (foreign and shape.reason == "unsupported"), (path.name, shape)


def test_a_long_flat_document_is_not_refused() -> None:
    shape = scan("<p>line</p>" * 5000)
    assert shape.ok and shape.depth <= 2


def test_a_document_of_sibling_tables_is_not_refused() -> None:
    cell = "<table><tr><td><font size=2><b>x</b></font></td></tr></table>"
    shape = scan("<div>" + cell * 800 + "</div>")
    assert shape.ok and shape.depth < 20


def test_unclosed_formatting_in_table_cells_does_not_pile_up() -> None:
    """Each cell's ``<b>`` is dropped with the cell: Outlook-era mail does this on every row."""
    rows = "".join(f"<tr><td><b>name {i}<td><font color=red>x<td><i>y" for i in range(1500))
    shape = scan(f"<table>{rows}</table>")
    assert shape.ok and shape.depth < 20, shape


def test_paragraphs_with_unclosed_identical_formatting_do_not_pile_up() -> None:
    """Four equal entries in the list collapse to three, so ``<p><b>`` per paragraph stays small."""
    shape = scan("<p><b>x</p>" * 5000)
    assert shape.ok and shape.depth < 20, shape


# ---- the tokenizer -----------------------------------------------------------------------------


def depth(markup: str) -> int:
    return scan(markup).depth


def test_comments_hide_their_tags_as_the_tokenizer_does() -> None:
    assert depth("<!-- <div><div> -->") == 0
    assert depth("<!--> <div>") == 1, "<!--> ends at once"
    assert depth("<!---> <div>") == 1, "<!---> too"
    assert depth("<!----> <div>") == 1
    assert depth("<!-- a --!> <div>") == 1, "--!> ends a comment"
    assert depth("<!-- <div> --> <div>") == 1
    assert depth("<!-- never ends <div><div>") == 0, "an unterminated comment swallows the rest"
    assert depth("<!bogus <div> > <div>") == 1, "a bogus comment ends at the first >"
    assert depth("<?php <div> ?> <div>") == 1


def test_raw_text_elements_hide_their_content() -> None:
    for name in ("script", "style", "textarea", "title", "xmp", "iframe", "noembed", "noframes"):
        assert depth(f"<{name}><div><div></{name}><span>") == 1, name
    assert depth("<SCRIPT><div></SCRIPT ><span>") == 1, "the end tag is case-blind"
    assert depth("<style><div></styles><div></style><span>") == 1, "</styles> is not </style>"
    assert depth("<script><div>") == 0, "never closed: the rest is script"
    assert depth("<plaintext><div><div>") == 0


def test_a_script_that_opens_a_comment_and_a_second_script_is_not_followed() -> None:
    markup = "<script><!-- <script> </script> --> </script><div>"
    assert scan(markup).reason == "unsupported"
    assert scan("<script><!-- x --></script><div>").ok, "a plain old comment in a script is fine"


def test_quotes_matter_only_after_an_equals_sign() -> None:
    assert depth('<div title=">"><span>') == 2, "a > inside quotes does not end the tag"
    assert depth("<div title='>'><span>") == 2
    assert depth('<div x=a"b><span>') == 2, "a quote inside an unquoted value is just text"
    assert depth('<div "title"><span>') == 2, "a stray quoted word is a (strange) attribute name"
    assert depth('<div title="unterminated><span>') == 0, "an unterminated quote loses the rest"
    assert depth("<div title=a b=c d><span>") == 2
    assert depth("<div =><span>") == 2


def test_tags_that_never_end_swallow_the_rest() -> None:
    assert depth("<div><span ") == 1
    assert depth("<div></") == 1
    assert depth("<div></span") == 1


def test_a_slash_does_not_close_an_html_element_but_ends_a_void_one() -> None:
    assert depth("<div/><div/>") == 2
    assert depth("<br/><img src=x /><hr/>") == 0


def test_names_are_read_like_the_tokenizer_reads_them() -> None:
    assert depth("<DIV><SPAN>") == 2
    assert depth("<div\n><span\t>") == 2
    assert depth("<d\u0131v>") == 1, "a non-ASCII name is some other element"
    assert depth("<<div>") == 1, "a < before a tag is text"
    assert depth("a < b <3 <p>") == 1
    assert depth("</>") == 0 and depth("</ div><span>") == 1


def test_html_head_and_body_tags_open_nothing() -> None:
    assert depth("<html><head><body><div>") == 1
    assert depth("<div></body></html>") == 1, "they close nothing either"


def test_table_parts_outside_a_table_are_dropped_like_the_parser_drops_them() -> None:
    assert depth("<td><div>") == 1
    assert depth("<tr><td><th><caption><tbody><div>") == 1
    assert depth("<table><td><div>") == 5, "table, tbody, tr, td, div"


def test_cdata_and_foreign_content_are_not_followed() -> None:
    assert scan("<![CDATA[ <div> ]]>").reason == "unsupported"
    for name in ("svg", "math", "template", "select", "frameset"):
        assert scan(f"<{name}>").reason == "unsupported", name


def test_a_table_inside_a_table_cell_nests_but_one_beside_it_closes_the_first() -> None:
    assert depth("<table><tr><td><table><tr><td><div>") == 9
    assert depth("<table><table><div>") == 2, "<table> directly in a table closes it"


def peak(unit: str, times: int = 200) -> int:
    """The deepest ``unit`` repeated ``times`` times gets: small when each one cleans up after
    itself, ``times`` times its own depth when it does not."""
    return scan(unit * times).depth


def test_end_tags_pop_only_what_the_parser_pops() -> None:
    assert peak("<div><span></div>") == 2, "</div> closes the span with it"
    assert peak("<span><div></span>", 100) == 200, "</span> is ignored while a div is open"
    assert peak("<table><tr><td><div></table>") == 5, "</table> closes everything inside it"
    assert peak("<ul><li><ul><li>", 100) == 400, "a nested list item does not close its parent's"
    assert peak("<ul><li>a<li>b<li>c</ul>") == 2, "but a sibling one does"
    assert peak("<p>a<p>b<div>c<p>d</div>") == 2
    assert peak("<b><i>x</b></i>") <= 3, "misnested formatting closes"
    assert peak("<div><b>x</div>") <= 6, "the b that was left open is not piled up"
    assert peak("<div><b>x</div>y", 100) >= 100, "but text opens a copy of it under the next div"


def test_a_form_end_tag_leaves_what_is_open_inside_it() -> None:
    assert depth("<form><div></form><b>") == 3, "form, div and b: the form is not popped"
    assert depth("<form></form><b>") == 1


# ---- the guard's own cost ----------------------------------------------------------------------


def test_the_guard_stops_at_its_budget_whatever_the_size(monkeypatch: pytest.MonkeyPatch) -> None:
    hostile = "<div>" * 600_000  # 3 MB
    shape = scan(hostile)
    assert not shape.ok and shape.tags <= MAX_DEPTH + 1, "refused after 513 tags, not 600,000"
    monkeypatch.setattr(htmlguard, "MAX_TAGS", 2000)
    flat = "<b>x</b>" * 600_000
    assert scan(flat).tags <= 2001


def test_the_guard_grows_linearly_with_the_document() -> None:
    """Steps counted, then time: ``work`` and ``tags`` quadruple with the document, and so (give or
    take noise) does the CPU time it takes. A quadratic guard would be 16 times slower at 4x."""

    def best_cpu(markup: str) -> float:
        return min(_cpu_seconds(scan, markup) for _ in range(3))

    small, large = real_html.newsletter(100), real_html.newsletter(400)
    shape_small, shape_large = scan(small), scan(large)
    assert 3.6 <= shape_large.tags / shape_small.tags <= 4.4
    assert 3.6 <= shape_large.work / shape_small.work <= 4.4
    assert best_cpu(large) / best_cpu(small) < 8


def test_the_guard_costs_about_what_the_sanitizer_costs_on_ordinary_mail() -> None:
    """Not a promise in milliseconds: it must not be a multiple of what it guards."""
    markup = real_html.newsletter(300)
    guard = min(_cpu_seconds(scan, markup) for _ in range(3))
    sanitizer = min(_cpu_seconds(lambda m: nh3.clean(m), markup) for _ in range(3))
    assert guard < sanitizer * 6 + 0.05, (guard, sanitizer)


def _cpu_seconds(function: Callable[[str], object], markup: str) -> float:
    """CPU seconds ONE call takes, averaged over enough calls to fill a tenth of a second.

    ``time.process_time`` ticks every ~15 ms on Windows, so one call of a millisecond-sized scan
    reads 0 there (and a ratio of two such readings divides by zero). The repeats make the
    reading mean something on a coarse clock and on a fast one alike.
    """
    calls = 0
    started_wall = time.perf_counter()
    started = time.process_time()
    while True:
        function(markup)
        calls += 1
        if time.perf_counter() - started_wall >= 0.1:
            break
    return (time.process_time() - started) / calls


# ---- the model against the real parser -----------------------------------------------------------

_WORDS = (
    "div p span b i u a font li ul ol dl dd dt table tbody thead tfoot tr td th caption colgroup "
    "h1 h2 h3 blockquote pre center form button em strong code small big s strike tt nobr address "
    "section hr br marquee object applet label sub sup option optgroup rb rt rp ruby listing del "
    "ins q cite abbr figure figcaption header footer nav menu dir details summary article aside "
    "main fieldset"
)
TAGS = _WORDS.split()
ALLOWED = set(TAGS) | {"img"}
VOID = {"hr", "br", "img"}


def real_depth(markup: str) -> int:
    """How deep the real parser nests ``markup``: sanitize it with every tag allowed and count the
    nesting of what comes out (nh3 serializes the tree it built, clones included)."""
    out = nh3.clean(markup, tags=ALLOWED, attributes={"*": {"title"}}, strip_comments=True)
    level = deepest = 0
    for match in re.finditer(r"<(/?)([a-z0-9]+)[^>]*>", out):
        closing, name = match.groups()
        if name in VOID:
            continue
        level += -1 if closing else 1
        deepest = max(deepest, level)
    return deepest


def soup(rng: random.Random, pieces: int) -> str:
    unique = itertools.count()
    out = []
    for _ in range(pieces):
        roll = rng.random()
        name = rng.choice(TAGS)
        if roll < 0.45:
            attributes = rng.choice(["", "", f' title="{next(unique)}"', ' title="same"'])
            out.append(f"<{name}{attributes}>")
        elif roll < 0.82:
            out.append(f"</{name}>")
        elif roll < 0.88:
            out.append("x")
        elif roll < 0.92:
            out.append(rng.choice(["<!-- </div> -->", "<!-->", "<!--- -->", "<!bogus </p> >"]))
        elif roll < 0.95:
            out.append(rng.choice(["</body>", "</html>", "<body>", "<html>", "</>", "a<b"]))
        else:
            out.append(
                rng.choice(["<script>x</script>", "<style></div></style>", "<xmp></p></xmp>"])
            )
    return "".join(out)


def test_the_model_is_never_shallower_than_the_parser_on_random_markup() -> None:
    """Tag soup of every kind: where the model reports less than the parser built, an attacker could
    pad the markup with whatever the model credits and the parser does not. One level of slack is
    the empty ``<p>`` a stray ``</p>`` makes."""
    rng = random.Random(20261022)
    for _ in range(250):
        markup = soup(rng, rng.randint(5, 90))
        shape = scan(markup)
        if not shape.ok:
            continue
        gap = real_depth(markup) - shape.depth
        assert gap <= 1, (gap, markup)


GADGET_TAGS = [t for t in TAGS if t not in ("hr", "br")]


def test_what_a_repeated_fragment_builds_is_never_more_than_the_model_says() -> None:
    """The attack is a few tags, repeated: ``<s><button>`` grows the real stack by one per
    repetition though nothing in the markup says so (an unclosed element is opened again each
    time). Random fragments, repeated 15 and 45 times: the model's depth must keep up."""
    rng = random.Random(20261023)
    for _ in range(100):
        pieces = []
        for _ in range(rng.randint(2, 6)):
            name = rng.choice(GADGET_TAGS)
            if rng.random() < 0.55:
                pieces.append(f"<{name}" + rng.choice(["", ' title="{k}"', ' title="same"']) + ">")
            else:
                pieces.append(f"</{name}>")
        gadget = "".join(pieces)

        def build(times: int, gadget: str = gadget) -> str:
            return "".join(gadget.replace("{k}", str(k)) for k in range(times))

        small, large = build(15), build(45)
        shape_small, shape_large = scan(small), scan(large)
        if not shape_large.ok:
            continue
        gap_small = real_depth(small) - shape_small.depth
        gap_large = real_depth(large) - shape_large.depth
        assert gap_large <= 1 + max(gap_small, 0), (gadget, gap_small, gap_large)


def test_the_stack_the_parser_builds_is_what_the_budget_is_about() -> None:
    """The measurement that started this: what ``p`` and ``i`` build is far more than the markup."""
    markup = "".join(f'<p><i title="{k}">' for k in range(150))
    out = nh3.clean(markup, tags={"p", "i"}, attributes={"*": {"title"}})
    assert len(out) > 50 * len(markup)
    assert scan(markup).depth >= 150


# ---- the callers ---------------------------------------------------------------------------------


def test_a_note_too_deeply_nested_for_the_sanitizer_comes_back_as_its_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Notes cleans stored HTML (a Mac or phone wrote it) with nh3 as well."""
    from pyexchangeserver.web.apps.notes import model as notes

    calls: list[str] = []

    def refuse(markup: str, *args: Any, **kwargs: Any) -> str:
        calls.append(markup[:20])
        raise AssertionError("nh3 was given markup the guard refuses")

    monkeypatch.setattr(nh3, "clean", refuse)
    hostile = '<div>first line</div><div>second <b title="x">line</b></div>' + "<div>" * 3000
    fragment = notes.clean_fragment(hostile)
    assert fragment.startswith("<div>first line</div><div>second line</div>")
    assert not calls and "<b" not in fragment
    assert notes.editor_fragment(hostile, 2) == fragment


def test_an_ordinary_note_still_goes_through_the_sanitizer() -> None:
    from pyexchangeserver.web.apps.notes import model as notes

    note = "<div><b>Title</b></div>" + "<div>line <i>x</i></div>" * 400
    assert note.count("<") > MAX_DEPTH
    assert notes.clean_fragment(note).count("<div>") == 401
