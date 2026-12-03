"""The hostile-HTML corpus runs through the sanitizer and comes out inert."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from lxml import html as lxml_html

from pyexchangeserver.web.apps.mail import sanitize
from pyexchangeserver.web.apps.mail.sanitize import (
    body_document,
    clean_html,
    clean_style,
    plain_to_html,
)
from pyexchangeserver.web.core import htmlguard

from .. import real_html

CORPUS = sorted((Path(__file__).parent / "fixtures" / "hostile").glob("*.html"))

FORBIDDEN_TAGS = {
    "script", "style", "iframe", "frame", "frameset", "object", "embed", "applet", "form",
    "input", "button", "textarea", "select", "option", "svg", "math", "base", "meta", "link",
    "noscript", "template", "xmp", "plaintext", "title", "head",
}  # fmt: skip
URL_ATTRIBUTES = ("href", "src", "action", "formaction", "background", "xlink:href", "data")
BAD_STYLE = re.compile(r"url\s*\(|expression|@import|position|\\|behaviou?r|binding", re.I)


def assert_inert(fragment: str, *, allow_remote: bool = False) -> None:
    root = lxml_html.fragment_fromstring(fragment, create_parent="div")
    for element in root.iter():
        if not isinstance(element.tag, str):
            pytest.fail(f"a comment or processing instruction survived: {element!r}")
        assert element.tag not in FORBIDDEN_TAGS, f"<{element.tag}> survived: {fragment}"
        for name, value in element.attrib.items():
            lowered = name.lower()
            assert not lowered.startswith("on"), f"{name}= survived"
            if lowered == "style":
                assert not BAD_STYLE.search(value), f"unsafe style survived: {value}"
            if lowered in URL_ATTRIBUTES:
                scheme = value.strip().lower()
                allowed = ("http://", "https://", "mailto:") if element.tag == "a" else ()
                if element.tag == "img" and lowered == "src":
                    allowed = (("http://", "https://") if allow_remote else ()) + ("/mail/part/",)
                assert scheme.startswith(allowed), f"{name}={value!r} on <{element.tag}> survived"
        if element.tag == "a" and element.get("href"):
            assert element.get("target") == "_blank"
            assert "noopener" in (element.get("rel") or "")
        assert element.get("target") in (None, "_blank")


@pytest.mark.parametrize("path", CORPUS, ids=[p.stem for p in CORPUS])
def test_the_hostile_corpus_comes_out_inert(path: Path) -> None:
    cleaned = clean_html(path.read_text(encoding="utf-8"), allow_remote=False)
    assert_inert(cleaned.html)
    document = body_document(cleaned.html)
    assert document.count("<style>") == 1, "only the document's own style block"
    assert document.count("<script") == 0


@pytest.mark.parametrize("path", CORPUS, ids=[p.stem for p in CORPUS])
def test_the_corpus_is_inert_with_remote_content_allowed_too(path: Path) -> None:
    assert_inert(
        clean_html(path.read_text(encoding="utf-8"), allow_remote=True).html, allow_remote=True
    )


def test_script_text_does_not_survive_as_text() -> None:
    cleaned = clean_html("<p>a</p><script>steal()</script><style>p{x}</style>", allow_remote=False)
    assert cleaned.html == "<p>a</p>"


def test_remote_images_are_counted_and_dropped_until_allowed() -> None:
    markup = '<img src="https://t.example/a.gif"><img src="http://t.example/b.gif"><p>x</p>'
    blocked = clean_html(markup, allow_remote=False)
    assert blocked.blocked_remote == 2 and "t.example" not in blocked.html
    allowed = clean_html(markup, allow_remote=True)
    assert allowed.blocked_remote == 0 and 'src="https://t.example/a.gif"' in allowed.html


def test_cid_images_use_the_url_the_caller_gives_and_unknown_ones_lose_their_source() -> None:
    cleaned = clean_html(
        '<img src="cid:Logo"><img src="cid:%3Cgone%3E">',
        allow_remote=False,
        cid_url=lambda cid: "/mail/part/T" if cid == "logo" else None,
    )
    assert cleaned.html.count('src="/mail/part/T"') == 1
    assert cleaned.html.count("<img>") == 1


def test_links_open_in_a_new_tab_without_an_opener() -> None:
    cleaned = clean_html('<a href="https://ok.example/x?a=1&b=2">go</a>', allow_remote=False)
    assert 'target="_blank"' in cleaned.html and "noopener noreferrer" in cleaned.html
    assert "a=1&amp;b=2" in cleaned.html


def test_the_style_filter_keeps_only_harmless_properties() -> None:
    assert clean_style("color: red; position: fixed; background: url(x)") == "color: red"
    assert (
        clean_style("background-color:#fff;font-size:14px")
        == "background-color: #fff; font-size: 14px"
    )
    assert clean_style("width: expression(alert(1))") is None
    assert clean_style("color: red\\75rl(x)") is None
    assert clean_style("") is None


def test_plain_text_is_escaped_and_linkified_never_parsed() -> None:
    fragment = plain_to_html(
        '<script>x</script> see https://a.example/p?q=1&r="2" or bob@x.example.\n> quote'
    )
    assert "<script>" not in fragment and "&lt;script&gt;" in fragment
    assert 'href="https://a.example/p?q=1&amp;r="' in fragment
    assert 'href="mailto:bob@x.example"' in fragment
    assert 'class="quoted"' in fragment
    assert_inert(fragment)


# ---- audit mail-read R1: markup the sanitizer must not be given ---------------------------------


def _refusing_nh3(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Make any call to nh3 fail the test (the calls are collected, then asserted empty)."""
    calls: list[str] = []

    def refuse(markup: str, *args: Any, **kwargs: Any) -> str:
        calls.append(markup[:40])
        raise AssertionError("nh3 was given markup the guard refuses")

    monkeypatch.setattr(sanitize.nh3, "clean", refuse)
    return calls


