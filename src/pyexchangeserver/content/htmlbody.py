"""Request-gated rewrites of a served HTML body: the code page and the link targets.

[MS-OXWSCDATA] 2.2.4.38 ``t:ItemResponseShapeType`` lets a GetItem request ask for two things done
to the HTML body on its way out:

* ``ConvertHtmlCodePageToUTF8`` -- "the item HTML body is converted to UTF8". The body this server
  stores is already decoded text and is served as UTF-8 XML, so converting means the HTML must SAY
  so: its ``<meta ... charset=...>`` is rewritten to ``utf-8`` (one is added when the document
  declares none), the way Exchange serves a converted body.
* ``AddBlankTargetToLinks`` -- "the target attribute is set to a value of blank": every ``<a>``
  carries ``target="_blank"`` (an existing ``target`` is replaced, not duplicated).

Both are *edits* of a document, so the work is done on the token stream :mod:`html.parser` produces:
it finds each start tag and where it sits in the source, and only those tags are rewritten (by a
small attribute scanner below), everything else is copied byte for byte. Markup inside ``<script>``,
``<style>`` and comments is therefore never touched, and a malformed document comes through as it
went in. Pure functions; nothing here touches the store.
"""

from __future__ import annotations

from dataclasses import dataclass
from html.parser import HTMLParser

#: What :func:`convert_charset_to_utf8` writes when the document declares no code page.
UTF8_META = '<meta http-equiv="Content-Type" content="text/html; charset=utf-8">'

_SPACE = " \t\r\n\f"


@dataclass(frozen=True, slots=True)
class HtmlRewrite:
    """Which rewrites a request asked for (both off: the body is served exactly as stored)."""

    convert_to_utf8: bool = False
    blank_targets: bool = False

    def apply(self, html: str) -> str:
        return transform_html(
            html, convert_to_utf8=self.convert_to_utf8, blank_targets=self.blank_targets
        )


@dataclass(slots=True)
class _Attribute:
    """One attribute of a start tag: where its name and (optional) value sit in the tag text."""

    name: str
    name_span: tuple[int, int]
    value: str | None
    #: The span of the value INCLUDING its quotes (None when the attribute has no value).
    value_span: tuple[int, int] | None
    quote: str


def _scan_attributes(tag: str) -> tuple[list[_Attribute], int]:
    """The attributes of a start tag's source, and the offset where its closing ``>`` starts.

    ``tag`` is exactly what :meth:`HTMLParser.get_starttag_text` returned (``<a href=x>``). The
    grammar is HTML's: a name, optionally ``=`` and a value that is double-quoted, single-quoted or
    bare. Whitespace may surround the ``=``.
    """
    end = len(tag) - 1 if tag.endswith(">") else len(tag)
    close = end - 1 if end > 1 and tag[end - 1] == "/" else end
    i = 1
    while i < close and tag[i] not in _SPACE and tag[i] != "/":
        i += 1  # the tag name
    found: list[_Attribute] = []
    while i < close:
        while i < close and (tag[i] in _SPACE or tag[i] == "/"):
            i += 1
        if i >= close:
            break
        start = i
        while i < close and tag[i] not in _SPACE and tag[i] not in "=/":
            i += 1
        if i == start:  # a stray "=": not a name
            i += 1
            continue
        name = tag[start:i]
        name_span = (start, i)
        j = i
        while j < close and tag[j] in _SPACE:
            j += 1
        if j < close and tag[j] == "=":
            j += 1
            while j < close and tag[j] in _SPACE:
                j += 1
            if j < close and tag[j] in "\"'":
                quote = tag[j]
                stop = tag.find(quote, j + 1, close)
                stop = close if stop < 0 else stop
                found.append(
                    _Attribute(name.lower(), name_span, tag[j + 1 : stop], (j, stop + 1), quote)
                )
                i = stop + 1
            else:
                stop = j
                while stop < close and tag[stop] not in _SPACE:
                    stop += 1
                found.append(_Attribute(name.lower(), name_span, tag[j:stop], (j, stop), ""))
                i = stop
        else:
            found.append(_Attribute(name.lower(), name_span, None, None, ""))
    return found, close


def _with_attribute(tag: str, attribute: str, value: str) -> str:
    """``tag`` with ``attribute`` set to ``value``: replaced if present, appended otherwise."""
    attributes, close = _scan_attributes(tag)
    quoted = f'"{value}"'
    for found in attributes:
        if found.name != attribute:
            continue
        if found.value_span is None:
            return f"{tag[: found.name_span[1]]}={quoted}{tag[found.name_span[1] :]}"
        begin, stop = found.value_span
        return f"{tag[:begin]}{quoted}{tag[stop:]}"
    return f"{tag[:close]} {attribute}={quoted}{tag[close:]}"


