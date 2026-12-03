"""HTML <-> plain-text body conversion: the ONE implementation every protocol shares.

A mail body, a note, a calendar description or a contact's notes is stored in one native format
(plain text or HTML) and served to clients in whichever one they ask for ([MS-ASAIRS] 2.2.2.32:
``NativeBodyType`` and ``Type`` differ only when the server has converted the body to match the
client's request). Everything that converts between the two -- EAS mail and PIM bodies, EAS notes,
EWS ``t:Body``, the preview stored at delivery -- goes through :func:`html_to_text` and
:func:`text_to_html` so a message reads the same on every surface.

``html_to_text`` is a real converter, not a tag stripper: it drops ``<head>``/``<style>``/
``<script>`` content, decodes character references, turns block boundaries and ``<br>`` into line
breaks, bullets list items, and collapses the insignificant whitespace an HTML source is full of.
``text_to_html`` escapes the text and keeps its line breaks and indentation.

**Memory**. A body of tens of MiB goes through here (EAS SmartForward's
Forwardees comment is the Body of a request, up to the 64 MiB a request may carry), and the
converter used to make an object for every piece of text the parser handed it and for every line of
what it wrote: a document of ``<li>a</li>`` cost 17 x its size, a text of short lines 20 x. Nothing
here makes an object per piece or per line that lives longer than a window of the text any more:

* the extractor hands its text on as it is written (:class:`_Rope`), not at the end;
* the whitespace passes (:class:`TextTidy`) are regular-expression passes over a window of
  :data:`_WINDOW` characters at a time, with the white space at a window's edges carried on to the
  next;
* the markup's stray ``<`` are escaped a window at a time (:func:`_feed_pieces`).

The output is the same, character for character, for every input, as the earlier whole-text code
gave it. And a caller that only wants the
text if it is short enough can have the conversion stop as soon as it is not (``max_bytes``,
:func:`html_plain_text`, :func:`tidy_plain`).
"""

from __future__ import annotations

import html
import re
from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import overload

#: Elements whose content is not part of the readable text at all.
_SKIPPED = frozenset({"style", "script", "title", "template"})

#: Elements that separate paragraphs (a blank line between them).
_PARAGRAPH = frozenset(
    {"p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "hr", "address", "figure"}
)

#: Elements that start and end a line.
_BLOCK = frozenset(
    {
        "div",
        "tr",
        "table",
        "ul",
        "ol",
        "dl",
        "dt",
        "dd",
        "li",
        "section",
        "article",
        "header",
        "footer",
        "nav",
        "aside",
        "main",
        "form",
        "fieldset",
        "center",
        "details",
        "summary",
        "caption",
        "thead",
        "tbody",
        "tfoot",
        "figcaption",
    }
)

#: Table cells: neighbours on one row are separated by a tab.
_CELLS = frozenset({"td", "th"})

_HTML_SPACE = re.compile(r"[ \t\r\n\f]+")
#: Zero-width and soft-hyphen characters (the padding bulk mailers hide a preheader in).
_INVISIBLE = re.compile("[\u00ad\u034f\u200b-\u200f\u2060\ufeff]")
_BLANK_RUNS = re.compile(r"\n{3,}")
_TAG = re.compile(r"<[^>]*>")
_SCRIPT_OR_STYLE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)

#: A "<" that cannot start a tag, comment or declaration is only text. Escaping those up front keeps
#: the parser from working through a run of them one incomplete tag at a time (linear, not slow).
_STRAY_LT = re.compile(r"<(?![A-Za-z/!?])")

#: A link target worth printing after its text.
_PRINTABLE_HREF = re.compile(r"(?:https?://|mailto:|tel:)\S+", re.IGNORECASE)

_BULLET = "• "

#: The pieces that wait in a :class:`_Rope` are joined into a chunk once there are this many, or
#: once they come to this many characters.
_STAGED_PIECES = 4096
_CHUNK = 1 << 16