HOSTILE_MARKUP = (
    "".join(f'<i title="{k}">' for k in range(6000)) + "the words &amp; <script>x</script>"
)


def test_markup_the_guard_refuses_is_not_given_to_the_sanitizer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _refusing_nh3(monkeypatch)
    cleaned = clean_html(HOSTILE_MARKUP, allow_remote=False)
    assert not calls
    assert cleaned.simplified and cleaned.blocked_remote == 0
    assert "formatting was too complex" in cleaned.html, "the reader is told"
    assert "<script" not in cleaned.html and "<i " not in cleaned.html
    assert_inert(cleaned.html)
    assert "the words &amp;" in cleaned.html, "the text is still there"
    document = body_document(cleaned.html)
    assert document.count("<style>") == 1 and ".simplified{" in document


def test_a_refused_message_can_be_asked_for_its_counts_without_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _refusing_nh3(monkeypatch)
    cleaned = clean_html(HOSTILE_MARKUP, allow_remote=False, simplify=False)
    assert cleaned.simplified and cleaned.html == "" and cleaned.cids == frozenset()


def test_the_quoted_policy_gets_plain_text_for_refused_markup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reply or forward of such a message quotes its words: no note, no links, no tags."""
    calls = _refusing_nh3(monkeypatch)
    cleaned = clean_html(
        "<p>line one</p><p>line <b>two</b></p>"
        + "<div>" * 700
        + "</div><a href='https://x.example'>l</a>",
        allow_remote=False,
        compose=True,
    )
    assert not calls and cleaned.simplified
    assert "line one" in cleaned.html and "<br>" in cleaned.html
    assert "<b>" not in cleaned.html and "<a" not in cleaned.html
    assert "simplified" not in cleaned.html and "formatting" not in cleaned.html


@pytest.mark.parametrize("name", list(real_html.REAL_WORLD))
def test_real_world_markup_is_sanitized_as_html_not_simplified(name: str) -> None:
    markup = real_html.REAL_WORLD[name]()
    assert markup.count("<") > 512
    cleaned = clean_html(markup, allow_remote=False)
    assert not cleaned.simplified, name
    assert "formatting was too complex" not in cleaned.html
    assert_inert(cleaned.html)
    assert re.search(r"<(div|p|table|li)\b", cleaned.html), "it is still markup"


def test_a_newsletter_keeps_its_layout_and_counts_its_remote_images() -> None:
    cleaned = clean_html(real_html.newsletter(40), allow_remote=False)
    assert not cleaned.simplified and cleaned.blocked_remote == 41, "40 items and the logo"
    assert cleaned.html.count("<table") > 40 and "<b>Item 39</b>" in cleaned.html


def test_the_hostile_corpus_reaches_the_sanitizer_itself_when_the_guard_would_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guard hands small documents (and the corpus is small) straight to nh3, so the corpus
    tests above test the sanitizer. Prove that, and that the sanitizer alone makes them inert even
    where the guard would have refused them (SVG, forms, CDATA): the guard is not what keeps the
    page safe."""
    seen: list[str] = []
    real = sanitize.nh3.clean

    def spy(markup: str, *args: Any, **kwargs: Any) -> str:
        seen.append(markup)
        return real(markup, *args, **kwargs)

    monkeypatch.setattr(sanitize.nh3, "clean", spy)
    monkeypatch.setattr(sanitize, "check", lambda markup: htmlguard.Shape(True, "", 0, 0, 0))
    for path in CORPUS:
        assert_inert(clean_html(path.read_text(encoding="utf-8"), allow_remote=False).html)
    assert len(seen) == len(CORPUS)


def test_an_address_starting_with_http_is_linked_as_mailto() -> None:
    fragment = plain_to_html("write to httpd@apache.org or https@example.com or http://a.example/")
    hrefs = re.findall(r'href="([^"]*)"', fragment)
    assert hrefs == [
        "mailto:httpd@apache.org",
        "mailto:https@example.com",
        "http://a.example/",
    ], hrefs
