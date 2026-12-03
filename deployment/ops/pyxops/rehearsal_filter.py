"""What the rehearsal may show of what a command printed.

The rehearsal runs ``store-blobs``, ``check-blobs``, ``unshare-blobs``, ``check-folders``, Alembic
and the probes on a copy of the owner's mail, and prints **counts, sizes, timings, row ids and
digests, never a header, a subject, an address, a file name or a body**. The commands are written
not to print any, but a command that fails prints a traceback, a traceback ends with the SQL
statement and its bound parameters, and ``check-folders`` names a mailbox by its address. So nothing
a command prints is shown as it comes. Two rules decide what is:

* **A line is shown only if it is of a form the command is known to print** (:class:`Form`). Every
  other line is counted (:attr:`LineFilter.withheld`) and not shown. A form is a pattern the whole
  line must match, of fixed words and numbers; where a command's line has free text after its
  figures (a violation's explanation, the reason of a mismatch), the form re-renders the line from
  the figures alone, so that text is dropped even when the line is known.
  ``tests/ops/test_ops_rehearsal.py`` builds every report the commands can print with their own
  report classes and requires that none of its lines is withheld, so a form cannot drift from the
  command without a test failing.
* **A probe's output is one JSON document of counts** (:func:`parse_counts`): names of lower-case
  letters, digits, ``_`` and ``.``; whole numbers; objects of the same; and, under ``digest``, a
  SHA-256 in hex. Anything else (a string, a float, a list, a name with a space or a capital) is not
  a document of counts, whoever wrote the probe, and none of it is shown.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any

#: A line longer than this is not a line of a known form.
MAX_LINE = 4096
#: Lines of known forms kept per command (a command that prints more than this is not behaving).
MAX_SHOWN = 200

_N = r"[0-9][0-9,]*"  # a count, as ``{n:,}`` prints it
_S = r"[0-9]+\.[0-9]+"  # seconds
_ID = r"[0-9]+"  # a row id
_TABLE = r"(?:outbound_message|item|attachment)"
_NAME = r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?"  # a table, a column or a trigger of the schema
#: The codes a finding of ``check-blobs`` carries (``store.blobstore._EXPLAIN``): a closed list, so
#: a violation of a kind it has not met is counted and not shown, and the drift test names the kind.
_CODE = (
    r"(?:refs_too_high|refs_too_low|dangling_reference|blob_without_data|data_without_blob"
    r"|size_mismatch|hash_mismatch|mime_len_mismatch|body_without_head|empty_body_blob"
    r"|schema_missing|trigger_missing|trigger_changed)"
)
#: What a finding's ids are (``blobstore.Finding.table``): the ids of rows of these tables, or the
#: names of what the schema lacks (a table, ``table.column``) and of the triggers it lacks.
_ROW_TABLE = r"(?:blob_data|blob|item|attachment|outbound_message)"
_ROW_IDS = rf"{_ID}(?:, {_ID})*"
_NAMED_TABLE = r"(?:schema|trigger)"
_NAMES = rf"{_NAME}(?:, {_NAME})*"


class Form:
    """One form of line a command is known to print: a pattern the whole line matches, and what is
    shown for it (the line, unless ``render`` builds it from the pattern's groups)."""

    def __init__(self, pattern: str, render: Callable[[re.Match[str]], str] | None = None) -> None:
        self.pattern = re.compile(pattern)
        self.render = render

    def show(self, line: str) -> str | None:
        found = self.pattern.fullmatch(line)
        if found is None:
            return None
        return line if self.render is None else self.render(found)


def _mismatch(found: re.Match[str]) -> str:
    return f"MISMATCH {found['table']} {found['id']} (the reason is withheld)"


def _violation(found: re.Match[str]) -> str:
    more = found["more"] or ""
    code, table, count, ids = (found[k] for k in ("code", "table", "count", "ids"))
    return f"VIOLATION {code} ({table}): {count} -- ids {ids}{more}"


def _violation_form(table: str, ids: str) -> Form:
    """``VIOLATION <code> (<table>): <n> -- ids <ids>[ and <n> more]. <the explanation>``."""
    return Form(
        rf"VIOLATION (?P<code>{_CODE}) \((?P<table>{table})\): (?P<count>{_N}) -- ids "
        rf"(?P<ids>{ids})(?P<more> and {_N} more)?\. .*",
        _violation,
    )


_TIME = Form(
    rf"time: {_S} s in {_N} slices, the longest "
    rf"(?:lock hold {_S} s \({_S} s of CPU\)|slice {_S} s \(reads: no lock\))"
    rf"(?:; waited {_N} s for the disk)?"
)
_MISMATCH = Form(rf"MISMATCH (?P<table>{_TABLE}) (?P<id>{_ID}): .*", _mismatch)
_DISK = Form(rf"waiting: the disk is {_N}% full \(the limit is {_N}%\)")

#: ``store-blobs`` and ``store-blobs --dry-run`` (``admin/blobs.py`` ``BackfillReport.lines``, and
#: the disk wait that ``cli._blob_run`` says on standard error).
STORE_BLOBS = (
    Form(r"store-blobs: legacy form -> blob store \(the legacy bytes are kept\)"),
    Form(r"store-blobs --dry-run: nothing is written"),
    Form(rf"  {_TABLE}: {_N} rows (?:converted|would convert), {_N} bytes in {_N} slices"),
    Form(r"nothing to convert: every row is in the new form already"),
    Form(
        rf"blobs: {_N} (?:created|new) \({_N} bytes (?:written|to write)\), "
        rf"{_N} found already stored"
    ),
    _TIME,
    Form(
        rf"large rows: {_N} attempts were spoiled "
        r"\(the row was written, or its blob reclaimed, between its transactions\)"
    ),
    Form(
        rf"changed while it ran: {_N} rows gone or converted elsewhere, "
        rf"{_N} rows left for a later pass"
    ),
    _MISMATCH,
    Form(rf"FAILED: {_N} rows are still in the legacy form: run it again"),
    Form(rf"FAILED: {_N} rows could not be converted \(see above\)"),
    Form(
        r"ok: every row was split, hashed, joined again and compared with its legacy bytes; "
        r"nothing was written"
    ),
    Form(r"ok: every converted row was joined again and is its legacy bytes"),
    _DISK,
)

#: ``store-blobs --release-legacy`` (``ReleaseReport.lines``, and the refusals of
#: ``admin.blobs.check_backup`` that name no path).
RELEASE_LEGACY = (
    Form(r"store-blobs --release-legacy: the legacy bytes are emptied \(a backup holds them\)"),
    Form(r"store-blobs --release-legacy --dry-run: nothing is written"),
    Form(rf"  {_TABLE}: {_N} rows (?:released|would release), {_N} bytes in {_N} slices"),
    Form(r"nothing to release: no row holds legacy bytes beside its new form"),
    Form(
        rf"left for the relay: {_N} queued sends "
        r"\(it empties their old copy when it settles them\)"
    ),
    _TIME,
    Form(rf"changed while it ran: {_N} rows \(left\)"),
    _MISMATCH,
    Form(rf"FAILED: {_N} rows do not join to their legacy bytes and were not released"),
    Form(r"ok: every released row joins to exactly the bytes that were in its legacy column"),
    Form(
        rf"refused: the backup is older than the last conversion: {_N} {_TABLE} rows were "
        r"converted after it was taken"
    ),
    Form(
        rf"refused: the backup does not hold the legacy bytes of {_N} {_TABLE} rows that the "
        r"release would destroy"
    ),
    Form(
        r"refused: the backup is older than the last conversion: it was taken before the blob "
        rf"store \({_NAME} has no {_NAME} in it\)"
    ),
    Form(rf"refused: the backup has no {_NAME} table"),
    _DISK,
)

#: ``check-blobs`` with ``--deep`` and ``--compare-legacy`` (``blobstore.AuditReport.lines`` and
#: ``CompareReport.lines``). A violation is shown by its code, table, count and ids; the text that
#: explains it is the command's own and is left out.
CHECK_BLOBS = (
    Form(
        rf"blob store: {_N} blobs, {_N} bytes; rows that refer to a blob: "
        rf"(?:{_TABLE} {_N}(?:, {_TABLE} {_N})*)?"
    ),
    Form(rf"garbage: {_N} blobs, {_N} bytes \(nothing refers to them; a reclaim deletes them\)"),
    Form(rf"deep: {_N} blobs hashed again"),
    Form(r"ok: every count, reference, size and length agrees"),
    _violation_form(_ROW_TABLE, _ROW_IDS),
    _violation_form(_NAMED_TABLE, _NAMES),
    Form(r"compare with the legacy bytes \(I7\):"),
    Form(
        rf"  {_TABLE}: compared {_N} rows \({_N} bytes\), "
        rf"{_N} without legacy bytes \(released\), {_N} not converted"
    ),
    Form(rf"FAILED: {_N} rows differ from their legacy bytes"),
    Form(rf"ok: {_N} rows in both forms join to exactly their legacy bytes \({_S} s\)"),
    _MISMATCH,
)

#: ``unshare-blobs`` (``UnshareReport.lines``).
UNSHARE_BLOBS = (
    Form(r"unshare-blobs: the legacy form is written back from the store"),
    Form(r"unshare-blobs --dry-run: nothing is written"),
    Form(rf"  {_TABLE}: {_N} rows (?:gave back|would give back), {_N} bytes"),
    Form(rf"legacy bytes: {_N} rows (?:written|to write), {_N} rows already held them"),
    Form(r"nothing to give back: no row is in the new form"),
    Form(rf"blobs: {_N} deleted \({_N} bytes\); {_N} left \(a row still refers to them\)"),
    Form(
        rf"skipped: {_N} blobs are counted at no reference and a row refers to them "
        r"\(a wrong count, left alone\): run repair-blobs"
    ),
    Form(r"blobs: left as garbage for a reclaim \(--keep-blobs\)"),
    _TIME,
    _MISMATCH,
    Form(rf"FAILED: {_N} rows could not be given back \(see above\)"),
    Form(r"ok: every row in the new form was written back and is its legacy bytes"),
    Form(r"ok: every row in the new form joins; nothing was written"),
    _DISK,
)

#: ``pyexchange-admin check-folders``. A mailbox with a problem is a line that starts with its
#: address, which is exactly what must not be shown: it falls to the lines counted.
CHECK_FOLDERS = (Form(r"every mailbox has its default folders"),)

#: What a worker says on standard error when it fails: the name of the exception.
WORKER_ERROR = (Form(r"rehearsal_worker: [A-Za-z_][A-Za-z0-9_.]{0,79}"),)

#: Alembic prints nothing when it works (``migrations/env.py`` does not configure logging) and a
#: traceback when it does not: no form is known, so every line it prints is counted.
ALEMBIC: tuple[Form, ...] = ()

#: The path ``pyxops.dbbackup`` prints for the copy's own backup.
BACKUP_PATH = (Form(r"/[^\n]*/pyexchange-[0-9]{8}-[A-Za-z0-9._-]+\.db"),)


class LineFilter:
    """Lets through the lines of known forms and counts all the others."""

    def __init__(self, forms: Sequence[Form], limit: int = MAX_SHOWN) -> None:
        self.forms = tuple(forms)
        self.limit = limit
        self.shown: list[str] = []
        self.withheld = 0
        self.elided = 0

    def feed(self, line: str) -> None:
        if len(line) > MAX_LINE:
            self.withheld += 1
            return
        for form in self.forms:
            text = form.show(line)
            if text is not None:
                if len(self.shown) < self.limit:
                    self.shown.append(text)
                else:
                    self.elided += 1
                return
        self.withheld += 1


_KEY = re.compile(r"[a-z0-9_.]{1,64}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _refuse(_: str) -> Any:
    raise ValueError("not a whole number")


def _counts_only(node: object, depth: int = 0, key: str = "") -> bool:
    if depth > 4 or isinstance(node, bool):
        return False
    if isinstance(node, int):
        return True
    if isinstance(node, str):  # (the digest of a dump is the one string a worker prints)
        return key == "digest" and _HEX64.fullmatch(node) is not None
    if isinstance(node, dict):
        return all(
            isinstance(k, str) and _KEY.fullmatch(k) is not None and _counts_only(v, depth + 1, k)
            for k, v in node.items()
        )
    return False


def parse_counts(text: str) -> dict[str, Any] | None:
    """The document ``text`` is, if it is one JSON object of counts (see the module docstring);
    ``None`` for anything else. This is what makes a probe's output safe to show."""
    try:
        document = json.loads(text, parse_float=_refuse, parse_constant=_refuse)
    except (ValueError, RecursionError):
        return None
    if not isinstance(document, dict) or not _counts_only(document):
        return None
    return document


def flatten(document: Mapping[str, Any], prefix: str = "") -> list[tuple[str, int | str]]:
    """``{"a": {"b": 1}}`` as ``[("a.b", 1)]``, in the order written."""
    found: list[tuple[str, int | str]] = []
    for key, value in document.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            found.extend(flatten(value, f"{name}."))
        else:
            found.append((name, value))
    return found
