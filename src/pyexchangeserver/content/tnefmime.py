"""A TNEF-expanded copy of a message's MIME, for the clients that read the MIME itself.

macOS Mail fetches a message over EWS as ``GetItem`` with ``IncludeMimeContent`` and never reads
``t:Attachments`` (``tests/device/replay/corpus/macos_ews_bringup.jsonl``), and an EAS client may
ask for a Type 4 (MIME) body. For a message whose ``winmail.dat`` was unwrapped at delivery
(:func:`pyexchangeserver.content.tnef.unwrap_tnef`) the stored bytes still hold the opaque part, so
the attachment rows alone would leave those clients with a ``winmail.dat`` they cannot open.
:func:`expand_mime` derives, from the stored bytes and the rows, the MIME they should get instead:
the TNEF part replaced by the extracted files as ordinary MIME parts, and, when the TNEF supplied
the body, that body as the text part.

The stored bytes are never changed (DKIM/ARC and the relay depend on them); this is a pure function
of its inputs, computed at read time, so the same message always expands to the same bytes.

The expansion is a splice, not a re-serialisation: every byte outside the replaced parts is the
original's, including the top-level header block. Only a single-part TNEF message has to change its
structure (it becomes ``multipart/mixed``): then its ``Content-*`` headers describe the new
container, and the rest of the header block is kept verbatim.

Anything that does not line up (the TNEF part is not where the record says, a different size) raises
:class:`ExpansionError`, and the caller serves the original bytes.

The expansion is PLANNED before it is written: :func:`_plan` finds what
is replaced and what replaces it, as splices of pieces (a built part, a stretch of the original, a
file's part known by its size), and :func:`expand_mime` writes them into one buffer while
:func:`expanded_size` adds up their lengths. The size of the expansion is recorded at delivery for
every winmail.dat, and it was found by writing the whole expansion (three copies of the message at
the peak) and counting it; now nothing of the message is copied for it, and a file of megabytes is
not built to be counted. The bytes written are the bytes the splice always made (the corpus of
``tests/sending/test_last_paths.py`` pins both against the code before).
"""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, BinaryIO

from .headerguard import DEFAULT_POLICY, parse_bytes, parse_headers
from .mime import defang_headers, is_tnef_entity

#: Deepest multipart nesting followed.
_MAX_DEPTH = 24
_BLANK_LINE = re.compile(rb"\r?\n\r?\n")


class ExpansionError(ValueError):
    """The stored MIME does not match the expansion record; serve the original bytes."""


@dataclass(slots=True)
class FileSpec:
    """One extracted file, as a MIME part."""

    name: str
    content_type: str
    content: bytes


@dataclass(slots=True)
class PartPlan:
    """How one unwrapped TNEF part is replaced."""

    #: Which TNEF-labelled part of the message this is (0 = the first in document order).
    ordinal: int
    #: Decoded payload size of the part, to recognise it again.
    size: int
    files: list[FileSpec] = field(default_factory=list)
    #: The original part stays in the expansion, before the files.
    kept: bool = False
    #: The part is the whole message (a single-part TNEF), not a child of a multipart.
    top: bool = False


@dataclass(slots=True)
class BodyPlan:
    """The body the TNEF supplied for a message that had none."""

    html: bool
    text: str


@dataclass(slots=True)
class _Entity:
    """A MIME entity located in the original bytes."""

    start: int
    end: int
    head_end: int  # end of the header block (before its closing line break)
    body_start: int
    content_type: str
    name: str
    attachment: bool
    #: A multipart with a boundary, whose entities between the delimiters are ``children``.
    is_multipart: bool = False
    children: list[_Entity] = field(default_factory=list)
    #: Where this entity's own delimiter line starts, and where the next delimiter starts (the
    #: span to delete to remove the entity and its delimiter).
    delimiter_start: int = 0
    next_delimiter_start: int = 0


def _line_break(raw: bytes) -> bytes:
    """The line break the message uses (CRLF unless its first line ends in a bare LF)."""
    first = raw.find(b"\n")
    return b"\n" if first > 0 and raw[first - 1 : first] != b"\r" else b"\r\n"


