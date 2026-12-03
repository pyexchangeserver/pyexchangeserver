"""Run the real server (``pyexchangeserver.__main__``) with measuring hooks. Not product code.

Nothing here changes what the server does. It records, to ``$SEND1_PROBE_OUT`` (JSON lines):

* ``rss``: the process's resident memory, sampled every 5 ms (a line when it moved 1 MiB, or 1 s);
* ``parse`` / ``serialize`` / ``decode`` / ``encode``: every email-package parse of 64 KiB or more,
  every message serialization, every large base64 / payload decode, with where in the server it
  was called from;
* ``call``: when each named step of the send pipeline ran (``submit``, ``deliver``, ...);
* ``txn``: each write transaction: when ``BEGIN IMMEDIATE`` was asked for, when it got the lock,
  when its commit returned (the lock released), and who opened it;
* ``sql``: each statement that wrote 64 KiB or more of parameters (the blobs), each blob written
  with incremental blob I/O and each blob copied inside SQLite (``blobio.copy_blob``: a CopyItem),
  with ``table``, the table the bytes went to (``item``, ``attachment``, ``outbound_message``, and
  the shared store's ``blob_data`` once the code has one), so that a run says where its bytes went;
* ``trim``: each allocator trim (``malloc_trim``), with the resident memory
  before and after it;
* ``slot``: each large-send slot taken (``what="take"``: the message's size, whether it got a slot,
  how long it waited) and given back (``what="give"``), so that a run can say how many large
  messages were inside their slots at once.

``SEND1_PROBE_SET`` sets module constants in the server before it starts (see
:func:`_set_constants`).
"""

from __future__ import annotations

import asyncio
import atexit
import collections
import functools
import importlib
import json
import os
import pkgutil
import re
import sys
import threading
import time

OUT = os.environ.pop("SEND1_PROBE_OUT")
BIG = 64 * 1024
_events: collections.deque[dict] = collections.deque()
_stop = threading.Event()


def emit(**event: object) -> None:
    event.setdefault("t", time.monotonic())
    event["th"] = threading.current_thread().name
    _events.append(event)


_WRITTEN_TABLE = re.compile(
    r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE(?:\s+OR\s+\w+)?)\s+[\"`]?(\w+)", re.IGNORECASE
)


def written_table(statement: str) -> str | None:
    """The table an INSERT or UPDATE writes (``None`` for any other statement): where the blobs it
    binds go. ``INSERT INTO blob_data (...)`` is ``blob_data``, ``UPDATE item SET ...`` is
    ``item``."""
    found = _WRITTEN_TABLE.match(statement)
    return found.group(1) if found else None


_SKIP = ("/sqlalchemy/", "/store/database.py", "/contextlib.py", "server_probe.py", "/email/")
_PARSE_SKIP = (*_SKIP, "/content/headerguard.py")


def _site(depth: int = 2, skip: tuple[str, ...] = _SKIP) -> str:
    """The first frame of the server (not SQLAlchemy, the stdlib email package or this file)."""
    frame = sys._getframe(depth)
    while frame is not None:
        name = frame.f_code.co_filename
        if "/pyexchangeserver/" in name and not any(s in name for s in skip):
            short = name.split("/pyexchangeserver/")[-1]
            return f"{short}:{frame.f_code.co_name}:{frame.f_lineno}"
        frame = frame.f_back
    return "?"


def _stack(depth: int = 2, limit: int = 4, skip: tuple[str, ...] = _SKIP) -> list[str]:
    frames: list[str] = []
    frame = sys._getframe(depth)
    while frame is not None and len(frames) < limit:
        name = frame.f_code.co_filename
        if "/pyexchangeserver/" in name and not any(s in name for s in skip):
            frames.append(f"{name.split('/pyexchangeserver/')[-1]}:{frame.f_code.co_name}")
        frame = frame.f_back
    return frames


def _writer() -> None:
    page = os.sysconf("SC_PAGE_SIZE")
    last_rss, last_t = 0, 0.0
    with (
        open(OUT, "a", encoding="utf-8", buffering=1) as out,
        open("/proc/self/statm", "rb", buffering=0) as statm,
    ):
        next_flush = time.monotonic() + 0.25
        while not _stop.is_set():
            statm.seek(0)
            rss = int(statm.read().split()[1]) * page
            now = time.monotonic()
            if abs(rss - last_rss) >= (1 << 20) or now - last_t >= 1.0:
                _events.append({"ev": "rss", "t": now, "rss": rss})
                last_rss, last_t = rss, now
            if now >= next_flush:
                while _events:
                    out.write(json.dumps(_events.popleft()) + "\n")
                next_flush = now + 0.25
            time.sleep(0.005)
        while _events:
            out.write(json.dumps(_events.popleft()) + "\n")