class _Rope:
    """The text a :class:`_TextExtractor` has written and not handed on yet: chunks of a few
    thousand pieces each, and the pieces that have not been joined into one.

    The extractor writes a piece for every run of text the parser gives it, often one or two
    characters (a list item is "\\n" and "• a"), and a Python string costs about 50 bytes before its
    first character: kept as they came, the pieces of ``<li>a</li>`` repeated were 8 x the markup.
    A piece waits here only until it is joined with its neighbours, and a chunk only until it is
    taken (:meth:`take`), which is as soon as no open ``<a>`` needs it.

    Places in the text are character offsets from its start (what the extractor's ``size``
    counts), not indices into a list that joining would move: an anchor remembers where its text
    began, and :meth:`since` returns the text written from there, however it is kept.
    """

    __slots__ = ("_chunks", "_staged", "_staging", "_starts", "end")

    def __init__(self) -> None:
        self._chunks: list[str] = []
        #: The offset of the first character of each chunk.
        self._starts: list[int] = []
        self._staging: list[str] = []
        #: The characters waiting in ``_staging``.
        self._staged = 0
        #: The offset after the last character written.
        self.end = 0

    def append(self, text: str) -> None:
        self._staging.append(text)
        self._staged += len(text)
        self.end += len(text)
        if len(self._staging) >= _STAGED_PIECES or self._staged >= _CHUNK:
            self._settle()

    def _settle(self) -> None:
        """Join the waiting pieces into a chunk of their own."""
        if not self._staging:
            return
        chunk = self._staging[0] if len(self._staging) == 1 else "".join(self._staging)
        self._starts.append(self.end - self._staged)
        self._chunks.append(chunk)
        self._staging = []
        self._staged = 0

    def since(self, offset: int) -> str:
        """The text written from ``offset`` on. ``offset`` is not before the first chunk still held
        (:meth:`take` is never asked for text that an open anchor started in)."""
        staging_start = self.end - self._staged
        if offset >= staging_start:
            return "".join(self._staging)[offset - staging_start :]
        at = bisect_right(self._starts, offset) - 1
        head = self._chunks[at][offset - self._starts[at] :]
        return "".join([head, *self._chunks[at + 1 :], *self._staging])

    def take(self, upto: int) -> list[str]:
        """The chunks that end at or before ``upto``, in order, no longer held here. Everything
        written, when ``upto`` is the end."""
        if upto >= self.end:
            self._settle()
        count = 0
        while count < len(self._chunks):
            if self._starts[count] + len(self._chunks[count]) > upto:
                break
            count += 1
        taken = self._chunks[:count]
        del self._chunks[:count]
        del self._starts[:count]
        return taken