def _utf8_in_meta(tag: str) -> str | None:
    """``tag`` (a ``<meta>``) declaring UTF-8, or None when it declares no code page.

    ``<meta charset=X>`` (HTML5) and ``<meta http-equiv=Content-Type content="...; charset=X">``
    (HTML 4) are the two declarations; only the code page's name is replaced.
    """
    attributes, _close = _scan_attributes(tag)
    by_name = {a.name: a for a in attributes}
    charset = by_name.get("charset")
    if charset is not None and charset.value_span is not None:
        begin, stop = charset.value_span
        return f"{tag[:begin]}{charset.quote}utf-8{charset.quote}{tag[stop:]}"
    http_equiv = by_name.get("http-equiv")
    content = by_name.get("content")
    if (
        http_equiv is None
        or (http_equiv.value or "").strip().lower() != "content-type"
        or content is None
        or content.value_span is None
        or content.value is None
    ):
        return None
    lowered = content.value.lower()
    at = lowered.find("charset")
    if at < 0:
        return None
    eq = lowered.find("=", at)
    if eq < 0:
        return None
    stop = eq + 1
    while stop < len(content.value) and content.value[stop] in _SPACE:
        stop += 1
    end = stop
    while end < len(content.value) and content.value[end] not in ";" + _SPACE + "\"'":
        end += 1
    rewritten = f"{content.value[:stop]}utf-8{content.value[end:]}"
    begin, tag_stop = content.value_span
    return f"{tag[:begin]}{content.quote}{rewritten}{content.quote}{tag[tag_stop:]}"


class _Rewriter(HTMLParser):
    """Collects the edits of one document: ``(start, end, replacement)`` over the source text."""

    def __init__(self, source: str, *, utf8: bool, blank: bool) -> None:
        super().__init__(convert_charrefs=False)
        self._source = source
        self._utf8 = utf8
        self._blank = blank
        self._line_starts = [0]
        for index, char in enumerate(source):
            if char == "\n":
                self._line_starts.append(index + 1)
        self.edits: list[tuple[int, int, str]] = []
        #: Where a declaration can be added: just after <head> (else <html>), and the document's
        #: first tag.
        self.after_head: int | None = None
        self.after_html: int | None = None
        self.declares_charset = False

    def _offset(self) -> int:
        line, column = self.getpos()
        return self._line_starts[line - 1] + column

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        self.handle_starttag(tag, attrs)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        text = self.get_starttag_text()
        if text is None:  # pragma: no cover - the parser always has the text of a start tag
            return
        start = self._offset()
        if self._source[start : start + len(text)] != text:  # pragma: no cover - defensive
            return
        end = start + len(text)
        if tag == "a" and self._blank:
            self.edits.append((start, end, _with_attribute(text, "target", "_blank")))
        elif tag == "meta" and self._utf8:
            rewritten = _utf8_in_meta(text)
            if rewritten is not None:
                self.declares_charset = True
                if rewritten != text:
                    self.edits.append((start, end, rewritten))
        elif tag == "head" and self.after_head is None:
            self.after_head = end
        elif tag == "html" and self.after_html is None:
            self.after_html = end


def transform_html(html: str, *, convert_to_utf8: bool = False, blank_targets: bool = False) -> str:
    """``html`` with the requested rewrites applied (unchanged when neither is asked for).

    ``convert_to_utf8`` makes the document declare UTF-8 (a meta tag naming another code page is
    rewritten, one is added to ``<head>`` when there is none); ``blank_targets`` sets
    ``target="_blank"`` on every ``<a>``.
    """
    if not html or not (convert_to_utf8 or blank_targets):
        return html
    rewriter = _Rewriter(html, utf8=convert_to_utf8, blank=blank_targets)
    rewriter.feed(html)
    rewriter.close()
    edits = list(rewriter.edits)
    if convert_to_utf8 and not rewriter.declares_charset:
        if rewriter.after_head is not None:
            edits.append((rewriter.after_head, rewriter.after_head, UTF8_META))
        elif rewriter.after_html is not None:
            at = rewriter.after_html
            edits.append((at, at, f"<head>{UTF8_META}</head>"))
        else:
            edits.append((0, 0, f"<head>{UTF8_META}</head>"))
    # One pass: each gap, then its replacement (an edit copying the whole document apiece is
    # quadratic in the number of tags).
    pieces: list[str] = []
    at = 0
    for start, end, replacement in sorted(edits, key=lambda edit: (edit[0], edit[1])):
        pieces.append(html[at:start])
        pieces.append(replacement)
        at = end
    pieces.append(html[at:])
    return "".join(pieces)