def _split_head(raw: bytes, start: int, end: int) -> tuple[int, int]:
    """``(header block end, body start)`` of the entity ``raw[start:end]``."""
    if raw.startswith(b"\r\n", start):
        return start, start + 2
    if raw.startswith(b"\n", start):
        return start, start + 1
    match = _BLANK_LINE.search(raw, start, end)
    if match is None:
        return end, end
    return match.start(), match.end()


def _headers_of(raw: bytes, start: int, head_end: int) -> Any:
    """The header fields of the entity whose header block is ``raw[start:head_end]``, read the way
    the tree of the message is: the first block, the message's own, with its header words defanged
    (:func:`~pyexchangeserver.content.mime.defang_headers`, which touches that block alone), a
    part's as it is. The delivery that recorded the parts this expansion replaces read its
    ``parse_message`` of the defanged message, so a name or a type that only the defang makes
    ``winmail.dat`` or ``application/ms-tnef`` is the part's name and type there, and has to be
    here: the plan is of the entity the record is of."""
    block = raw[start:head_end]
    return parse_headers(defang_headers(block) if start == 0 else block)


def _parse(raw: bytes, start: int, end: int, depth: int = 0) -> _Entity:
    if depth > _MAX_DEPTH:
        raise ExpansionError("nested too deeply")
    head_end, body_start = _split_head(raw, start, end)
    headers = _headers_of(raw, start, head_end)
    entity = _Entity(
        start=start,
        end=end,
        head_end=head_end,
        body_start=body_start,
        content_type=headers.get_content_type(),
        name=headers.get_filename() or "attachment",
        attachment=headers.get_content_disposition() == "attachment",
    )
    boundary = headers.get_boundary()
    if not entity.content_type.startswith("multipart/") or not boundary:
        return entity  # a leaf (a multipart without a boundary has no parts to find)
    entity.is_multipart = True
    delimiter = re.compile(
        rb"(?<![^\n])--"
        + re.escape(boundary.encode("utf-8", "replace"))
        + rb"(--)?[ \t]*(?:\r?\n|\Z)"
    )
    marks = list(delimiter.finditer(raw, body_start, end))
    for index, mark in enumerate(marks):
        if mark.group(1):  # the closing delimiter: nothing follows but the epilogue
            break
        following = marks[index + 1].start() if index + 1 < len(marks) else end
        child_end = following
        if raw[following - 2 : following] == b"\r\n" and following - 2 >= mark.end():
            child_end = following - 2  # the line break before a delimiter belongs to it
        elif raw[following - 1 : following] == b"\n" and following - 1 >= mark.end():
            child_end = following - 1
        child = _parse(raw, mark.end(), child_end, depth + 1)
        child.delimiter_start = mark.start()
        child.next_delimiter_start = following
        entity.children.append(child)
    return entity


def _leaves(entity: _Entity) -> list[_Entity]:
    """The non-multipart entities, in document order."""
    if not entity.is_multipart:
        return [entity]
    return [leaf for child in entity.children for leaf in _leaves(child)]


def _is_tnef(entity: _Entity) -> bool:
    return is_tnef_entity(entity.content_type, entity.name)


def _decoded_size(raw: bytes, entity: _Entity) -> int:
    payload = parse_bytes(raw[entity.start : entity.end], DEFAULT_POLICY).get_payload(decode=True)
    return len(payload) if isinstance(payload, bytes) else -1


def _bytes_of(message: EmailMessage, newline: bytes) -> bytes:
    """A built part as bytes: no MIME-Version, the message's line breaks, no trailing one."""
    del message["MIME-Version"]
    policy = DEFAULT_POLICY.clone(linesep=newline.decode("ascii"))
    return message.as_bytes(policy=policy).rstrip(b"\r\n")


def _file_message(spec: FileSpec) -> EmailMessage:
    maintype, _, subtype = spec.content_type.partition("/")
    part = EmailMessage(policy=DEFAULT_POLICY)
    part.set_content(
        spec.content,
        maintype=maintype or "application",
        subtype=subtype or "octet-stream",
        disposition="attachment",
        filename=spec.name,
        params={"name": spec.name},
    )
    return part


def _file_part(spec: FileSpec, newline: bytes) -> bytes:
    return _bytes_of(_file_message(spec), newline)


def _body_part(body: BodyPlan, newline: bytes) -> bytes:
    part = EmailMessage(policy=DEFAULT_POLICY)
    part.set_content(
        body.text, subtype="html" if body.html else "plain", charset="utf-8", cte="quoted-printable"
    )
    return _bytes_of(part, newline)


