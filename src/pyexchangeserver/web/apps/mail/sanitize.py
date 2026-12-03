"""Mail: cleaning an incoming message's body for display (layer 1).

An HTML e-mail is attacker-controlled. :func:`clean_html` is an allow-list pass (``nh3``): known
tags and attributes only; no ``<style>`` blocks, scripts, forms, frames, ``base``, ``meta``, SVG or
event handlers; link schemes ``http``, ``https``, ``mailto``; ``cid:`` only on images, and only as
the signed part URL its caller supplies; relative URLs refused; a ``style`` attribute kept only for
a short list of harmless properties with no ``url()``, ``@import``, ``expression`` or escapes.
Relative URLs never survive: the attribute filter keeps only the schemes named above, so
nh3 is told to pass relative URLs only because the signed part URL it hands back is one.
Remote images (``http(s)`` ``src``) are dropped and counted unless the caller allows them.

Layers 2 and 3 (the body URL's own CSP and the sandboxed frame) are the route's job; this module
only produces the markup. Plain text is escaped and linkified, never parsed as HTML.

The sanitizer's cost is not bounded by the size of the markup: a few shapes (deep unclosed nesting,
unclosed formatting elements with different attributes) make nh3 take seconds or build megabytes
from kilobytes, and the call cannot be cancelled. :func:`clean_html` therefore looks at the markup
first (:mod:`pyexchangeserver.web.core.htmlguard`, linear time) and, for markup it refuses, shows
the text of the message instead (:func:`simplified_fragment`): the message is still readable, it
just loses its layout.
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import unquote

import nh3

from ....content.textconv import html_to_text, text_to_html
from ...core.htmlguard import check

ALLOWED_TAGS = frozenset(
    {
        "a", "abbr", "acronym", "address", "article", "aside", "b", "bdi", "bdo", "big",
        "blockquote", "br", "caption", "center", "cite", "code", "col", "colgroup", "dd", "del",
        "dfn", "div", "dl", "dt", "em", "figcaption", "figure", "font", "footer", "h1", "h2",
        "h3", "h4", "h5", "h6", "header", "hr", "i", "img", "ins", "kbd", "li", "main", "mark",
        "nav", "ol", "p", "pre", "q", "s", "samp", "section", "small", "span", "strike", "strong",
        "sub", "sup", "table", "tbody", "td", "tfoot", "th", "thead", "time", "tr", "tt", "u",
        "ul", "var", "wbr",
    }
)  # fmt: skip

#: Removed together with their content (nh3 would keep the text of an unknown tag otherwise).
REMOVED_WITH_CONTENT = frozenset(
    {"script", "style", "noscript", "template", "iframe", "frame", "frameset", "object", "embed",
     "applet", "svg", "math", "head", "title", "xmp", "plaintext", "noembed", "noframes",
     "textarea", "select", "option", "button", "form"}
)  # fmt: skip

_GLOBAL_ATTRIBUTES = frozenset(
    {"align", "bgcolor", "dir", "lang", "style", "title", "valign", "width",
     "height", "border", "cellpadding", "cellspacing", "colspan", "rowspan", "nowrap", "color",
     "face", "size", "start", "type", "value", "datetime", "span", "abbr", "scope"}
)  # fmt: skip
_TAG_ATTRIBUTES = {"a": frozenset({"href"}), "img": frozenset({"src", "alt"})}
ATTRIBUTES: dict[str, set[str]] = {
    "*": set(_GLOBAL_ATTRIBUTES),
    **{tag: set(names) for tag, names in _TAG_ATTRIBUTES.items()},
}

URL_SCHEMES = frozenset({"http", "https", "mailto", "cid"})

#: The CSS properties a message's inline ``style`` may keep.
ALLOWED_STYLE_PROPERTIES = frozenset(
    {"color", "background-color", "font-family", "font-size", "font-weight", "font-style",
     "font-variant", "text-align", "text-decoration", "text-transform", "text-indent",
     "line-height", "letter-spacing", "word-spacing", "white-space", "word-break",
     "overflow-wrap", "vertical-align", "direction", "display", "width", "height", "max-width",
     "min-width", "max-height", "min-height", "margin", "margin-top", "margin-right",
     "margin-bottom", "margin-left", "padding", "padding-top", "padding-right",
     "padding-bottom", "padding-left", "border", "border-top", "border-right", "border-bottom",
     "border-left", "border-color", "border-style", "border-width", "border-radius",
     "border-collapse", "border-spacing", "table-layout", "list-style-type", "float", "clear"}
)  # fmt: skip

_BAD_STYLE_VALUE = re.compile(
    r"url\s*\(|expression|@import|javascript|vbscript|behaviou?r|binding|image\s*\(|image-set|"
    r"var\s*\(|env\s*\(|attr\s*\(|\\|/\*|<|>|\bposition\b",
    re.IGNORECASE,
)
_MAX_STYLE_LENGTH = 2000
#: The longest body cleaned (characters); the rest is cut. A guard, not a feature.
MAX_BODY_CHARS = 3_000_000
#: A refused document is read for its text up to this many characters of markup (the stdlib parser
#: does about a megabyte a second) and this many of text.
MAX_SIMPLIFIED_MARKUP = 1_000_000
MAX_SIMPLIFIED_CHARS = 500_000
#: What the reader says above a simplified message.
SIMPLIFIED_NOTE = (
    "This message's formatting was too complex to show safely, so only its text is shown."
)


def clean_style(value: str) -> str | None:
    """A ``style`` attribute reduced to its allowed declarations, or ``None`` when none is left."""
    kept: list[str] = []
    for declaration in value[:_MAX_STYLE_LENGTH].split(";"):
        prop, colon, text = declaration.partition(":")
        name = prop.strip().lower()
        text = text.strip()
        if not colon or name not in ALLOWED_STYLE_PROPERTIES or not text:
            continue
        if _BAD_STYLE_VALUE.search(text) or "\x00" in text:
            continue
        kept.append(f"{name}: {text}")
    return "; ".join(kept) if kept else None


def _content_id(reference: str) -> str:
    return unquote(reference.split(":", 1)[1]).strip().strip("<>").lower()


@dataclass(frozen=True, slots=True)
class CleanedHtml:
    html: str
    #: Remote images that were left out (zero when remote content is allowed).
    blocked_remote: int
    #: The Content-IDs (lower-case, no brackets) of the ``cid:`` images the body refers to.
    cids: frozenset[str] = frozenset()
    #: The markup was refused as too deeply nested (or too large) to hand to the sanitizer and
    #: ``html`` is the text of the message instead.
    simplified: bool = False


def simplified_fragment(markup: str, *, compose: bool = False) -> str:
    """The text of ``markup`` as a fragment, for markup the sanitizer must not be given: read
    with the stdlib parser (linear time, no tree), escaped, links not made clickable. For the
    reader a line says so; ``compose`` (a quoted original, the editor's own HTML) is plain escaped
    text with ``<br>`` line breaks."""
    text = html_to_text(markup[:MAX_SIMPLIFIED_MARKUP], links=False, limit=MAX_SIMPLIFIED_CHARS)
    if compose:
        return text_to_html(text, document=False)
    note = f'<p class="simplified">{html.escape(SIMPLIFIED_NOTE)}</p>'
    return note + plain_to_html(text)


def clean_html(
    markup: str,
    *,
    allow_remote: bool,
    cid_url: Callable[[str], str | None] = lambda _cid: None,
    compose: bool = False,
    simplify: bool = True,
) -> CleanedHtml:
    """The cleaned body fragment. ``cid_url`` maps a Content-ID (lower-case, no brackets) to the
    URL its image is served at (a signed part URL), or ``None`` for a part that is not there.

    ``compose`` is the quoted / edited policy: the HTML that goes into the editor and
    out in a message. Same allow-lists, but no images at all (a reply quotes the words, not the
    tracking pixels; pasted images are refused, attach the file) and links keep no ``target``.

    Markup the guard refuses is not parsed: ``html`` is its text (:func:`simplified_fragment`),
    or empty with ``simplify=False`` for a caller that only wants the counts."""
    markup = markup[:MAX_BODY_CHARS]
    if not check(markup).ok:
        fragment = simplified_fragment(markup, compose=compose) if simplify else ""
        return CleanedHtml(fragment, 0, simplified=True)
    blocked = 0
    cids: set[str] = set()

    def filter_attribute(tag: str, attribute: str, value: str) -> str | None:
        nonlocal blocked
        if attribute == "style":
            return clean_style(value)
        if tag == "img" and attribute == "src":
            lowered = value.strip().lower()
            if lowered.startswith("cid:"):
                content_id = _content_id(value.strip())
                cids.add(content_id)
                return cid_url(content_id)
            if lowered.startswith(("http://", "https://")):
                if allow_remote:
                    return value.strip()
                blocked += 1
                return None
            return None
        if tag == "a" and attribute == "href":
            lowered = value.strip().lower()
            return value.strip() if lowered.startswith(("http://", "https://", "mailto:")) else None
        return value

    cleaned = nh3.clean(
        markup,
        tags=set(ALLOWED_TAGS) - ({"img"} if compose else set()),
        clean_content_tags=set(REMOVED_WITH_CONTENT),
        attributes=ATTRIBUTES,
        attribute_filter=filter_attribute,
        strip_comments=True,
        link_rel="noopener noreferrer",
        set_tag_attribute_values={} if compose else {"a": {"target": "_blank"}},
        url_schemes=set(URL_SCHEMES),
        url_relative="pass_through",  # every URL attribute is decided by filter_attribute above
        filter_style_properties=set(ALLOWED_STYLE_PROPERTIES),
    )
    return CleanedHtml(cleaned, blocked, frozenset(cids))


#: The address alternative begins only where no address character precedes it: unanchored, a long
#: run of those characters with no ``@`` was scanned to its end from every position in it: time
#: with the square of the line's length.
_URL = re.compile(
    r"(https?://(?:(?!&quot;|&#x27;|&lt;|&gt;)[^\s<>\"'])+|(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)"
)
_SCHEME = re.compile(r"https?://", re.IGNORECASE)
_TRAILING = ".,;:!?)]}>"


def _linkify(match: re.Match[str]) -> str:
    text = match.group(0)
    trailing = ""
    while text and text[-1] in _TRAILING:
        trailing = text[-1] + trailing
        text = text[:-1]
    if not text:
        return match.group(0)
    href = text if _SCHEME.match(text) else f"mailto:{text}"
    return f'<a href="{href}" target="_blank" rel="noopener noreferrer">{text}</a>{trailing}'


def plain_to_html(text: str) -> str:
    """Plain text as a fragment: escaped (``&``, ``<``, ``>``, quotes), links and addresses made
    clickable, lines kept, quoted ``>`` lines marked."""
    lines = []
    for line in text[:MAX_BODY_CHARS].replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        escaped = html.escape(line, quote=True)
        # escaping turned quotes into entities, which the URL pattern does not match across
        linked = _URL.sub(_linkify, escaped)
        lines.append(f'<span class="quoted">{linked}</span>' if line.startswith(">") else linked)
    return '<div class="plain">' + "\n".join(lines) + "</div>"


_DOCUMENT_STYLE = (
    "html{color-scheme:light}"
    "body{margin:0;padding:16px 20px;background:#fff;color:#1d1d1f;"
    'font:14px/1.45 -apple-system,BlinkMacSystemFont,"SF Pro Text","Helvetica Neue",Helvetica,'
    "Arial,sans-serif;overflow-wrap:anywhere}"
    "img{max-width:100%;height:auto}img:not([src]){display:none}"
    "a{color:#0066cc}table{max-width:100%}"
    "blockquote{margin:0 0 0 .6em;padding-left:.8em;border-left:3px solid #d0d0d5;color:#555}"
    ".plain{white-space:pre-wrap}.quoted{color:#6e6e73}"
    ".simplified{margin:0 0 12px;padding:8px 10px;border-radius:6px;background:#f2f2f7;"
    "color:#6e6e73;font-size:12px}"
)


def body_document(fragment: str) -> str:
    """The whole document the body URL serves. Its own ``<style>`` is allowed by that URL's CSP
    (``style-src 'unsafe-inline'``); the message's can never add one."""
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="color-scheme" content="light">'
        '<meta name="referrer" content="no-referrer">'
        f"<style>{_DOCUMENT_STYLE}</style></head><body>{fragment}</body></html>"
    )
