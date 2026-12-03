"""A linear look at untrusted HTML before the sanitizer parses it.

``nh3`` (html5ever) is fast on ordinary mail and super-linear on a few shapes that cost an attacker
nothing to send. Unclosed nesting makes some start tags walk the whole stack of open elements
(95 KB of ``<i title=k>`` takes over a second, 250 KB takes seconds), and formatting elements that
are still "active" when their parent closes are re-opened inside every later element, so
``<p><i title=k>`` repeated N times builds N*N/2 elements (18 KB of markup comes out as 9 MB, 100 KB
as a quarter of a gigabyte). The call cannot be cancelled and runs on the web's four worker threads,
beside EAS and EWS. Browsers cap this (Chrome stops nesting at 512); the sanitizer does not.

:func:`check` walks the markup once, in time linear in its size, keeping an approximate model of the
tree builder's stack of open elements and its list of active formatting elements, and says whether
the sanitizer may be given the markup. The caller shows a plain-text rendering instead when it may
not (:func:`pyexchangeserver.web.apps.mail.sanitize.clean_html`).

The model follows the HTML5 tree-construction rules for what moves the stack: implied closes
(``p``, ``li``, ``dd``/``dt``, ``option``, table rows and cells, ``rb``/``rt``), scope boundaries
(``table``, ``td``, ``th``, ``caption``, ``object``, ``applet``, ``marquee``), the "special"
elements that make an end tag for an inline element do nothing, ``</body>`` and ``</html>`` (which
pop nothing), ``</form>`` (which takes the form off the stack and leaves what is inside open), table
parts outside a table (dropped), the adoption agency's effect on the stack, and the list of active
formatting elements with its markers, its "three equal entries" rule and the copies of closed
elements that text or the next inline start tag opens again. Where it cannot be sure it errs
towards keeping an element open. Comments, bogus comments and the contents of ``script``, ``style``,
``textarea``, ``title``, ``xmp``, ``iframe``, ``noembed``, ``noframes`` and ``noscript`` are skipped
as the tokenizer skips them. What it cannot follow soundly (``svg``, ``math``, ``template``,
``select``, ``frameset``, ``<![CDATA[``, a ``script`` that opens a comment and a second ``script``
inside it) is reported as unsupported; that only matters in documents with more than
:data:`MAX_DEPTH` ``<`` characters, because a document with fewer cannot nest deeper than that
however it is parsed.

``tests/web/test_htmlguard.py`` holds the model to the real parser: random tag soup and repeated
fragments are sanitized with every tag allowed, and the nesting that comes out must never exceed
what the model said by more than the empty ``<p>`` a stray ``</p>`` makes.

Budgets, each tripped on the first tag past it:

* depth: open elements plus the copies the next tag would open again;
* tags: start and end tags together;
* work: the sum of that depth over every tag, which is what the sanitizer's cost grows with;
* reopened: copies of formatting elements actually opened again (each is an element for html5ever).
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass

#: The deepest nesting accepted (open elements plus active formatting entries). Chrome's parser
#: stops at 512, so a message that needs more renders badly everywhere anyway.
MAX_DEPTH = 512
#: The most start and end tags in one document.
MAX_TAGS = 100_000
#: The most ``sum(depth)`` over the tags. About 50 ns of sanitizer time per unit, so a second.
MAX_WORK = 8_000_000
#: The most formatting elements opened again (copies the parser makes of unclosed ones). Each costs
#: the sanitizer several microseconds.
MAX_REOPENED = 50_000


def _names(words: str) -> frozenset[str]:
    return frozenset(words.split())


_WS = "\t\n\f\r "
# One tag: ``<``, an optional ``/``, a name, and the attribute list up to its ``>``, written as the
# tokenizer reads it (attribute values quote only after ``=``; a stray quote elsewhere is part of a
# name). Possessive throughout, so a tag that never ends fails in one pass instead of backtracking.
_TAG = re.compile(
    rf"(/?)([A-Za-z][^{_WS}/>]*+)"
    rf"((?:[{_WS}/]++"
    rf"|[^{_WS}/>][^{_WS}/>=]*+"
    rf"(?:[{_WS}]*+=[{_WS}]*+(?:\"[^\"]*+\"|'[^']*+'|[^{_WS}>\"'][^{_WS}>]*+|(?=>))"
    rf"|(?![{_WS}]*+=)))*+)>"
)
_COMMENT_END = re.compile(r"--!?>")
_SCRIPT_REOPEN = re.compile(r"<script(?=[\t\n\f\r />])", re.IGNORECASE | re.ASCII)

_VOID = _names(
    "area base basefont bgsound br col embed frame hr image img input keygen link meta param "
    "source track wbr"
)
#: Elements whose content is text to the tokenizer (script data, RAWTEXT, RCDATA).
_RAW = _names("script style textarea title xmp iframe noembed noframes noscript")
_RAW_END = {name: re.compile(rf"</{name}(?=[{_WS}/>])", re.IGNORECASE | re.ASCII) for name in _RAW}
#: Foreign content, templates and form controls: modes the stack model does not follow.
_UNSUPPORTED = _names("svg math template select frameset")
#: Start tags that only merge attributes into elements the fragment already has.
_MERGED = _names("html head body")

_FORMATTING = _names("a b big code em font i nobr s small strike strong tt u")
_HEADINGS = _names("h1 h2 h3 h4 h5 h6")
#: Scope boundaries ("has an element in scope"); each also puts a marker in the formatting list.
_BOUNDARY = _names("applet caption marquee object table td th")
_MARKER = _BOUNDARY - {"table"}
#: The "special" category, as far as it can be on the stack here.
_SPECIAL = (
    _BOUNDARY
    | _HEADINGS
    | _names(
        "address article aside blockquote button center colgroup dd details dir div dl dt fieldset "
        "figcaption figure footer form header hgroup li listing main menu nav ol p pre search "
        "section summary tbody tfoot thead tr ul"
    )
)
#: Special elements an ``<li>`` or ``<dd>`` start tag looks through to find its predecessor.
_LOOK_THROUGH = _names("address div p")
#: End tags that close their element when it is in scope, whatever is open inside it.
_BLOCK_END = _names(
    "address applet article aside blockquote button center details dialog dir div dl fieldset "
    "figcaption figure footer header hgroup listing main marquee menu nav object ol pre "
    "search section summary ul"
)
#: Start tags that close an open ``p`` (in button scope).
_CLOSES_P = _HEADINGS | _names(
    "address article aside blockquote center details dialog dir div dl fieldset figcaption "
    "figure footer form header hgroup hr listing main menu nav ol p pre search section summary "
    "table ul xmp"
)
#: Start tags that do not open copies of the closed formatting elements first (the block-level
#: ones, list items, table parts and the head-ish ones); every other start tag does, and so does
#: any text.
_NO_REOPEN = (
    (_CLOSES_P - {"xmp"})
    | _names("li dd dt rb rt rp rtc param source track base link meta basefont bgsound frame")
    | _RAW
)
_CELLS = _names("td th")
_CELLS_CAPTION = _names("td th caption")
_ROW_GROUPS = _names("tbody thead tfoot")
_TABLE_PARTS = _CELLS | _ROW_GROUPS | _names("tr caption colgroup")
_RUBY = _names("rb rt rp rtc")
#: The elements whose end tags may be left out wherever they stand.
_IMPLIED_END = _names("dd dt li optgroup option p rb rp rt rtc")

# What the model keeps for each special element, in one lookup.
_F_LOOK = 1  # an <li> start tag stops at it
_F_BOUND = 2  # a scope boundary
_F_MARK = 4  # a boundary that also puts a marker in the formatting list
_FLAGS = {
    name: (_F_LOOK if name not in _LOOK_THROUGH else 0)
    | (_F_BOUND if name in _BOUNDARY else 0)
    | (_F_MARK if name in _MARKER else 0)
    for name in _SPECIAL
}
#: Start tags the model treats in some way of their own; the rest are just opened.
_RULED = (
    _MERGED
    | _UNSUPPORTED
    | _CLOSES_P
    | _RAW
    | _TABLE_PARTS
    | _RUBY
    | _names("li dd dt button a nobr option optgroup plaintext")
)


@dataclass(frozen=True, slots=True)
class Shape:
    """What :func:`scan` found."""

    #: Whether the sanitizer may be given the markup.
    ok: bool
    #: Why not: ``depth``, ``tags``, ``work`` or ``unsupported``; ``""`` when ``ok``.
    reason: str
    #: The greatest depth reached (open elements plus active formatting entries).
    depth: int
    #: Start and end tags seen.
    tags: int
    #: ``sum(depth)`` over the tags.
    work: int


class _UnsupportedError(Exception):
    """The markup uses something the model does not follow."""


def _tags(text: str) -> Iterator[tuple[bool, str, str, bool]]:
    """The start and end tags of ``text`` as ``(closing, lower-case name, attributes, text)``, in
    the tokenizer's reading: comments, bogus comments and raw-text elements' contents are skipped,
    and a tag or comment that never ends swallows the rest of the document. ``text`` says whether
    any characters lie between this tag and the one before it (text makes the parser open copies
    of the formatting elements that were closed under it)."""
    find = text.find
    match_tag = _TAG.match
    i = 0
    last = 0  # where the previous tag, comment or raw-text element ended
    while True:
        i = find("<", i)
        if i < 0:
            return
        found = match_tag(text, i + 1)
        if found is None:
            following = text[i + 1 : i + 2]
            if following == "!":
                if text.startswith("--", i + 2):
                    # a comment ends at --> or --!>, or at once for <!--> and <!--->
                    if text.startswith(">", i + 4):
                        i += 5
                    elif text.startswith("->", i + 4):
                        i += 6
                    else:
                        end = _COMMENT_END.search(text, i + 4)
                        if end is None:
                            return
                        i = end.end()
                    continue
                if text.startswith("[CDATA[", i + 2):
                    raise _UnsupportedError  # a CDATA section in foreign content, else a comment
                following = "?"  # <!DOCTYPE ...> and the like: a bogus comment
            if following == "?":
                end = find(">", i + 2)
                if end < 0:
                    return
                i = end + 1
            elif following == "/":
                after = text[i + 2 : i + 3]
                if after == ">":
                    i += 3  # </> is dropped
                elif not after or (after.isascii() and after.isalpha()):
                    return  # an end tag that never ends: the rest of the document is lost in it
                else:
                    end = find(">", i + 2)  # </ and a non-letter: a bogus comment
                    if end < 0:
                        return
                    i = end + 1
            elif following.isascii() and following.isalpha():
                return  # a start tag that never ends
            else:
                i += 1  # a < that is only text
            continue
        has_text = i > last
        i = found.end()
        closing, name, tail = found.groups()
        # a non-ASCII name is no HTML element, whatever lower() would make of it
        name = name.lower() if name.isascii() else "-"
        yield bool(closing), name, tail, has_text
        last = i
        if closing:
            continue
        if name in _RAW:
            end = _RAW_END[name].search(text, i)
            if end is None:
                return  # the rest of the document is this element's text
            if name == "script":
                opened = text.find("<!--", i, end.start())
                if opened >= 0 and _SCRIPT_REOPEN.search(text, opened, end.start()):
                    raise _UnsupportedError  # script data "double escaped"
            closer = match_tag(text, end.start() + 1)
            if closer is None:
                return
            i = last = closer.end()
        elif name == "plaintext":
            return


class _Entry:
    """One element in the list of active formatting elements."""

    __slots__ = ("alive", "index", "key", "name", "run")

    def __init__(self, name: str, key: str, run: _Run, index: int) -> None:
        self.name = name
        self.key = key  # its attributes as written: what "equal" compares
        self.run = run
        #: Its position on the stack of open elements; -1 once it has been popped, when the next
        #: start tag has to open a copy of it again.
        self.index = index
        self.alive = True


class _Run:
    """The list of active formatting elements between two markers, with the entries whose
    element has been popped (they come back when the next start tag "reconstructs" the list)."""

    __slots__ = ("by_name", "closed", "orphans", "pending", "same")

    def __init__(self) -> None:
        self.by_name: dict[str, list[_Entry]] = {}
        self.same: dict[tuple[str, str], deque[_Entry]] = {}
        self.orphans: list[_Entry] = []  # in the order they were popped; may hold dead ones
        self.pending = 0  # how many of them are alive: what re-opening would put on the stack
        self.closed = False  # cleared: its elements are forgotten

    def add(self, name: str, key: str, index: int) -> _Entry:
        entry = _Entry(name, key, self, index)
        same = self.same.setdefault((name, key), deque())
        if len(same) >= 3:
            self._kill(same.popleft())  # the oldest of four equal entries goes
        same.append(entry)
        self.by_name.setdefault(name, []).append(entry)
        return entry

    def newest(self, name: str) -> _Entry | None:
        found = self.by_name.get(name)
        while found:
            if found[-1].alive:
                return found[-1]
            found.pop()
        return None

    def remove(self, entry: _Entry) -> None:
        """Remove the newest entry of its name (so the newest of its kind)."""
        self.same[(entry.name, entry.key)].pop()
        self._kill(entry)

    def _kill(self, entry: _Entry) -> None:
        entry.alive = False
        if entry.index < 0:
            self.pending -= 1


class _Model:
    """The stack of open elements and the formatting list, O(1) per step: every name keeps its
    positions on the stack, and so do the boundaries and the special elements, so "the nearest
    ``x`` with no boundary above it" is a comparison, not a walk."""

    def __init__(self) -> None:
        self.stack: list[str] = []
        self.refs: list[_Entry | None] = []  # the formatting entry of each stack element
        self.where: dict[str, list[int]] = {}  # name -> its positions on the stack, ascending
        self.bounds: list[int] = []  # positions of the scope boundaries
        self.specials: list[int] = []  # ... of the special elements
        self.looks: list[int] = []  # ... of the special elements an <li> start tag stops at
        self.scopes = [_Run()]
        #: Copies of formatting elements opened again so far (the "reconstruct" step).
        self.reopened = 0

    @property
    def depth(self) -> int:
        """The stack, and the copies the next start tag would add to it."""
        return len(self.stack) + self.scopes[-1].pending

    def nearest(self, name: str) -> int:
        found = self.where.get(name)
        return found[-1] if found else -1

    @property
    def floor(self) -> int:
        """The position of the innermost scope boundary (0 when there is none): an element at or
        above it is in scope."""
        return self.bounds[-1] if self.bounds else 0

    def pop_to(self, index: int) -> None:
        """Pop every element from position ``index`` up."""
        stack, refs, where = self.stack, self.refs, self.where
        while len(stack) > index:
            name = stack.pop()
            where[name].pop()
            entry = refs.pop()
            if entry is not None:
                if entry.alive and not entry.run.closed:
                    entry.index = -1  # still listed, no longer open
                    entry.run.orphans.append(entry)
                    entry.run.pending += 1
            else:
                flags = _FLAGS.get(name)
                if flags is not None:
                    self.specials.pop()
                    if flags & _F_LOOK:
                        self.looks.pop()
                    if flags & _F_BOUND:
                        self.bounds.pop()

    def clear_run(self) -> None:
        """ "Clear the list of active formatting elements up to the last marker", which only a few
        end tags (``td``, ``th``, ``caption``, ``object``, ``applet``, ``marquee``) and the closing
        of a cell do. Popping a marker's element any other way leaves the marker in the list."""
        self.scopes[-1].closed = True
        if len(self.scopes) > 1:
            self.scopes.pop()
        else:
            self.scopes[0] = _Run()

    def _put(self, name: str, entry: _Entry | None) -> None:
        self.where.setdefault(name, []).append(len(self.stack))
        self.stack.append(name)
        self.refs.append(entry)

    def push(self, name: str, tail: str = "") -> None:
        flags = _FLAGS.get(name)
        if flags is not None:
            index = len(self.stack)
            self.specials.append(index)
            if flags & _F_LOOK:
                self.looks.append(index)
            if flags & _F_BOUND:
                self.bounds.append(index)
                if flags & _F_MARK:
                    self.scopes.append(_Run())
            self._put(name, None)
        elif name in _FORMATTING:
            self._put(name, self.scopes[-1].add(name, tail.strip(), len(self.stack)))
        else:
            self._put(name, None)

    def reconstruct(self) -> None:
        """Open copies of the formatting elements that were popped but are still listed."""
        run = self.scopes[-1]
        if not run.pending:
            return
        for entry in run.orphans:
            if entry.alive and entry.index < 0:
                entry.index = len(self.stack)
                self._put(entry.name, entry)
                self.reopened += 1
        run.orphans.clear()
        run.pending = 0

    def close_p(self) -> None:
        """Close a ``<p>`` in button scope (no boundary and no ``<button>`` above it)."""
        q = self.nearest("p")
        if q >= max(self.floor, self.nearest("button")):
            self.pop_to(q)

    def _end_formatting(self, name: str) -> None:
        run = self.scopes[-1]
        entry = run.newest(name)
        if entry is None:
            self._end_other(name)
            return
        q = entry.index
        if q < 0:
            run.remove(entry)  # listed but not open: the entry goes, the stack is left alone
        elif q >= self.floor and not (self.specials and self.specials[-1] > q):
            run.remove(entry)
            self.pop_to(q)
        # else a block sits above it (the adoption agency rebuilds around it) or it is out of
        # scope: nothing is credited

    def _end_other(self, name: str) -> None:
        q = self.nearest(name)
        if q >= 0 and not (self.specials and self.specials[-1] > q):
            self.pop_to(q)

    def end(self, name: str) -> None:
        stack = self.stack
        if stack and stack[-1] == name and self.refs[-1] is None:
            self.pop_to(len(stack) - 1)  # the common case: the element that is open closes
            if name in _MARKER:
                self.clear_run()
            return
        nearest = self.nearest
        if name in _MERGED or name == "br":
            return
        if name == "p":
            self.close_p()
        elif name == "form":
            # </form> ends the implied-end elements at the top, then takes the form off the stack
            # and leaves what is open inside it open
            if nearest("form") >= self.floor:
                while self.stack and self.stack[-1] in _IMPLIED_END:
                    self.pop_to(len(self.stack) - 1)
                if self.stack and self.stack[-1] == "form":
                    self.pop_to(len(self.stack) - 1)
        elif name in _BLOCK_END or name == "dd" or name == "dt":
            q = nearest(name)
            if q >= self.floor:
                self.pop_to(q)
                if name in _MARKER:
                    self.clear_run()
        elif name == "li":
            if (q := nearest("li")) >= max(self.floor, nearest("ol"), nearest("ul")):
                self.pop_to(q)
        elif name in _HEADINGS:
            if (q := max(nearest(h) for h in _HEADINGS)) >= self.floor:
                self.pop_to(q)
        elif name in _FORMATTING:
            self._end_formatting(name)
        elif name == "table":
            if (q := nearest("table")) >= 0:
                closes_cell = max(nearest(c) for c in _CELLS_CAPTION) > q
                self.pop_to(q)
                if closes_cell:
                    self.clear_run()
        elif name in _TABLE_PARTS:
            if (q := nearest(name)) > nearest("table"):
                closes_cell = max(nearest(c) for c in _CELLS_CAPTION) >= q
                self.pop_to(q)
                if closes_cell:
                    self.clear_run()
        else:
            self._end_other(name)

    def start(self, name: str, tail: str) -> None:  # noqa: C901 - one branch per rule
        if name not in _RULED and not (self.stack and self.stack[-1] == "colgroup"):
            self.reconstruct()
            if name not in _VOID:
                self.push(name, tail)
            return
        nearest = self.nearest
        if name in _MERGED:
            return
        if name in _UNSUPPORTED:
            raise _UnsupportedError
        if self.stack and self.stack[-1] == "colgroup" and name not in _VOID:
            self.pop_to(len(self.stack) - 1)  # anything but <col> ends a column group
        if name in _CLOSES_P:
            if name == "table":
                # a table directly inside a table (not in a cell or caption) closes it first
                table = nearest("table")
                if table >= 0 and max(nearest(c) for c in _CELLS_CAPTION) < table:
                    self.pop_to(table)
            self.close_p()
            if name in _HEADINGS and self.stack and self.stack[-1] in _HEADINGS:
                self.pop_to(len(self.stack) - 1)
        elif name == "li" or name == "dd" or name == "dt":
            q = nearest("li") if name == "li" else max(nearest("dd"), nearest("dt"))
            if q >= (self.looks[-1] if self.looks else 0):
                self.pop_to(q)
            self.close_p()
        elif name == "button":
            if (q := nearest("button")) >= self.floor:
                self.pop_to(q)
        elif name == "a" or name == "nobr":
            if self.scopes[-1].newest(name) is not None:
                self._end_formatting(name)
        elif name == "option" or name == "optgroup":
            if self.stack and self.stack[-1] == "option":
                self.pop_to(len(self.stack) - 1)
        elif name in _RUBY:
            if nearest("ruby") >= self.floor:  # in a <ruby>, these end the ones before them
                while self.stack and self.stack[-1] in _IMPLIED_END:
                    self.pop_to(len(self.stack) - 1)
        elif name in _TABLE_PARTS:
            table = nearest("table")
            if table < 0:
                return  # outside a table the parser drops them
            if (cell := max(nearest(c) for c in _CELLS_CAPTION)) > table:
                self.pop_to(cell)  # an open cell or caption is closed first
                self.clear_run()
            if name in _CELLS:
                self._open_row(table)
            elif name == "tr":
                self._open_row_group(table)
            else:
                self.pop_to(table + 1)  # a row group, caption or colgroup: back to the table
            self.push(name)
            return
        if name in _RAW or name == "plaintext":
            return  # its content is text; <xmp> closed the paragraph above
        if name not in _NO_REOPEN:
            self.reconstruct()
        if name not in _VOID:
            self.push(name, tail)

    def _open_row_group(self, table: int) -> None:
        """Make ``<tr>`` land in a row group of ``table`` (closing the open row, adding a
        ``<tbody>`` the markup left out)."""
        group = max(self.nearest(g) for g in _ROW_GROUPS)
        if group > table:
            self.pop_to(group + 1)
        else:
            self.pop_to(table + 1)
            self.push("tbody")

    def _open_row(self, table: int) -> None:
        """Make ``<td>`` land in a row of ``table`` (closing the open one, adding the ``<tr>`` and
        ``<tbody>`` the markup left out)."""
        row = self.nearest("tr")
        if row > table:
            self.pop_to(row + 1)
            return
        self._open_row_group(table)
        self.push("tr")