def _header_fields(block: bytes) -> list[bytes]:
    """The header block split into fields, each with its folded continuation lines."""
    fields: list[bytes] = []
    for line in block.splitlines(keepends=True):
        if line[:1] in (b" ", b"\t") and fields:
            fields[-1] += line
        else:
            fields.append(line)
    return fields


# --- the pieces of an expansion ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Span:
    """A stretch of the original message a piece repeats: ``raw[start:end]``, not copied."""

    start: int
    end: int


@dataclass(frozen=True, slots=True)
class _File:
    """A file's MIME part, known by its ``head`` (the part of an empty file: its header lines, with
    no line end after the last) and the size of the file: its length is arithmetic, and it is built
    only when the expansion is written.

    The headers of the part do not depend on the file's bytes, and the rest of it is a blank line
    and the file in base64 (the standard library encodes a line of 57 bytes as 76 characters), each
    line ended with ``newline``, the last line's end cut off. The part of a file that is not empty
    is ``head``, two line ends and the encoded lines (``tests/sending/test_last_paths.py``
    pins the length against the part itself for every size of a file from 0 to 400 bytes and
    around the megabyte)."""

    spec: FileSpec
    newline: bytes
    head: bytes

    def length(self) -> int:
        size = len(self.spec.content)
        if size == 0:
            return len(self.head)
        width = DEFAULT_POLICY.max_line_length
        assert width is not None  # (building the head met it: the part is encoded at this width)
        per_line = width // 4 * 3
        lines, rest = divmod(size, per_line)
        characters = lines * (per_line // 3 * 4) + (-(-rest // 3)) * 4
        count = lines + (1 if rest else 0)
        return len(self.head) + 2 * len(self.newline) + characters + (count - 1) * len(self.newline)


_Segment = bytes | _Span | _File
#: One new part of the message, or a stretch of the message: a list of segments, written in order.
_Piece = list[_Segment]


def _file_piece(spec: FileSpec, newline: bytes) -> _Piece:
    """The part of ``spec``, as a piece. Built from the file's empty part: what building the part
    raises for its headers (a type or a name the standard library refuses) is raised here, as
    building the whole part raised it.

    A file whose type is ``message/*`` or ``multipart/*`` is built: the generator writes the text
    of such a part as it stands, with the encoder's line ends and not the message's, so that its
    length is not what its size and the line end say. (Those types are the generator's own cases:
    the other types are written line by line.)"""
    empty = _file_message(FileSpec(spec.name, spec.content_type, b""))
    if empty.get_content_maintype() in ("message", "multipart"):
        return [_file_part(spec, newline)]
    return [_File(spec, newline, _bytes_of(empty, newline))]


def _segment_length(segment: _Segment) -> int:
    if isinstance(segment, bytes):
        return len(segment)
    if isinstance(segment, _Span):
        return segment.end - segment.start
    return segment.length()


def _piece_length(piece: _Piece) -> int:
    return sum(_segment_length(segment) for segment in piece)


def _piece_holds(raw: bytes, piece: _Piece, needle: bytes) -> bool:
    """Whether ``needle`` is in the bytes of ``piece``: what ``needle in piece`` was. ``needle`` has
    no line end in it, so it is not found across two segments (a part's header lines end with one
    where a stretch of the message or a file's encoded lines follow), and a file's base64 holds no
    hyphen: ``needle`` (``--`` and a boundary, or a boundary made of ``=_tnef_``) is not in it."""
    for segment in piece:
        if isinstance(segment, bytes):
            if needle in segment:
                return True
        elif isinstance(segment, _Span):
            if raw.find(needle, segment.start, segment.end) != -1:
                return True
        elif needle in segment.head:
            return True
    return False


def _write_piece(out: BinaryIO, raw: bytes, piece: _Piece) -> None:
    for segment in piece:
        if isinstance(segment, bytes):
            out.write(segment)
        elif isinstance(segment, _Span):
            out.write(memoryview(raw)[segment.start : segment.end])
        else:
            out.write(_file_part(segment.spec, segment.newline))


@dataclass(slots=True)
class _Replacement:
    """What takes the place of a stretch of the original: the pieces joined by ``joiner``.

    Compared by the bytes it writes, which only matters to ``sorted`` for two edits of the very same
    stretch (the tuple of an edit is ``(start, end, replacement)``, as it always was)."""

    raw: bytes
    pieces: list[_Piece]
    joiner: bytes = b""

    def length(self) -> int:
        gaps = max(len(self.pieces) - 1, 0)
        return sum(_piece_length(piece) for piece in self.pieces) + len(self.joiner) * gaps

    def write(self, out: BinaryIO) -> None:
        for index, piece in enumerate(self.pieces):
            if index:
                out.write(self.joiner)
            _write_piece(out, self.raw, piece)

    def written(self) -> bytes:
        out = io.BytesIO()
        self.write(out)
        return out.getvalue()

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Replacement) and self.written() == other.written()

    def __lt__(self, other: _Replacement) -> bool:
        return self.written() < other.written()


