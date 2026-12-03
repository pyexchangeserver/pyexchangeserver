"""One reading per message.

A send used to read the whole message again at every step that wanted something out of it: the
header and structure check, the look for "is it a message at all", the recipients, the envelope, the
reading of the copy that is stored (``parse_message``) and the iMIP probes (``read_calendar``) of
it, and a winmail.dat's bytes: four to six parses of a message of megabytes, which is most of a
large send's CPU. Now the message is read ONCE, by :meth:`MessageReading.of`, and that reading is
what every step takes its answer from.

**What a reading is.** The :class:`~pyexchangeserver.content.mime.ParsedMessage` of the message
(what ``parse_message`` makes of it), the calendar parts of its tree (what ``read_calendar`` walks
for), and what a copy of the message shares with it (:class:`~pyexchangeserver.content.mime.
BodyFacts`). The tree itself is let go of when the read ends: it is lean, each attachment decoded as
the parser finished it, so a reading costs what the message decodes to.

**What a copy of the message is.** A send changes the header block of its message and not its
body: the identity gate its From and Sender, the Bcc strip, the Date and Message-ID stamps, the
threading stamp (:mod:`~pyexchangeserver.content.headeredit`), and inbound mail its trace headers.
A copy that differs from the message that was read in its header block only has the same body,
attachments and calendar, and its own header fields. :meth:`MessageReading.reading_of` gives that
reading, from the copy's own final header block (the fields of each copy
come from its own bytes) and what the first reading kept, without reading the body again. It
returns None where it cannot show that the bytes are the same message with another header block
(the body is not the same bytes: the line ends were made CRLF, or the message was composed again; a
``Content-*`` field changed; a header word had to be defanged), and then the copy is read in full,
as it always was, and the read is counted in the journal.

**The check on the way.** Given ``limits``, the read is also the ingress check of the message
(:func:`~pyexchangeserver.content.headerguard.parse_checked`): the same errors at the same limits
as ``limits.check``, from the parse that builds the tree, where the check was a parse of its own.
(Two differences from it were judged in the decision log: a boundary only the readers of the
server find is counted, and a field ``compat32`` cannot read is accepted as the readers read it.
Where the readers might count otherwise than ``compat32``, the check of ``compat32`` is made as
well, and what it refuses is refused with its error.)

**A message whose header words were defanged** is read the old way: ``parsed`` from the tree of the
defanged words, as
``parse_message`` always made it, and the iMIP answers and whether it is automatic mail from the
bytes as received. The
tree of the defanged words reads some of those differently (an ``Auto-Submitted`` of ``no`` and a
NUL, the name of a part), and the earlier code answered them from ``raw``. It is recorded
once, by the read that defanged (``TreeReading.defanged``), and the message is then read once more
for the answers: a message that is rare, for an answer that is not. **The TNEF entity is not one of
them**: a message that is one winmail.dat is dropped from ``parsed``'s attachments by
the tree of the defanged words, so it is that tree that has the entity to stand in for it
(:meth:`MessageReading.top_tnef`, :func:`~pyexchangeserver.content.mime.is_tnef_entity`).

**The attachments are read as their lines arrive.** The read of a message of megabytes takes each
run of base64 lines out of the stream the parser is given and decodes it there, a piece at a time
(:class:`~pyexchangeserver.content.headerguard._Runs`): an attachment costs its bytes, where it cost
a line object for each of its lines, the text of the part and the copies the decode made (3.6 x a
message of one large file at the peak, 1.5 x now).

**The skeleton.** A send that writes another message of the one it read (the web's: a plain-text
part before the HTML one) has the read keep what it took out of the stream
(``keep``, :class:`~pyexchangeserver.content.headerguard.Skeleton`): the message as the parser was
given it, a token for each run, and the bytes of every attachment. The new message is made of that,
small, and written from it with the attachments' lines put back
(:meth:`~pyexchangeserver.content.headerguard._Runs.fill`), and its reading is the read of the
skeleton as it was written (:meth:`MessageReading.of_skeleton`): the draft is parsed once for its
check, its decision and its wire message, and the attachments are read once.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from email.message import EmailMessage

from .headerguard import HeaderLimits, RunsError, Skeleton
from .imip import CalendarReading, calendar_parts, is_automatic, read_calendar_parts
from .mime import (
    BodyFacts,
    ParsedAttachment,
    ParsedMessage,
    parse_header_block,
    read_skeleton,
    read_tree,
    reproject,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Calendar:
    """The calendar parts of a message as :func:`~pyexchangeserver.content.imip.calendar_parts`
    finds them, and the answers read from each so far. Shared by every copy of the message: its
    dicts are the reading's own and nothing changes them. ``error`` is what the walk raised, if it
    did: it is raised where the answers are asked for, which is where ``read_calendar`` raised
    it."""

    texts: tuple[tuple[str, str], ...]
    memo: dict[str, dict[str, str]]
    error: BaseException | None = None


@dataclass(frozen=True, slots=True)
class _Visited:
    """What a read makes of the tree while it is alive: its calendar parts and whether the message
    is itself automatic mail (a bounce, ``Auto-Submitted``)."""

    calendar: _Calendar
    automatic: bool


def _visit(tree: EmailMessage) -> _Visited:
    try:
        return _Visited(_Calendar(calendar_parts(tree), {}), is_automatic(tree))
    except Exception as exc:  # noqa: BLE001 - raised again where the answers are asked for
        return _Visited(_Calendar((), {}, exc), False)


class MessageReading:
    """The reading of one message's bytes: made by :meth:`of`, shared by every step that needs more
    of the message than its header block, and by every copy that differs only in that
    (:meth:`reading_of`). Plain data: nothing in it is changed after it is made, and the tree it
    was made from is gone."""

    __slots__ = ("_calendar", "_defanged", "_facts", "_skeleton", "_top", "automatic", "parsed")

    def __init__(
        self,
        parsed: ParsedMessage,
        facts: BodyFacts | None,
        calendar: _Calendar,
        automatic: bool,
        skeleton: Skeleton | None = None,
        defanged: bool = False,
        top: ParsedAttachment | None = None,
    ) -> None:
        #: What ``parse_message`` makes of the bytes this is the reading of.
        self.parsed = parsed
        self._facts = facts
        self._calendar = calendar
        #: Whether these bytes are themselves automatic mail (the extractors read nothing of it).
        self.automatic = automatic
        self._skeleton = skeleton
        #: The header words of these bytes had to be defanged (see :meth:`of`).
        self._defanged = defanged
        #: The message as one TNEF attachment, when it is one TNEF entity (:meth:`top_tnef`).
        self._top = top

    @classmethod
    def of(
        cls,
        raw: bytes,
        *,
        limits: HeaderLimits | None = None,
        shareable: bool = True,
        keep: bool = False,
    ) -> MessageReading:
        """Read ``raw`` once. With ``limits`` it is also the ingress check of ``raw``
        (:class:`~pyexchangeserver.content.headerguard.MessageLimitError` is raised as
        ``limits.check(raw)`` raises it). ``shareable`` False skips what a copy would need to be
        shown to be the same message (its body hashed): for a reading no copy will be made from.
        ``keep``: the skeleton of the message is kept (:meth:`take_skeleton`), for a send that
        writes another message of it.

        **A message whose header words had to be defanged** (a word that decodes to a line break,
        NUL or another control character: rare) is read the old way, which
        is the reading of two sets of bytes. ``parsed`` is the reading of the words defanged
        (``parse_message``). What the iMIP answers say (:meth:`calendar`) and whether it is
        automatic mail are about the bytes as received, which are read again for them
        (:func:`~pyexchangeserver.content.mime.read_tree` visits the tree of ``raw`` itself): they
        are not about the defanged words, which read as other text. No copy of it is read from it,
        and no skeleton is kept (:meth:`reading_of`, :meth:`take_skeleton`). What :meth:`top_tnef`
        makes of it is NOT about the bytes as received: see there."""
        read = read_tree(raw, limits=limits, visit=_visit, facts=shareable, keep=keep)
        visited: _Visited = read.visited
        return cls(
            read.parsed,
            read.facts,
            visited.calendar,
            visited.automatic,
            read.skeleton,
            read.defanged,
            read.top,
        )

    @classmethod
    def of_skeleton(cls, skeleton: Skeleton, written: bytes, wire: bytes) -> MessageReading | None:
        """The reading of ``wire``, a message written from ``skeleton`` (``written`` is the skeleton
        as it was written out, small): read from that, and not from ``wire``, with the bytes of the
        attachments the skeleton's runs hold. What ``of(wire)`` makes. None where that cannot be
        shown (header words that had to be defanged)."""
        try:
            read = read_skeleton(written, skeleton.runs, wire, visit=_visit, facts=True)
        except RunsError:
            return None  # (it cannot happen: the wire message is read whole, where it is needed)
        if read is None:
            return None
        visited: _Visited = read.visited
        return cls(read.parsed, read.facts, visited.calendar, visited.automatic, top=read.top)

    def take_skeleton(self) -> Skeleton | None:
        """The skeleton this reading kept, which it no longer holds."""
        skeleton, self._skeleton = self._skeleton, None
        return skeleton

    def reading_of(self, raw: bytes) -> MessageReading | None:
        """The reading of ``raw``, a copy of the message this reads that differs from it in its
        header block only: the header fields of ``raw`` and everything else of this reading. None
        when ``raw`` is not shown to be that message (see the module docstring), this reading was
        made unshareable, or it is the reading of a message whose header words were defanged (a
        copy of it is read in full, as the earlier code read every copy)."""
        if self._facts is None or self._defanged:
            return None
        done = reproject(self._facts, self.parsed, raw)
        if done is None:
            return None
        parsed, head = done
        # (the TNEF entity is the body of the message and its Content-* fields, which are the same)
        return MessageReading(
            parsed, self._facts, self._calendar, is_automatic(head), top=self._top
        )

    def calendar(self) -> CalendarReading:
        """The five iMIP answers about these bytes (:func:`~pyexchangeserver.content.imip.
        read_calendar`): from the calendar parts the read kept, nothing parsed."""
        if self._calendar.error is not None:
            raise self._calendar.error
        return read_calendar_parts(self._calendar.texts, self.automatic, self._calendar.memo)

    def top_tnef(self, raw: bytes) -> ParsedAttachment | None:
        """The whole message as a TNEF attachment when it is one TNEF entity
        (:func:`~pyexchangeserver.content.mime.is_tnef_entity`), from the payload the read decoded;
        else None. ``raw`` is these bytes or a copy of them (the signature of the finders that
        ``unwrap_note_tnef`` takes), and is not read: the entity is the reading's.

        It is the entity that the reading's ``parsed`` leaves out of its attachments for this very
        message, so that there is none the reading dropped and this does not return (a message
        dropped as a winmail.dat because the tree of its defanged header words
        read that name, and not found by ``top_level_tnef`` reading the bytes as received behind a
        prefilter over them, was neither kept nor unwrapped). That holds for a message whose header
        words were defanged as for any other. The one row that carries this entity's name is that
        of a part kept beside the files it held (what the TNEF holds that is not extracted), and
        its name is the name of the reading every row of the message is made from: one with no
        line break, NUL or other control character in it, which a word of the header that decodes
        to one is defanged of (before the item such a row was named from the bytes as received,
        line break included)."""
        top = self._top
        return None if top is None else replace(top)  # (a copy of its own: the bytes are shared)


def read_for(
    raw: bytes,
    reading: MessageReading | None,
    fallback: MessageReading | None = None,
    *,
    why: str = "",
) -> MessageReading:
    """The reading of ``raw`` for a step that needs one: ``reading``'s, if ``raw`` is shown to be
    the message it is the reading of with another header block, else ``fallback``'s (the reading of
    another copy of the message, which may have been read again when the first could not be shared:
    two copies whose line ends were made CRLF share the second reading), else a read of ``raw`` in
    full, which is logged (sizes only) when there was a reading to share and none could be."""
    for candidate in (reading, fallback):
        if candidate is not None:
            shared = candidate.reading_of(raw)
            if shared is not None:
                return shared
    if reading is not None or fallback is not None:
        logger.info(
            "a message of %d bytes is read again%s: it is not the message that was read, with "
            "another header block",
            len(raw),
            f" ({why})" if why else "",
        )
    return MessageReading.of(raw)


def header_fields(raw: bytes, reading: MessageReading | None) -> ParsedMessage:
    """The header fields of ``raw`` (``to``, ``cc``, ``bcc``, ``sender`` ...: the rest of the result
    is not asked of), from ``reading`` when it is the reading of a message ``raw`` is a copy of,
    else from its header block read alone
    (:func:`~pyexchangeserver.content.mime.parse_header_block`)."""
    if reading is not None:
        shared = reading.reading_of(raw)
        if shared is not None:
            return shared.parsed
    return parse_header_block(raw)