class _TextExtractor(HTMLParser):
    """Walks an HTML document once and writes its readable text, which the caller takes as it is
    written (:meth:`drain`): the whitespace passes over it are :class:`TextTidy`'s."""

    def __init__(self, *, links: bool) -> None:
        super().__init__(convert_charrefs=True)
        self._links = links
        self._rope = _Rope()
        #: Characters written so far (what :func:`html_to_text`'s ``limit`` is measured in).
        self.size = 0
        #: The last character written ("" before the first).
        self._last = ""
        #: Newlines at the very end of what has been written (0 = mid-line).
        self._newlines = 0
        #: Line breaks a block boundary has asked for, written before the next text.
        self._want_breaks = 0
        self._skip = 0  # depth inside style/script/title/template
        self._in_head = False
        self._pre = 0
        #: The last text inside ``<pre>`` ended in a "\r", already written as a line end: a "\n"
        #: that starts the next text is the rest of that "\r\n" (the feed cut it in two), not a
        #: line end. Anything but text in between (a tag, a comment): the two were not adjacent.
        self._pre_cr = False
        #: One entry per open list: ``None`` for a bullet list, the next number for an ordered one.
        self._lists: list[int | None] = []
        #: A list marker to write in front of the next text (set by ``<li>``).
        self._marker = ""
        self._cell_gap = False
        #: Open anchors: (href, offset in the text where its text started).
        self._anchors: list[tuple[str | None, int]] = []

    # -- output ---------------------------------------------------------------------------

    def _emit(self, text: str) -> None:
        if not text:
            return
        self._rope.append(text)
        self.size += len(text)
        self._last = text[-1]
        stripped = text.rstrip("\n")
        if stripped:
            self._newlines = len(text) - len(stripped)
        else:
            self._newlines += len(text)

    def drain(self, *, final: bool = False) -> list[str]:
        """The text written so far that no open anchor still needs, in chunks (an anchor's text is
        read back when it closes: :meth:`_close_anchor`). ``final``: the document is over, so none
        is needed, and an anchor that was never closed is no reason to keep what follows it."""
        if final:
            self._anchors.clear()
        return self._rope.take(self._anchors[0][1] if self._anchors else self._rope.end)

    def _ask_for_breaks(self, count: int) -> None:
        self._want_breaks = max(self._want_breaks, count)

    def _flush_breaks(self) -> None:
        if self.size and self._want_breaks > self._newlines:
            self._emit("\n" * (self._want_breaks - self._newlines))
        self._want_breaks = 0

    def _text(self, data: str) -> None:
        if self._skip or self._in_head:
            return
        data = _INVISIBLE.sub("", data)
        if self._pre:
            if self._pre_cr and data.startswith("\n"):
                data = data[1:]
            self._pre_cr = data.endswith("\r")
            text = data.replace("\r\n", "\n").replace("\r", "\n")
        else:
            self._pre_cr = False
            text = _HTML_SPACE.sub(" ", data)
            last = self._last
            if not self.size or self._newlines or self._want_breaks or last in (" ", "\t"):
                # Whitespace at the start of a line (or after more whitespace) is not shown.
                text = text.lstrip(" ")
        if not text:
            return
        self._flush_breaks()
        prefix = ""
        if self._marker:
            prefix, self._marker = self._marker, ""
        elif self._cell_gap and self._newlines == 0 and self.size:
            prefix = "\t"
        self._cell_gap = False
        self._emit(prefix + text.replace("\xa0", " "))

    # -- parser callbacks -----------------------------------------------------------------

    def handle_comment(self, data: str) -> None:
        self._pre_cr = False

    def handle_decl(self, decl: str) -> None:
        self._pre_cr = False

    def handle_pi(self, data: str) -> None:
        self._pre_cr = False

    def unknown_decl(self, data: str) -> None:
        self._pre_cr = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._pre_cr = False
        if tag == "head":
            self._in_head = True
            return
        if tag == "body":
            self._in_head = False
            return
        if tag in _SKIPPED:
            self._skip += 1
            return
        if self._skip or self._in_head:
            return
        if tag == "br":
            self._flush_breaks()
            self._emit("\n")
            return
        if tag in ("ul", "ol"):
            self._ask_for_breaks(1)
            self._lists.append(None if tag == "ul" else 1)
        elif tag == "li":
            self._ask_for_breaks(1)
            self._marker = self._item_marker()
        elif tag in _PARAGRAPH:
            self._ask_for_breaks(2)
            if tag == "pre":
                self._pre += 1
        elif tag in _BLOCK:
            self._ask_for_breaks(1)
        elif tag in _CELLS:
            self._cell_gap = bool(self.size) and self._newlines == 0
        elif tag == "a":
            href = next((value for name, value in attrs if name == "href"), None)
            self._anchors.append((href, self.size))

    def handle_endtag(self, tag: str) -> None:
        self._pre_cr = False
        if tag == "head":
            self._in_head = False
            return
        if tag in _SKIPPED:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip or self._in_head:
            return
        if tag in ("ul", "ol"):
            self._ask_for_breaks(1)
            if self._lists:
                self._lists.pop()
            self._marker = ""
        elif tag in _PARAGRAPH:
            self._ask_for_breaks(2)
            if tag == "pre":
                self._pre = max(0, self._pre - 1)
        elif tag in _BLOCK:
            self._ask_for_breaks(1)
            if tag == "li":
                self._marker = ""
        elif tag == "a" and self._anchors:
            href, start = self._anchors.pop()
            if self._links and href is not None:
                self._close_anchor(href.strip(), start)

    def handle_data(self, data: str) -> None:
        self._text(data)

    def _item_marker(self) -> str:
        depth = max(len(self._lists) - 1, 0)
        indent = "  " * depth
        if self._lists and self._lists[-1] is not None:
            number = self._lists[-1] or 1
            self._lists[-1] = number + 1
            return f"{indent}{number}. "
        return f"{indent}{_BULLET}"

    def _close_anchor(self, href: str, start: int) -> None:
        """Print a link's target after its text when the text does not already say it."""
        if not _PRINTABLE_HREF.fullmatch(href):
            return
        shown = self._rope.since(start).strip()
        if not shown:
            return
        bare = href.split(":", 1)[1] if href.lower().startswith(("mailto:", "tel:")) else href
        if shown.rstrip("/") in (href.rstrip("/"), bare.rstrip("/")):
            return
        self._emit(f" ({href})")