_Edit = tuple[int, int, _Replacement]


def _boundary(raw: bytes, pieces: list[_Piece]) -> bytes:
    """A boundary derived from the message (so the expansion is deterministic) and absent from
    every piece it will separate."""
    candidate = b"=_tnef_" + hashlib.sha1(raw).hexdigest()[:20].encode("ascii")
    while any(_piece_holds(raw, piece, candidate) for piece in pieces):
        candidate += b"x"
    return candidate


def _stripped(raw: bytes, start: int, end: int) -> _Span:
    """``raw[start:end].rstrip(b"\\r\\n")`` as a stretch of ``raw``."""
    while end > start and raw[end - 1] in (0x0A, 0x0D):
        end -= 1
    return _Span(start, end)


def _rebuild_single_part(
    raw: bytes, root: _Entity, plan: PartPlan, body: BodyPlan | None, newline: bytes
) -> list[_Edit]:
    """The expansion of a message that is one TNEF entity: a multipart/mixed of the new parts, as
    the one splice that replaces the whole message."""
    header_block = raw[root.start : root.head_end]
    fields = _header_fields(header_block)
    kept_fields = [f for f in fields if not f.lower().startswith(b"content-")]
    entity_fields = [f for f in fields if f.lower().startswith(b"content-")]
    pieces: list[_Piece] = []
    if body is not None:
        pieces.append([_body_part(body, newline)])
    if plan.kept:
        original_headers = b"".join(f if f.endswith(b"\n") else f + newline for f in entity_fields)
        pieces.append([original_headers + newline, _stripped(raw, root.body_start, root.end)])
    pieces.extend(_file_piece(f, newline) for f in plan.files)
    boundary = _boundary(raw, pieces)
    lines = [f if f.endswith(b"\n") else f + newline for f in kept_fields]
    if not any(f.lower().startswith(b"mime-version:") for f in kept_fields):
        lines.append(b"MIME-Version: 1.0" + newline)
    lines.append(b'Content-Type: multipart/mixed; boundary="' + boundary + b'"' + newline)
    whole: _Piece = [b"".join(lines) + newline]
    for piece in pieces:
        whole.append(b"--" + boundary + newline)
        whole.extend(piece)
        whole.append(newline)
    whole.append(b"--" + boundary + b"--" + newline)
    return [(0, len(raw), _Replacement(raw, [whole]))]