def scan(markup: str) -> Shape:
    """Walk ``markup`` once and report its shape (see the module docstring). Stops at the first
    budget it breaks, so the cost is bounded by the budgets, not by the size."""
    model = _Model()
    start, end, reconstruct = model.start, model.end, model.reconstruct
    stack, scopes = model.stack, model.scopes
    tags = work = peak = 0
    try:
        for closing, name, tail, has_text in _tags(markup):
            tags += 1
            if has_text:
                reconstruct()
            if closing:
                end(name)
            else:
                start(name, tail)
            depth = len(stack) + scopes[-1].pending
            work += depth + 1
            if depth > peak:
                peak = depth
                if depth > MAX_DEPTH:
                    return Shape(False, "depth", peak, tags, work)
            if work > MAX_WORK or model.reopened > MAX_REOPENED:
                return Shape(False, "work", peak, tags, work)
            if tags > MAX_TAGS:
                return Shape(False, "tags", peak, tags, work)
    except _UnsupportedError:
        return Shape(False, "unsupported", max(peak, model.depth), tags, work)
    return Shape(True, "", peak, tags, work)


def check(markup: str) -> Shape:
    """:func:`scan`, except that markup with no more than :data:`MAX_DEPTH` ``<`` characters is
    accepted unseen: every element starts with one, so it cannot nest deeper than that."""
    count = markup.count("<")
    if count <= MAX_DEPTH:
        return Shape(True, "", 0, count, 0)
    return scan(markup)