def _size(args: tuple, kwargs: dict) -> int:
    best = 0
    for value in (*args, *kwargs.values()):
        if isinstance(value, bytes | bytearray | memoryview):
            best = max(best, len(value))
    return best


# --------------------------------------------------------------------------- the email package
def _hook_email() -> None:
    import email.feedparser
    import email.message

    # Every email-package parse ends in ``FeedParser.feed`` and ``close``: ``parsebytes``, the
    # project's chunked ``BytesFeedParser``, ``parsestr`` and
    # ``message_from_bytes``. A parse is one parser object: the clock starts at its first feed,
    # and ``close`` emits it with the characters it was fed (a byte each: the bytes parsers decode
    # with surrogateescape).

    orig_feed = email.feedparser.FeedParser.feed
    orig_close = email.feedparser.FeedParser.close

    def feed(self, data):  # noqa: ANN001, ANN202
        if not hasattr(self, "_send1_t0"):
            self._send1_t0 = time.monotonic()
            self._send1_n = 0
        self._send1_n += len(data)
        return orig_feed(self, data)

    def close(self):  # noqa: ANN001, ANN202
        try:
            return orig_close(self)
        finally:
            n = getattr(self, "_send1_n", 0)
            if n >= BIG:
                t0 = self._send1_t0
                emit(
                    ev="parse",
                    t=t0,
                    dur=time.monotonic() - t0,
                    n=n,
                    hdr=bool(getattr(self, "_headersonly", False)),
                    # Past the project's parse helpers (headerguard), to the reader that parsed.
                    at=_site(skip=_PARSE_SKIP),
                    stack=_stack(limit=3, skip=_PARSE_SKIP),
                )

    email.feedparser.FeedParser.feed = feed
    email.feedparser.FeedParser.close = close

    def serializer(cls: type, attr: str) -> None:
        orig = getattr(cls, attr)

        @functools.wraps(orig)
        def wrapped(self, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
            t0 = time.monotonic()
            out = orig(self, *a, **k)
            if len(out) >= BIG:
                emit(
                    ev="serialize",
                    t=t0,
                    dur=time.monotonic() - t0,
                    n=len(out),
                    how=attr,
                    at=_site(),
                )
            return out

        setattr(cls, attr, wrapped)

    serializer(email.message.Message, "as_bytes")
    serializer(email.message.Message, "as_string")

    orig_payload = email.message.Message.get_payload

    def get_payload(self, i=None, decode=False):  # noqa: ANN001, ANN202
        if not decode:
            return orig_payload(self, i, decode)
        t0 = time.monotonic()
        out = orig_payload(self, i, decode)
        if isinstance(out, bytes) and len(out) >= BIG:
            emit(
                ev="decode", t=t0, dur=time.monotonic() - t0, n=len(out), how="payload", at=_site()
            )
        return out

    email.message.Message.get_payload = get_payload

    # The lean reading decodes a base64 part as the parser sets it, in place of
    # the reader's get_payload(decode=True): counted as that decode, at the reader that parsed.
    from pyexchangeserver.content import headerguard

    lean = getattr(headerguard, "DecodedMessage", None)
    if lean is None:  # the code before the item
        return
    orig_let_go = lean._let_go

    def let_go(self):  # noqa: ANN001, ANN202
        t0 = time.monotonic()
        out = orig_let_go(self)
        decoded = self._decoded
        if decoded is not None and len(decoded) >= BIG:
            emit(
                ev="decode",
                t=t0,
                dur=time.monotonic() - t0,
                n=len(decoded),
                how="lean",
                at=_site(skip=_PARSE_SKIP),
            )
        return out

    lean._let_go = let_go


def _hook_base64() -> None:
    import base64
    import binascii

    for name in ("b64decode", "b64encode"):
        orig_b64 = getattr(base64, name)

        def make(orig_fn, label):  # noqa: ANN001, ANN202
            @functools.wraps(orig_fn)
            def wrapped(s, *a, **k):  # noqa: ANN001, ANN002, ANN003, ANN202
                t0 = time.monotonic()
                out = orig_fn(s, *a, **k)
                if len(out) >= BIG:
                    emit(
                        ev="decode" if label == "b64decode" else "encode",
                        t=t0,
                        dur=time.monotonic() - t0,
                        n=len(out),
                        how=label,
                        at=_site(),
                    )
                return out

            return wrapped

        setattr(base64, name, make(orig_b64, name))
    del binascii


# --------------------------------------------------------------------------- the database
def _hook_sqlalchemy() -> None:
    from sqlalchemy import event
    from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
    from sqlalchemy.engine import Engine

    asked: dict[int, tuple[float, str, list[str]]] = {}
    held: dict[int, tuple[float, float, str, list[str]]] = {}
    pending_sql: dict[int, tuple[float, int, str, str | None]] = {}

    @event.listens_for(Engine, "before_cursor_execute")
    def _before(conn, cursor, statement, params, context, executemany):  # noqa: ANN001, ANN202
        key = id(conn.connection)  # the pool proxy: what do_commit is handed too
        if statement == "BEGIN IMMEDIATE":
            asked[key] = (time.monotonic(), _site(), _stack())
            return
        total = 0
        groups = params if executemany and isinstance(params, list) else [params]
        for group in groups:
            values = group.values() if isinstance(group, dict) else (group or ())
            for value in values:
                if isinstance(value, bytes | bytearray | memoryview):
                    total += len(value)
        if total >= BIG:
            table = written_table(statement)
            pending_sql[key] = (time.monotonic(), total, statement.split("(")[0][:60], table)

    @event.listens_for(Engine, "after_cursor_execute")
    def _after(conn, cursor, statement, params, context, executemany):  # noqa: ANN001, ANN202
        key = id(conn.connection)
        now = time.monotonic()
        if statement == "BEGIN IMMEDIATE":
            t_ask, site, stack = asked.pop(key, (now, "?", []))
            held[key] = (t_ask, now, site, stack)
            return
        started = pending_sql.pop(key, None)
        if started is not None:
            emit(
                ev="sql",
                t=started[0],
                dur=now - started[0],
                n=started[1],
                stmt=started[2],
                table=started[3],
            )

    def finish(kind: str, orig):  # noqa: ANN001, ANN202
        def wrapped(self, dbapi_connection):  # noqa: ANN001, ANN202
            t0 = time.monotonic()
            try:
                return orig(self, dbapi_connection)
            finally:
                t1 = time.monotonic()
                info = held.pop(id(dbapi_connection), None)
                if info is not None:
                    emit(
                        ev="txn",
                        t=info[1],
                        ask=info[0],
                        acq=info[1],
                        rel=t1,
                        end=kind,
                        commit=t1 - t0,
                        at=info[2],
                        stack=info[3],
                    )

        return wrapped

    SQLiteDialect_pysqlite.do_commit = finish("commit", SQLiteDialect_pysqlite.do_commit)
    SQLiteDialect_pysqlite.do_rollback = finish("rollback", SQLiteDialect_pysqlite.do_rollback)

    # Item 2-04 writes a large blob with incremental blob I/O (store/blobio.py), which no statement
    # binds: counted here as a statement's blob was, by table. SEND1_PROBE_BLOBIO=0 raises its
    # threshold out of reach, so that the same code binds every blob as before the item (an A/B).
    try:
        from pyexchangeserver.store import blobio
    except ImportError:  # the code before the item
        return
    if os.environ.pop("SEND1_PROBE_BLOBIO", "1") == "0":
        blobio.LARGE_BLOB_BYTES = 1 << 62  # ty: ignore[invalid-assignment] - a constant, raised on purpose
        emit(ev="note", what="blob I/O off: every blob is bound")
    orig_write_blob = blobio.write_blob

    def write_blob(connection, table, column, row_id, data):  # noqa: ANN001, ANN202
        t0 = time.monotonic()
        try:
            return orig_write_blob(connection, table, column, row_id, data)
        finally:
            emit(
                ev="sql",
                t=t0,
                dur=time.monotonic() - t0,
                n=len(data),
                stmt=f"blobio {table}",
                table=table,
            )

    _replace_everywhere(orig_write_blob, write_blob)

    # A copied item's blob goes from row to row inside SQLite (``blobio.copy_blob``, a CopyItem or a
    # rule's copy): no statement binds it and no ``write_blob`` writes it, and the pages are written
    # all the same. Counted as a write of its length into the table it goes to.
    orig_copy_blob = getattr(blobio, "copy_blob", None)
    if orig_copy_blob is None:  # (a code that copies its blobs another way)
        return

    def copy_blob(connection, table, column, source_id, row_id, length):  # noqa: ANN001, ANN202
        t0 = time.monotonic()
        try:
            return orig_copy_blob(connection, table, column, source_id, row_id, length)
        finally:
            emit(
                ev="sql",
                t=t0,
                dur=time.monotonic() - t0,
                n=length,
                stmt=f"blobio copy {table}",
                table=table,
            )

    _replace_everywhere(orig_copy_blob, copy_blob)


# --------------------------------------------------------------------------- the allocator
def _hook_trim() -> None:
    """The allocator trim (``pyexchangeserver.memtrim``), where the code has it: each
    ``malloc_trim`` is recorded as a ``trim`` event with the resident memory around it.

    ``SEND1_PROBE_TRIM=0`` makes it a no-op, as on a system without glibc, so that the same code
    runs with and without the trim (an A/B switch).
    """
    try:
        from pyexchangeserver import memtrim
    except ImportError:  # the code before the item
        return
    off = os.environ.pop("SEND1_PROBE_TRIM", "1") == "0"
    if off:
        emit(ev="note", what="allocator trim off: malloc_trim is never called")
    page = os.sysconf("SC_PAGE_SIZE")
    orig_loader = memtrim._malloc_trim

    def resident() -> int:
        with open("/proc/self/statm", "rb") as statm:
            return int(statm.read().split()[1]) * page

    def loader():  # noqa: ANN202
        trim = None if off else orig_loader()
        if trim is None:
            return None

        def traced(pad):  # noqa: ANN001, ANN202
            t0 = time.monotonic()
            before = resident()
            try:
                return trim(pad)
            finally:
                emit(ev="trim", t=t0, dur=time.monotonic() - t0, rss0=before, rss1=resident())

        return traced

    _replace_everywhere(orig_loader, loader)


# --------------------------------------------------------------------------- the large-send slots
def _hook_slots() -> None:
    """The large-send slots (``smtp.submission._SlotKeeper``): each ``take`` and ``give_back`` as a
    ``slot`` event. A take that got a slot adds one message inside, a give-back takes one off, so
    ``analyze.py`` can say how many large messages were inside their slots at once, and who waited
    (two huge sends inside at once is what the slots going back to two means).

    It hands on whatever arguments come, so it runs on the older keeper (``take(size, alone=,
    wait=)``, ``give_back(alone=)``) and the newer (no ``alone``) alike. The event of a take is
    stamped when it returns (the moment the message is inside); ``asked`` is when it was asked.
    """
    try:
        from pyexchangeserver.smtp import submission
    except ImportError:
        return
    keeper = getattr(submission, "_SlotKeeper", None)
    if keeper is None:
        return
    orig_take, orig_give_back = keeper.take, keeper.give_back

    def take(self, size, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        asked = time.monotonic()
        held = orig_take(self, size, *args, **kwargs)
        emit(
            ev="slot",
            what="take",
            n=size,
            held=bool(held),
            wait=bool(kwargs.get("wait", True)),
            asked=asked,
        )
        return held

    def give_back(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        # Noted BEFORE the slot is given back: a message that takes it next is noted after its
        # take returns, so the count never overshoots by the order of two events.
        emit(ev="slot", what="give")
        return orig_give_back(self, *args, **kwargs)

    keeper.take, keeper.give_back = take, give_back


# --------------------------------------------------------------------------- constants
def _set_constants() -> None:
    """``SEND1_PROBE_SET``: ``module.NAME=value`` items, separated by commas or spaces, set in the
    server before it starts. A small-size run uses it to lower the sizes from which a message is
    large or huge, and the front door's threshold, so that a few MiB take the paths a 62 MiB
    message takes, for example::

        SEND1_PROBE_SET=pyexchangeserver.httpguard.HUGE_REQUEST_BYTES=2097152,\\
        pyexchangeserver.smtp.submission.HUGE_SEND_BYTES=2097152

    A name the code does not have (older code has no ``HUGE_REQUESTS_AT_ONCE``) is noted and left
    alone, as a step is. A value is read as the type the constant has (an int, a float).
    """
    for item in os.environ.pop("SEND1_PROBE_SET", "").replace(",", " ").split():
        name, _, value = item.partition("=")
        module_name, _, attr = name.rpartition(".")
        try:
            module = importlib.import_module(module_name)
            current = getattr(module, attr)
            setattr(module, attr, type(current)(value))
        except (ImportError, AttributeError, ValueError):
            emit(
                ev="note",
                what=f"SEND1_PROBE_SET: {name} is not in this code, or {value!r} is not its type",
            )
            continue
        emit(ev="note", what=f"SEND1_PROBE_SET: {name} = {value}")


# --------------------------------------------------------------------------- the send pipeline
_STEPS = [
    ("pyexchangeserver.accesslog", "read_request_body"),
    ("pyexchangeserver.eas.wbxml", "decode"),
    ("pyexchangeserver.eas.wbxml", "encode"),
    ("pyexchangeserver.ews.soap", "parse_envelope"),
    ("pyexchangeserver.ews.operations.createitem", "_raw_mime"),
    ("pyexchangeserver.ews.operations.createitem", "_dispose"),
    ("pyexchangeserver.smtp.submission", "submit"),
    ("pyexchangeserver.smtp.submission", "enforce_send_identity"),
    ("pyexchangeserver.ews.sendmime", "enforce_send_identity"),
    ("pyexchangeserver.smtp.submission", "_prepare_for_transmission"),
    ("pyexchangeserver.smtp.submission", "_aligned_envelope_sender"),
    ("pyexchangeserver.smtp.submission", "stamp_date_and_message_id"),
    ("pyexchangeserver.smtp.submission", "_arc_seal"),
    ("pyexchangeserver.smtp.submission", "_blind_rows"),
    ("pyexchangeserver.delivery", "deliver"),
    ("pyexchangeserver.delivery", "file_sent_copy"),
    ("pyexchangeserver.content.mime", "parse_message"),
    ("pyexchangeserver.content.tnef", "unwrap_note_tnef"),
    ("pyexchangeserver.store.service", "create_item"),
    ("pyexchangeserver.compose", "append_attachments"),
    ("pyexchangeserver.compose", "compose_from_store"),
    ("pyexchangeserver.compose", "attach_to_draft"),
    ("pyexchangeserver.outgoing", "prepare_send"),
    ("pyexchangeserver.outgoing", "complete_send"),
    ("pyexchangeserver.outgoing", "envelope_addresses"),
    ("pyexchangeserver.web.apps.mail.drafts", "send_draft"),
    ("pyexchangeserver.web.apps.mail.drafts", "save_draft"),
    ("pyexchangeserver.web.apps.mail.drafts", "add_file"),
    ("pyexchangeserver.web.apps.mail.drafts", "finalize_for_send"),
    ("pyexchangeserver.rules.engine", "maybe_apply_rules"),
    ("pyexchangeserver.rules.engine", "_forward_item"),
    ("pyexchangeserver.rules.engine", "_redirect_item"),
    ("pyexchangeserver.smtp.inbound", "authenticate_inbound"),
    ("pyexchangeserver.smtp.auth", "submit_as"),
    ("pyexchangeserver.eas.commands.sendmail", "_merge_forward_attachments"),
    ("pyexchangeserver.eas.commands.sendmail", "_handle"),
    # The older send path's phases (a third element is the label, where the name alone is
    # ambiguous).
    # The steps a transport runs through its registry (``Preparer``) are reached through the
    # functions they call by name, which are the ones wrapped here.
    ("pyexchangeserver.delivery", "prepare_delivery"),
    ("pyexchangeserver.delivery", "store_delivery"),
    ("pyexchangeserver.smtp.submission", "prepare_submission"),
    ("pyexchangeserver.smtp.submission", "commit_submission"),
    ("pyexchangeserver.sendidentity", "gate_send_identity"),
    ("pyexchangeserver.ews.sendmime", "gate_send_identity", "ews_gate_send_identity"),
    ("pyexchangeserver.content.mime", "parse_header_block"),
    ("pyexchangeserver.eas.commands.sendmail", "_read", "eas_send_read"),
    ("pyexchangeserver.eas.commands.sendmail", "_compute", "eas_send_compute"),
    ("pyexchangeserver.eas.commands.sendmail", "_commit", "eas_send_commit"),
    ("pyexchangeserver.ews.operations.createitem", "_prepare_message", "ews_createitem_prepare"),
    ("pyexchangeserver.ews.operations.createitem", "_store", "ews_createitem_store"),
    ("pyexchangeserver.ews.operations.sending", "prepare_draft", "ews_senditem_prepare"),
    ("pyexchangeserver.ews.operations.sending", "store_prepared_draft", "ews_senditem_store"),
    ("pyexchangeserver.outgoing", "read_draft_snapshot"),
    ("pyexchangeserver.web.apps.mail.drafts", "read_save"),
    ("pyexchangeserver.web.apps.mail.drafts", "plan_save"),
    ("pyexchangeserver.web.apps.mail.drafts", "write_save"),
    ("pyexchangeserver.web.apps.mail.drafts", "read_send"),
    ("pyexchangeserver.web.apps.mail.drafts", "prepare_web_send"),
    ("pyexchangeserver.web.apps.mail.drafts", "commit_web_send"),
]

# The newer send path's phases, for the A/B of its code against the older (pointed at through
# ``SEND1_WORKTREE``): none of them is in the older code but ``senditem._compute``, which both
# have (the older one is the whole preparation, the newer follows the load step). Hooked where the
# code has them, noted (``steps not in this code``) where it has not, as the relay's steps are.
# Checked against 4c66b45 with ``git show`` (never checked out) and against the code that has the
# items by running ``_hook_steps``.
_OPTIONAL_STEPS = [
    # 2-08: header changes on the header block alone (the stamps, the Bcc strip, the From rewrite).
    ("pyexchangeserver.content.headeredit", "edit_headers"),
    # 2-11: the redirect's ARC seal over the pieces of the message.
    ("pyexchangeserver.smtp.arcseal", "arc_set"),
    # 2-12: the web's upload and removal of a file, each in three steps (read, plan, write); the
    # write is ``add_file`` / ``remove_file``, the first of which is a step above.
    ("pyexchangeserver.web.apps.mail.drafts", "read_upload"),
    ("pyexchangeserver.web.apps.mail.drafts", "plan_upload"),
    ("pyexchangeserver.web.apps.mail.drafts", "read_removal"),
    ("pyexchangeserver.web.apps.mail.drafts", "plan_removal"),
    # 2-13: a draft is read after its slot (EWS SendItem's load step and compute, the web Send's).
    ("pyexchangeserver.outgoing", "load_draft_for_send"),
    ("pyexchangeserver.ews.operations.senditem", "_load_step", "ews_senditem_load"),
    ("pyexchangeserver.ews.operations.senditem", "_compute", "ews_senditem_compute"),
    ("pyexchangeserver.web.apps.mail.drafts", "load_send"),
    # 2-14 and 2-14a: a rule's forward, redirect or reply is composed after the delivery's commit
    # (inbound, EAS, EWS, SMTP: ``compose_sends``; one the relay finds pending:
    # ``compose_stored_send``; the web's Send: ``compose_recorded_sends``).
    ("pyexchangeserver.pendingsend", "compose_sends"),
    ("pyexchangeserver.pendingsend", "compose_stored_send"),
    ("pyexchangeserver.web.apps.mail.drafts", "compose_recorded_sends"),
]
# Methods of classes, the same way: module, class, method, the label the step is recorded under.
_OPTIONAL_METHODS = [
    # 2-09: SMTP's DATA stage, the message read into one buffer.
    ("pyexchangeserver.smtp.datastage", "DataStageSMTP", "smtp_DATA", "smtp_data_stage"),
]


def _wrap(name: str, fn):  # noqa: ANN001, ANN202
    if asyncio.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def awrapped(*a, **k):  # noqa: ANN002, ANN003, ANN202
            t0 = time.monotonic()
            try:
                return await fn(*a, **k)
            finally:
                emit(ev="call", fn=name, t=t0, dur=time.monotonic() - t0, n=_size(a, k))

        return awrapped

    @functools.wraps(fn)
    def wrapped(*a, **k):  # noqa: ANN002, ANN003, ANN202
        t0 = time.monotonic()
        try:
            return fn(*a, **k)
        finally:
            extra = {}
            if name in ("deliver", "store_delivery"):
                role = k.get("folder_role")
                extra["role"] = getattr(role, "value", str(role)) if role is not None else "inbox"
                extra["folder"] = k.get("folder") is not None
            emit(ev="call", fn=name, t=t0, dur=time.monotonic() - t0, n=_size(a, k), **extra)

    return wrapped


def _replace_everywhere(orig, wrapper) -> int:  # noqa: ANN001
    count = 0
    for module in list(sys.modules.values()):
        namespace = getattr(module, "__dict__", None)
        if not isinstance(namespace, dict):
            continue
        for key, value in list(namespace.items()):
            if value is orig:
                namespace[key] = wrapper
                count += 1
    return count


def _hook_steps() -> None:
    import pyexchangeserver

    failed = []
    for info in pkgutil.walk_packages(pyexchangeserver.__path__, "pyexchangeserver."):
        try:
            importlib.import_module(info.name)
        except Exception as exc:  # noqa: BLE001 - a module that cannot load alone is skipped
            failed.append(f"{info.name}: {type(exc).__name__}")
    if failed:
        emit(ev="note", what="modules not imported", items=failed)
    # A step the code does not have is skipped and noted, not an error: the harness measures
    # older code beside this one's (``SEND1_WORKTREE``), and a later change may rename a step.
    # ``analyze.py`` prints the note, so that a missing step is not missed.
    absent = []
    for module_name, attr, *named in (*_STEPS, *_OPTIONAL_STEPS):
        try:
            orig = getattr(importlib.import_module(module_name), attr)
        except (ImportError, AttributeError):
            absent.append(f"{module_name.removeprefix('pyexchangeserver.')}.{attr}")
            continue
        default = attr if attr not in ("decode", "encode") else f"wbxml_{attr}"
        label = named[0] if named else default
        _replace_everywhere(orig, _wrap(label, orig))
    for module_name, class_name, method, label in _OPTIONAL_METHODS:
        try:
            owner = getattr(importlib.import_module(module_name), class_name)
            setattr(owner, method, _wrap(label, getattr(owner, method)))
        except (ImportError, AttributeError):
            absent.append(f"{module_name.removeprefix('pyexchangeserver.')}.{class_name}.{method}")
    if absent:
        emit(ev="note", what="steps not in this code", items=absent)

    from pyexchangeserver.smtp.outbound import OutboundRelay

    relay_methods = ("_load_due", "_settle", "_attempt", "_generate_dsn")
    # The steps of one message (read, sign, send), where the code has them.
    relay_methods += tuple(
        m for m in ("_relay_one", "_read_message", "_sign") if hasattr(OutboundRelay, m)
    )
    for method in relay_methods:
        setattr(OutboundRelay, method, _wrap(f"relay{method}", getattr(OutboundRelay, method)))

    import aiosmtplib
    import dkim

    for attr in ("sign", "arc_sign", "verify", "arc_verify", "rfc822_parse"):
        orig = getattr(dkim, attr)
        setattr(dkim, attr, _wrap(f"dkim.{attr}", orig))
    aiosmtplib.SMTP.sendmail = _wrap("smtp.sendmail", aiosmtplib.SMTP.sendmail)
    # A large message streams: it never reaches ``sendmail`` or ``dkim.sign``.
    try:
        from pyexchangeserver.smtp import outbound, outstream
    except ImportError:  # the code before the item
        return
    for module, attr, label in (
        (outstream, "send_streamed", "smtp.send_streamed"),
        (outbound, "sign_wire_stream", "dkim.sign_wire_stream"),
    ):
        orig = getattr(module, attr, None)
        if orig is not None:
            _replace_everywhere(orig, _wrap(label, orig))


def main() -> int:
    threading.Thread(target=_writer, name="send1-probe", daemon=True).start()
    atexit.register(_stop.set)
    _hook_email()
    _hook_base64()
    _hook_sqlalchemy()
    _hook_trim()
    _hook_steps()
    _hook_slots()
    _set_constants()
    emit(ev="ready", pid=os.getpid())
    from pyexchangeserver.__main__ import main as server_main

    try:
        return server_main([])
    finally:
        _stop.set()
        time.sleep(0.3)


if __name__ == "__main__":
    raise SystemExit(main())