# --------------------------------------------------------------------------------------------
# The whitespace passes, a window at a time
# --------------------------------------------------------------------------------------------

#: The text that the passes below work through is cut into windows of this many characters: what
#: they make an object of (a line, a match) lives for one window and is gone, whatever the length
#: of the text.
_WINDOW = 1 << 16


@dataclass(frozen=True, slots=True)
class _Rules:
    """What a :class:`TextTidy` takes off a text. Both sets of rules are the same machine: white
    space between two characters that stay is one run, and the run is written as it is when it holds
    no line end, and otherwise as the line ends it holds (at most two: a blank line) and the white
    space of the line that follows; the run at the start of the text and the run at its end are cut
    off. They differ in what counts as white space and as a line's end, and in the ends."""

    #: What ``str.lstrip`` / ``rstrip`` take off to find where the content of a window starts and
    #: ends: the characters of a run (``None``: every white space character).
    margin: str | None
    #: The white space that ends a line, found only in the middle of a window's content.
    line_end: re.Pattern[str]
    #: A character that ends a line, then the line end: there is something for ``line_end`` to take
    #: off only where this is found, and finding it is several times cheaper than looking for
    #: ``line_end`` (which has to look at every character twice), so the greater part of a text,
    #: which has none, is never looked at by ``line_end``.
    line_end_screen: re.Pattern[str]
    #: The run at the start of the text keeps its last line's white space (it is cut off whole when
    #: False).
    keep_leading: bool
    #: ``"\r\n"`` and ``"\r"`` are line ends; when False a ``"\r"`` is not a character at all.
    carriage_return_is_line_end: bool
    #: ``str.rstrip()`` of what is written, for a text whose content may itself be white space.
    trim_end: bool


#: What :func:`html_to_text` made of the extractor's text before 2-24: a space or tab ends a line,
#: a line holding only those is empty, and the text is cut at both ends (but a space that starts the
#: first line stays). ``"\r"`` is dropped. The last ``rstrip()`` is white space of any kind.
HTML_RULES = _Rules(
    margin=" \t\n",
    line_end=re.compile(r"(?<![ \t])[ \t]++(?=\n)"),
    line_end_screen=re.compile(r"[ \t]\n"),
    keep_leading=True,
    carriage_return_is_line_end=False,
    trim_end=True,
)

#: What :func:`~pyexchangeserver.meetings.plain_text` made of a text: every white space character
#: but the line end ends a line, the line ends are normalised first, and the text is cut at both
#: ends. (``(?<![^\S\n])`` is what keeps a long run of spaces from being tried at every one of its
#: characters: a run is looked at from its first.)
PLAIN_RULES = _Rules(
    margin=None,
    line_end=re.compile(r"(?<![^\S\n])[^\S\n]++(?=\n)"),
    line_end_screen=re.compile(r"[^\S\n]\n"),
    keep_leading=False,
    carriage_return_is_line_end=True,
    trim_end=False,
)