def _plan(raw: bytes, parts: list[PartPlan], body: BodyPlan | None) -> list[_Edit]:
    """What the expansion of ``raw`` replaces and what replaces it, as ``(start, end, replacement)``
    edits (not yet checked against each other: :func:`_ordered`). Raises
    :class:`ExpansionError` when ``raw`` does not match the plan."""
    if not parts:
        raise ExpansionError("nothing to expand")
    newline = _line_break(raw)
    root = _parse(raw, 0, len(raw))
    if len(parts) == 1 and parts[0].top:
        if root.is_multipart or not _is_tnef(root) or _decoded_size(raw, root) != parts[0].size:
            raise ExpansionError("the message is not the recorded single-part TNEF")
        return _rebuild_single_part(raw, root, parts[0], body, newline)

    leaves = _leaves(root)
    tnef_leaves = [leaf for leaf in leaves if _is_tnef(leaf)]
    edits: list[_Edit] = []
    body_target = None
    if body is not None:
        body_target = next(
            (
                leaf
                for leaf in leaves
                if leaf.content_type in ("text/plain", "text/html") and not leaf.attachment
            ),
            None,
        )
        if body_target is not None:
            piece: _Piece = [_body_part(body, newline)]
            _guard_boundary(raw, root, body_target, [piece])
            edits.append((body_target.start, body_target.end, _Replacement(raw, [piece])))
    lead_body = body is not None and body_target is None
    for plan in parts:
        if plan.top or plan.ordinal >= len(tnef_leaves):
            raise ExpansionError("the recorded TNEF part is missing")
        leaf = tnef_leaves[plan.ordinal]
        if _decoded_size(raw, leaf) != plan.size:
            raise ExpansionError("the TNEF part is not the recorded one")
        replacement: list[_Piece] = []
        if lead_body and body is not None:
            replacement.append([_body_part(body, newline)])
            lead_body = False
        if plan.kept:
            replacement.append([_Span(leaf.start, leaf.end)])
        replacement.extend(_file_piece(f, newline) for f in plan.files)
        boundary = _guard_boundary(raw, root, leaf, replacement)
        if not replacement:
            edits.append((leaf.delimiter_start, leaf.next_delimiter_start, _Replacement(raw, [])))
            continue
        joiner = newline + b"--" + boundary + newline
        edits.append((leaf.start, leaf.end, _Replacement(raw, replacement, joiner)))
    return edits


def _ordered(edits: list[_Edit]) -> list[_Edit]:
    """The edits in the order they are applied, refused when they overlap."""
    cursor = 0
    ordered = sorted(edits)
    for start, end, _ in ordered:
        if start < cursor or end < start:
            raise ExpansionError("overlapping edits")
        cursor = end
    return ordered


def expand_mime(raw: bytes, parts: list[PartPlan], body: BodyPlan | None) -> bytes:
    """``raw`` with each planned TNEF part replaced by its extracted files.

    ``body`` (when the TNEF supplied the body) replaces the message's first text part, which the
    record says carries no visible text, or, if there is none, leads the first replaced TNEF part.
    Raises :class:`ExpansionError` when ``raw`` does not match the plan.

    The expansion is written once, into a buffer of its length: the stretches of ``raw`` between
    the edits and the new parts are put in one after the other."""
    ordered = _ordered(_plan(raw, parts, body))
    size = _length(raw, ordered)
    out = io.BytesIO()
    if size > 1:
        out.seek(size - 1)
        out.write(b"\0")
        out.seek(0)
    view = memoryview(raw)
    cursor = 0
    for start, end, replacement in ordered:
        out.write(view[cursor:start])
        replacement.write(out)
        cursor = end
    out.write(view[cursor:])
    out.truncate()
    return out.getvalue()


def _length(raw: bytes, ordered: list[_Edit]) -> int:
    return len(raw) + sum(rep.length() - (end - start) for start, end, rep in ordered)


def expanded_size(raw: bytes, parts: list[PartPlan], body: BodyPlan | None) -> int:
    """``len(expand_mime(raw, parts, body))``, without writing the expansion: the plan's lengths are
    added up (a file's part from its size, a stretch of ``raw`` by its ends), so nothing of the
    message is copied and a file of megabytes is not built. Raises what :func:`expand_mime` raises,
    for the same inputs."""
    return _length(raw, _ordered(_plan(raw, parts, body)))


def _guard_boundary(raw: bytes, root: _Entity, leaf: _Entity, pieces: list[_Piece]) -> bytes:
    """The boundary of ``leaf``'s container, after checking no new piece contains a delimiter."""
    parent = _parent_of(root, leaf)
    if parent is None:
        raise ExpansionError("the part has no container")
    boundary = _boundary_of(raw, parent)
    if any(_piece_holds(raw, piece, b"--" + boundary) for piece in pieces):
        raise ExpansionError("a part contains its container's boundary")
    return boundary


def _parent_of(root: _Entity, leaf: _Entity) -> _Entity | None:
    stack = [root]
    while stack:
        node = stack.pop()
        for child in node.children:
            if child is leaf:
                return node
            stack.append(child)
    return None


def _boundary_of(raw: bytes, container: _Entity) -> bytes:
    """The boundary of a parsed multipart ``container``."""
    headers = _headers_of(raw, container.start, container.head_end)
    boundary = headers.get_boundary()
    if not boundary:
        raise ExpansionError("a multipart without a boundary")
    return boundary.encode("utf-8", "replace")