class TextTidy:
    """A text's white space tidied (:class:`_Rules`) as the text is fed to it in pieces of any size.

    This is the reading of "strip each line's trailing white space, make a run of blank lines one,
    cut the ends" that makes no object per line: the lines of 60 MiB of ``ab\\n`` were 20 M strings,
    and the pieces ``re.sub`` makes of such a text as many more. A window of the text is
    cut into its first and last characters of content and what is between them, which is tidied
    with two regular expressions (its white space runs lie wholly inside it); the white space
    before and after is the run that goes on from one window to the next, kept as the number of
    line ends in it (two at most matter) and the white space that follows the last one.

    ``max_bytes`` bounds what is written, in UTF-8: once more than that has been written the
    tidied text is longer than ``max_bytes`` whatever follows (what is written is a prefix of it:
    a run is written only when content follows it), so :attr:`over` is set and the text is not
    read further. Without it the whole text is tidied. ``sink`` takes what is written, in order, in
    place of keeping it (the result is then not kept here: :meth:`text` is of no use, and a text
    whose ``trim_end`` cuts white space that is itself content has not had it cut).
    """

    __slots__ = (
        "_breaks",
        "_bytes",
        "_cr",
        "_max",
        "_out",
        "_rules",
        "_sink",
        "_started",
        "_tail",
        "_tail_chars",
        "_tail_long",
        "over",
    )

    def __init__(
        self,
        rules: _Rules,
        *,
        max_bytes: int | None = None,
        sink: Callable[[str], None] | None = None,
    ) -> None:
        self._rules = rules
        self._max = max_bytes
        self._sink = sink
        self._out: list[str] = []
        #: The UTF-8 length of what has been written (counted only with ``max_bytes``).
        self._bytes = 0
        #: Content has been written: a run before it is the start of the text, not a run between.
        self._started = False
        #: The line ends in the run that waits (two or more are two), and the white space after its
        #: last line end as pieces (all of the run when it holds none); ``_tail_long``: that is
        #: more than ``max_bytes`` already, and not kept.
        self._breaks = 0
        self._tail: list[str] = []
        self._tail_chars = 0
        self._tail_long = False
        #: The last character fed was a "\r" that was written as a line end already.
        self._cr = False
        #: More than ``max_bytes`` has been written.
        self.over = False

    def feed(self, text: str) -> None:
        """Tidy the next piece of the text."""
        if self.over:
            return
        if len(text) <= _WINDOW:
            self._window(text)
            return
        for start in range(0, len(text), _WINDOW):
            self._window(text[start : start + _WINDOW])
            if self.over:
                return

    def text(self) -> str | None:
        """The tidied text of what was fed: None when it is longer than ``max_bytes``. The run at
        the end of the text is not part of it, and is dropped here."""
        if self.over:
            return None
        text = "".join(self._out)
        return text.rstrip() if self._rules.trim_end else text

    def _window(self, x: str) -> None:
        rules = self._rules
        if rules.carriage_return_is_line_end:
            if self._cr and x.startswith("\n"):
                x = x[1:]  # (the "\n" of a "\r\n" that two windows cut in two)
            self._cr = x.endswith("\r")
            if "\r" in x:
                x = x.replace("\r\n", "\n").replace("\r", "\n")
        elif "\r" in x:
            x = x.replace("\r", "")
        if not x:
            return
        margin = rules.margin
        first = len(x) - len(x.lstrip(margin))
        if first == len(x):
            self._pend(x)  # nothing but white space: the run goes on
            return
        last = len(x.rstrip(margin))
        if first:
            self._pend(x[:first])
        self._release()
        core = x[first:last] if (first or last < len(x)) else x
        if rules.line_end_screen.search(core) is not None:
            core = rules.line_end.sub("", core)
        if "\n\n\n" in core:
            core = _BLANK_RUNS.sub("\n\n", core)
        self._write(core)
        self._started = True
        if last < len(x):
            self._pend(x[last:])

    def _pend(self, run: str) -> None:
        """``run`` (white space) goes on the run that waits: it is written if content follows."""
        if not (self._started or self._rules.keep_leading):
            return  # a run at the start of the text, which is cut off whole
        line_end = run.rfind("\n")
        if line_end >= 0:
            self._breaks = min(self._breaks + run.count("\n"), 2)
            run = run[line_end + 1 :]
            self._tail = []
            self._tail_chars = 0
            self._tail_long = False
        if run:
            self._tail_chars += len(run)
            if self._max is not None and self._tail_chars > self._max:
                self._tail = []
                self._tail_long = True  # (it is the text's, if content follows: and too long)
            elif not self._tail_long:
                self._tail.append(run)

    def _release(self) -> None:
        """Content follows the run that waits: write it as a run between two characters is
        written (a run at the start of the text as the rules say), and start another."""
        if self._started:
            if self._tail_long:
                self.over = True
            else:
                self._write("\n" * self._breaks + "".join(self._tail))
        elif self._rules.keep_leading:
            self._write("".join(self._tail))
        self._breaks = 0
        self._tail = []
        self._tail_chars = 0
        self._tail_long = False

    def _write(self, text: str) -> None:
        if not text:
            return
        if self._max is not None:
            width = len(text) if text.isascii() else len(text.encode("utf-8", "surrogatepass"))
            self._bytes += width
            if self._bytes > self._max:
                self.over = True
        if self._sink is not None:
            self._sink(text)
        else:
            self._out.append(text)


@overload
def tidy_plain(text: str, *, max_bytes: None = None) -> str: ...
@overload
def tidy_plain(text: str, *, max_bytes: int) -> str | None: ...
def tidy_plain(text: str, *, max_bytes: int | None = None) -> str | None:
    """``text`` as :func:`~pyexchangeserver.meetings.plain_text` leaves a body: the line ends
    normalised, the white space that ends each line cut off, a run of blank lines made one blank
    line, and the text cut at both ends. None when ``max_bytes`` is given and the result is longer
    than that in UTF-8: the text is then read only as far as it takes to tell."""
    tidy = TextTidy(PLAIN_RULES, max_bytes=max_bytes)
    tidy.feed(text)
    return tidy.text()


# --------------------------------------------------------------------------------------------
# HTML to text
# --------------------------------------------------------------------------------------------

#: Markup is fed to the parser this many characters at a time (so ``limit`` can stop early).
_FEED = 32768

#: The markup's stray "<" are escaped this many characters at a time, when there are any.
_ESCAPE_WINDOW = 1 << 16


def _feed_pieces(markup: str) -> Iterator[str]:
    """The pieces that the parser is fed: ``_STRAY_LT.sub("&lt;", markup)`` cut into :data:`_FEED`
    characters each (the last one shorter), made a window at a time.

    ``re.sub`` makes the whole of the text a list of its pieces: a document of a million ``<``
    that start no tag was a list of two million. So when there are any to escape the markup is
    escaped in windows, and the decision about a ``<`` at the end of one (it is a stray when no
    letter, ``/``, ``!`` or ``?`` follows it) is taken with the character that follows. The pieces
    are the same ones, to the character: the parser is fed what it was always fed, since it may
    not read the same text cut in different places the same.
    """
    if _STRAY_LT.search(markup) is None:
        for start in range(0, len(markup), _FEED):
            yield markup[start : start + _FEED]
        return
    carry = ""  # escaped text not yet fed: fewer than _FEED characters
    size = len(markup)
    for start in range(0, size, _ESCAPE_WINDOW):
        end = min(start + _ESCAPE_WINDOW, size)
        after = markup[end] if end < size else ""
        escaped = _STRAY_LT.sub("&lt;", markup[start:end] + after)
        if after:
            escaped = escaped[: -4 if after == "<" else -1]
        text = carry + escaped if carry else escaped
        cut = len(text) - len(text) % _FEED
        for at in range(0, cut, _FEED):
            yield text[at : at + _FEED]
        carry = text[cut:]
    if carry:
        yield carry


def _read_html(
    markup: str,
    sink: Callable[[str], None],
    *,
    links: bool,
    limit: int | None,
    stop: Callable[[], bool] | None = None,
) -> None:
    """Hand the readable text of ``markup`` to ``sink`` as the parser writes it. ``limit`` stops the
    reading as :func:`html_to_text` says; ``stop`` is asked after each piece the parser is fed, and
    when it says so the reading ends there (the caller no longer wants the text)."""
    extractor = _TextExtractor(links=links)
    for piece in _feed_pieces(markup):
        extractor.feed(piece)
        for chunk in extractor.drain():
            sink(chunk)
        if stop is not None and stop():
            return
        if limit is not None and extractor.size >= limit:
            break
    extractor.close()
    for chunk in extractor.drain(final=True):
        sink(chunk)


def _fallback_text(markup: str) -> str:
    """A plain tag strip of ``markup`` (as ``_STRAY_LT`` has escaped it), for the markup the parser
    cannot digest."""
    stripped = _TAG.sub(" ", _SCRIPT_OR_STYLE.sub("", markup))
    return _BLANK_RUNS.sub("\n\n", html.unescape(stripped).replace("\xa0", " ")).strip()


def html_to_text(markup: str, *, links: bool = True, limit: int | None = None) -> str:
    """The readable plain text of an HTML document or fragment.

    ``<head>``, ``<style>`` and ``<script>`` content never appears; character references are
    decoded; ``<br>`` and the ends of block elements become line breaks (paragraphs a blank line);
    list items get a bullet (or their number); a link whose text is not its address is followed by
    the address in parentheses unless ``links`` is false (the stored preview leaves them out).
    ``limit`` stops reading the markup once that many characters of text have been written (the
    result is then the text of the start of the document, a little over ``limit`` long), which
    is all a preview needs from a large message.
    Never raises: input the parser cannot digest falls back to a plain tag strip.
    """
    if not markup:
        return ""
    try:
        tidy = TextTidy(HTML_RULES)
        _read_html(markup, tidy.feed, links=links, limit=limit)
        text = tidy.text()
        assert text is not None  # (no max_bytes: it is never over)
        return text
    except Exception:  # an HTML parser fault must never cost a message its body
        return _fallback_text(_STRAY_LT.sub("&lt;", markup))


@overload
def html_plain_text(markup: str, *, max_bytes: None = None) -> str: ...
@overload
def html_plain_text(markup: str, *, max_bytes: int) -> str | None: ...
def html_plain_text(markup: str, *, max_bytes: int | None = None) -> str | None:
    """``tidy_plain(html_to_text(markup))``: an HTML body as plain text for an invite's description
    or a comment (:func:`~pyexchangeserver.meetings.plain_text`), without the text between the two
    steps in memory.

    The text of the markup flows through both tidies as the parser writes it. With ``max_bytes``
    the markup is read only as far as it takes to tell that the plain text is longer than that, and
    the result is then None: the text a document has written when it passes ``max_bytes`` is the
    start of the plain text, whatever the rest of the document is, so the answer is never wrong
    (a document of tens of MiB that writes a few characters is read to its end: what bounds the
    work is the markup, as it always was).
    """
    if not markup:
        return ""
    plain = TextTidy(PLAIN_RULES, max_bytes=max_bytes)
    try:
        html_text = TextTidy(HTML_RULES, sink=plain.feed)
        _read_html(markup, html_text.feed, links=True, limit=None, stop=lambda: plain.over)
    except Exception:  # (as html_to_text: the fallback's text goes through the same tidy)
        plain = TextTidy(PLAIN_RULES, max_bytes=max_bytes)
        plain.feed(_fallback_text(_STRAY_LT.sub("&lt;", markup)))
    return plain.text()


_LINE_END = re.compile(r"\r\n|\r|\n")
_SPACE_RUN = re.compile(r" {2,}")
_LEADING_SPACE = re.compile(r"(?m)^ ")


def text_to_html(text: str, *, document: bool = True) -> str:
    """A plain-text body as HTML that renders the same.

    The text is escaped, each line break becomes ``<br>`` and runs of spaces (indentation,
    ASCII tables) and tabs are kept with non-breaking spaces. By default the result is a document
    (inside ``<html><body>``); ``document=False`` is the bare fragment, for a field that is HTML
    by contract already (a reply message): a text with no line break and no run of spaces comes
    out as the plain escaped text, so what a client sent is what it reads back.
    """
    escaped = html.escape(text, quote=False)
    escaped = _SPACE_RUN.sub(lambda m: " " + "&nbsp;" * (len(m.group()) - 1), escaped)
    escaped = _LEADING_SPACE.sub("&nbsp;", escaped).replace("\t", "&nbsp;" * 4)
    body = _LINE_END.sub("<br>\r\n", escaped)
    return f"<html><body>{body}</body></html>" if document else body
