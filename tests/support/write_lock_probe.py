"""The lock probe: what runs while a thread holds SQLite's one write lock.

A send used to run inside the request's single write transaction -- ``BEGIN IMMEDIATE`` at the first
statement, held to the commit (``store/database.py``) -- so every whole-message parse, serialization
and attachment decode of the send happened with every other writer waiting, and giving up after the
5 s busy timeout. The rule now is that none of them runs while a write transaction is open. This
module checks the rule without a clock, so a test of it is deterministic::

    with lock_probe() as probe:
        await send(...)
    probe.assert_nothing_inside_lock()
    probe.assert_whole_parses(1)

Until it exits, ``lock_probe`` records:

* per thread, when a write transaction is open: from the moment ``BEGIN IMMEDIATE`` has executed
  on a connection until that connection's commit or rollback has returned. The transaction is the
  thread's that ran the ``BEGIN IMMEDIATE``. A session holds no lock before its first statement
  (that statement issues it), and a transaction already open when the probe started is not seen;
* every email-package parse (with whether it was header-only), serialization
  (``Message.as_bytes`` / ``as_string``, and the message the lean composer writes, below) and
  payload decode (``Message.get_payload(decode=True)``, and the decode that ``parse_message``'s
  lean tree makes of a base64 part as the parser sets it: ``headerguard.DecodedMessage``, the same
  decode made earlier) of at least ``threshold`` bytes, with its call site and whether the thread
  that ran it had a write transaction open at that moment. Only the thread's own transaction
  counts: a thread without one blocks nobody, whatever another thread holds;
* SQLite's own memory over the block (``LockProbe.sqlite_memory``).

A parse is counted at the pieces a ``FeedParser`` is given (``FeedParser.feed``), where every parse
of the email package ends up: ``BytesParser.parsebytes`` and ``parse``, the text ``Parser``,
``message_from_bytes``, and the parse layer (``headerguard.parse_bytes`` and the structure check
give the parser the message in 64 KiB pieces and never call ``parsebytes``). One ``FeedParser`` is
one parse, whatever it is called through. It is recorded as soon as it has been given ``threshold``
characters, so a parse that runs inside the lock is seen while it runs, and one that stops early
(the entity limit) is seen by what it read; its size follows what it is given until it ends. A
header-only read of a message's header block is a small parse and is not large; a header block
that is itself large is a large header-only parse.

The lean composer (``compose.AttachedFiles``) makes a message of
megabytes without ``Message.as_bytes``: it serializes a skeleton with a small placeholder in each
file's part, and writes the files' base64 into the message in pieces (``AttachedFiles._fill``). The
message it writes is a serialization like any other, and is recorded as one (``how`` is
``"AttachedFiles"``, the call site the composer's caller) when it is at least ``threshold``
bytes. When a placeholder is not found the composer encodes the files into the tree and
serializes it with ``Message.as_bytes``, which is recorded as it always was and not a second
time.

**A hash** is the other thing a message costs under the lock besides its parse: the blob store
finds a body or a file by its SHA-256 (``store.blobstore.Blob``), and hashing 45 MiB takes 84 ms
of the lock for every row that holds it, unless the hash was taken beforehand and carried.
``hashlib.sha256`` is hooked, and a hash that has been given ``threshold``
bytes (at its construction or by ``update``, whichever reaches it) is recorded as a ``"hash"``
operation like a parse, with the call site and the write transaction its thread had open at that
moment. It sees every SHA-256 of the process taken through ``hashlib.sha256`` (the audit's, the
duplicate check's, the blob store's), not only the store's: a path that hashes a message under the
lock for another reason is found as well, and named by its call site. Its size follows what it is
given until it ends. A digest the hook hands out is the real object behind a thin counting wrapper.

The patches are class attributes and class-level ``Engine`` events, so they reach every thread and
every engine, whenever it was made. They are put back exactly on exit, even when the body raised.

``slow_first_large_parse`` is the other half: it makes the first large whole-message parse sleep, so
that a test of several writers has a preparation that is slow on purpose. Inside the lock the sleep
holds the others up until their 5 s timeout; outside it, they never notice. The sleep comes when the
parser has been given ``threshold`` characters, before the rest is read.

SQLite's memory is read through ctypes from ``sqlite3_memory_used`` and
``sqlite3_memory_highwater``. ``tracemalloc`` cannot see it: SQLite copies each blob it is handed to
bind (and stores the row, and keeps its page cache) in memory of its own, so the peak of a send is
more than the interpreter's. The counters are the process's: every thread, every connection.

**The write set** is the other thing a send costs and the lock probe does not see: how many bytes
the code asks the database to write, and into which table. A message was stored several times
(the recipient's copy, the outbound row, the Sent copy, each file again), and the shared store
makes it one. ``write_set`` records, until its block ends, every byte string that reaches a row,
from the three ways the server writes one::

    with write_set() as writes:
        await send(...)
    assert writes.written("outbound_message") == message_length

* **blob I/O** (``store.blobio.write_blob``): a blob of 256 KiB or more is INSERTed as
  ``zeroblob(N)`` and written into its row in pieces; the bytes written are the length of what
  ``write_blob`` is given;
* **a copy inside SQLite** (``store.blobio.copy_blob``): a copied item's blob goes row to row, and
  its ``length`` is written to the new row;
* **a bound value** of an INSERT or an UPDATE (every blob below 256 KiB, and every other column):
  the size of a ``bytes`` value, per table and per column. The column is read off the statement
  text, position by position (``bound_slots``); where the text is not understood the bytes are the
  table's, in the column ``"?"``, so a table's total is never short. A ``str`` value is recorded as
  text, apart from the bytes (``written(..., text=True)``): the message text of an item is
  megabytes on its own and is not what ``blob_data`` will hold.

The count is the bytes the code hands to the database, not the pages SQLite writes: a read mark
that rebuilds a row, and the zeroing that ``secure_delete`` does when a row is freed, are not
bytes any caller wrote and are not seen here (the harness's WAL growth sees them). A statement that
is rolled back was written all the same, and is counted. The hooks are the module attributes
``blobio.write_blob`` and ``blobio.copy_blob`` and a class-level ``Engine`` event, put back on
exit like the lock probe's; ``tests/harness/test_probe.py`` fails if another module opens a
blob for writing, which this probe would not see.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import email
import functools
import hashlib
import inspect
import os
import re
import sqlite3
import sys
import threading
import time
import weakref
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from email.feedparser import FeedParser
from email.message import Message
from types import ModuleType
from typing import Any, NamedTuple

import sqlalchemy
from sqlalchemy import event
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.engine import Engine

import pyexchangeserver
from pyexchangeserver.compose import AttachedFiles
from pyexchangeserver.content.headerguard import DecodedMessage
from pyexchangeserver.store import blobio

#: What counts as large: a whole message of a phone's photos is megabytes, a header block is not.
DEFAULT_THRESHOLD = 256 * 1024

_PACKAGE_DIR = os.path.dirname(os.path.abspath(pyexchangeserver.__file__)) + os.sep
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))) + os.sep

#: Files whose frames are never a call site. This module; the code between a caller and the hook it
#: set off (SQLAlchemy's event dispatch, contextlib); the email package (``BytesParser.parsebytes``
#: calls ``Parser.parsestr``, which feeds the ``FeedParser`` that is hooked); and the engine's begin
#: hook, which issues every ``BEGIN IMMEDIATE`` whoever asked for the transaction.
_PLUMBING = (
    os.path.abspath(__file__),
    os.path.abspath(contextlib.__file__),
    os.path.abspath(functools.__file__),
    os.path.dirname(os.path.abspath(email.__file__)) + os.sep,
    os.path.dirname(os.path.abspath(sqlalchemy.__file__)) + os.sep,
    _PACKAGE_DIR + "store" + os.sep + "database.py",
)


def _relative(path: str, base: str) -> str:
    if path.startswith(base):
        path = path[len(base) :]
    return path.replace(os.sep, "/")


def _call_chain(limit: int = 40) -> tuple[str, ...]:
    """Where the code running now was called from, innermost first, as ``file:function:line``.

    The frames inside ``src/pyexchangeserver``, with the file relative to the package: they are
    the server's own call sites. A call that never passed through the package (a test calling the
    parser itself) has the nearest other frame instead, relative to the repository, so a site is
    never empty.
    """
    package: list[str] = []
    nearest: str | None = None
    frame = sys._getframe(1)
    while frame is not None and len(package) < limit:
        filename = frame.f_code.co_filename
        # "<string>": code generated with exec (SQLAlchemy's decorators, dataclasses), never a site.
        path = None if filename.startswith("<") else os.path.abspath(filename)
        if path is not None and not path.startswith(_PLUMBING):
            where = f"{frame.f_code.co_name}:{frame.f_lineno}"
            if path.startswith(_PACKAGE_DIR):
                package.append(f"{_relative(path, _PACKAGE_DIR)}:{where}")
            elif nearest is None:
                nearest = f"{_relative(path, _ROOT)}:{where}"
        frame = frame.f_back
    return tuple(package) or (nearest or "?",)


def _size(data: Any) -> int:
    try:
        return len(data)
    except TypeError:
        return 0  # the parser itself will say what is wrong with it


@dataclass(eq=False)
class WriteTransaction:
    """A ``BEGIN IMMEDIATE`` that has executed: the write lock is held until ``released_at``."""

    thread: int
    #: The code that ran the statement which began it (not the engine's begin hook).
    site: str
    acquired_at: float
    released_at: float | None = None
    #: ``"commit"`` or ``"rollback"``, once it is over.
    end: str | None = None
    #: The holding thread's CPU time (user and system) when it took the lock and when it let it go.
    cpu_acquired: float = 0.0
    cpu_released: float | None = None

    @property
    def held(self) -> float:
        """Seconds the lock has been held (so far, while the transaction is open)."""
        until = time.monotonic() if self.released_at is None else self.released_at
        return until - self.acquired_at

    @property
    def cpu_held(self) -> float:
        """The CPU seconds the thread that held the lock spent while it held it (0 while it is
        open): what the hold costs on a box with nothing else to do, whatever else runs on this
        one. A thread that waits for the CPU or the disk does not add to it, as it does to
        :attr:`held`."""
        return 0.0 if self.cpu_released is None else self.cpu_released - self.cpu_acquired


@dataclass(eq=False)
class LargeOperation:
    """One parse, serialization, payload decode or hash of at least the probe's threshold."""

    #: ``"parse"``, ``"serialize"``, ``"decode"`` or ``"hash"``.
    kind: str
    #: The method: ``feed`` (a parse), ``as_bytes``, ``as_string``, ``AttachedFiles`` (the message
    #: the lean composer writes), ``get_payload`` or ``sha256``.
    how: str
    #: Bytes parsed (what the parser was given: it grows while a parse is in progress), or
    #: produced (characters, for ``as_string``), or hashed (what the digest was given).
    size: int
    #: A parse that was asked to stop at the header block.
    headers_only: bool
    #: The call chain, innermost first (see ``_call_chain``).
    stack: tuple[str, ...]
    thread: int
    #: The write transaction its own thread had open when it ran, if any.
    transaction: WriteTransaction | None

    @property
    def site(self) -> str:
        return self.stack[0]

    @property
    def in_write_transaction(self) -> bool:
        return self.transaction is not None

    def describe(self) -> str:
        if self.kind == "parse":
            what = "header-only parse" if self.headers_only else "whole-message parse"
        elif self.kind == "serialize":
            what = f"serialization ({self.how})"
        elif self.kind == "hash":
            what = "SHA-256"
        else:
            what = "attachment decode (get_payload(decode=True))"
        text = f"{what} of {self.size:,} bytes at {self.site}"
        if len(self.stack) > 1:
            text += f" (called from {' <- '.join(self.stack[1:4])})"
        if self.transaction is not None:
            text += f"; its thread held the write transaction begun at {self.transaction.site}"
        return text


@dataclass(eq=False)
class _Parse:
    """One ``FeedParser``: the characters it has been given, and its operation once it is large."""

    given: int = 0
    operation: LargeOperation | None = None


class _Parses:
    """What each ``FeedParser`` has been given so far, weakly (a parser that is dropped is
    forgotten). The feed parser is how every parse of the email package takes its input: a hook
    keeps one of these to know when a parse has become large, and how large it ended."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._by_parser: weakref.WeakKeyDictionary[Any, _Parse] = weakref.WeakKeyDictionary()

    def give(self, parser: Any, size: int) -> tuple[_Parse, int, int]:
        """Note ``size`` more characters for ``parser``: ``(its record, before, now)``."""
        with self._guard:
            parse = self._by_parser.setdefault(parser, _Parse())
            before = parse.given
            parse.given += size
            return parse, before, parse.given


class LockProbe:
    """What ``lock_probe`` recorded: ask it, or assert on it. Safe to read from any thread."""

    def __init__(self, threshold: int = DEFAULT_THRESHOLD) -> None:
        self.threshold = threshold
        self._guard = threading.Lock()
        self._operations: list[LargeOperation] = []
        self._transactions: list[WriteTransaction] = []
        #: The open ones, by ``id`` of the pool's proxy of the connection: the object the engine
        #: hands both its cursor events and ``do_commit`` / ``do_rollback``.
        self._open: dict[int, WriteTransaction] = {}
        #: What each ``FeedParser`` has been given, and the operation it is once it is large.
        self._parses = _Parses()
        self._sqlite: _SqliteWindow | None = None

    # ----------------------------------------------------------------------------- what it saw
    @property
    def operations(self) -> list[LargeOperation]:
        """Every large operation, in the order it ran."""
        with self._guard:
            return list(self._operations)

    @property
    def transactions(self) -> list[WriteTransaction]:
        """Every write transaction begun, in the order it began."""
        with self._guard:
            return list(self._transactions)

    def write_transaction_open(self, thread: int | None = None) -> bool:
        """Whether ``thread`` (default: this one) holds a write transaction now."""
        who = threading.get_ident() if thread is None else thread
        with self._guard:
            return any(txn.thread == who for txn in self._open.values())

    def parses(self) -> list[LargeOperation]:
        return [op for op in self.operations if op.kind == "parse"]

    def whole_parses(self) -> list[LargeOperation]:
        """The parses that were not header-only."""
        return [op for op in self.parses() if not op.headers_only]

    def serializations(self) -> list[LargeOperation]:
        return [op for op in self.operations if op.kind == "serialize"]

    def decodes(self) -> list[LargeOperation]:
        return [op for op in self.operations if op.kind == "decode"]

    def hashes(self) -> list[LargeOperation]:
        """The SHA-256 digests that were given the threshold's bytes or more."""
        return [op for op in self.operations if op.kind == "hash"]

    def sqlite_memory(self) -> SqliteMemory | None:
        """SQLite's own memory over this probe's block: as it is now while the block runs, and as
        it was when it ended after that. None where the counters cannot be read
        (:func:`sqlite_memory_available`)."""
        return self._sqlite.reading() if self._sqlite is not None else None

    def inside_lock(
        self,
        *,
        exclude_sites: Iterable[str] = (),
        include_header_only: bool = True,
        kinds: Iterable[str] | None = None,
    ) -> list[LargeOperation]:
        """The large operations that ran while their own thread held a write transaction.

        ``exclude_sites`` excuses an operation when any of its strings occurs in the call site or
        in any frame of the chain above it (``"rules/engine.py"`` excuses everything a rule
        action runs). A header-only parse of a large input counts unless ``include_header_only``
        is false. ``kinds`` narrows to some of ``"parse"``, ``"serialize"``, ``"decode"`` and
        ``"hash"`` (all of them by default).
        """
        patterns = (exclude_sites,) if isinstance(exclude_sites, str) else tuple(exclude_sites)
        wanted = None if kinds is None else frozenset([kinds] if isinstance(kinds, str) else kinds)
        return [
            op
            for op in self.operations
            if op.in_write_transaction
            and (wanted is None or op.kind in wanted)
            and (include_header_only or not (op.kind == "parse" and op.headers_only))
            and not any(pattern in frame for pattern in patterns for frame in op.stack)
        ]

    # ---------------------------------------------------------------------------- assertions
    def assert_nothing_inside_lock(
        self,
        *,
        exclude_sites: Iterable[str] = (),
        include_header_only: bool = True,
        kinds: Iterable[str] | None = None,
    ) -> None:
        """The rule: no large parse, serialization, decode or hash under a write
        transaction (``kinds`` narrows it)."""
        offending = self.inside_lock(
            exclude_sites=exclude_sites, include_header_only=include_header_only, kinds=kinds
        )
        if offending:
            raise AssertionError(
                f"{len(offending)} large operation(s) (at least {self.threshold:,} bytes) ran "
                "while their thread held the database write lock (BEGIN IMMEDIATE .. commit):\n"
                + "\n".join(f"  - {op.describe()}" for op in offending)
            )

    def assert_no_hash_inside_lock(self, *, exclude_sites: Iterable[str] = ()) -> None:
        """The hash rule: no SHA-256 of a message or a file runs under a write transaction, but
        where its bytes are first made there (``exclude_sites`` names them)."""
        self.assert_nothing_inside_lock(exclude_sites=exclude_sites, kinds=("hash",))

    def assert_whole_parses(self, count: int) -> None:
        """Exactly ``count`` large whole-message parses (reads of a header block do not count)."""
        parses = self.whole_parses()
        if len(parses) != count:
            raise AssertionError(
                f"expected {count} whole-message parse(s) of at least {self.threshold:,} bytes, "
                f"saw {len(parses)}:\n" + "\n".join(f"  - {op.describe()}" for op in parses)
            )

    # ------------------------------------------------------------ what the hooks call into
    def _record(self, kind: str, how: str, size: int, headers_only: bool = False) -> LargeOperation:
        stack = _call_chain()
        thread = threading.get_ident()
        with self._guard:
            mine = [txn for txn in self._open.values() if txn.thread == thread]
            operation = LargeOperation(
                kind=kind,
                how=how,
                size=size,
                headers_only=headers_only,
                stack=stack,
                thread=thread,
                transaction=mine[-1] if mine else None,
            )
            self._operations.append(operation)
        return operation

    def _given(self, parser: Any, size: int) -> None:
        """``FeedParser.feed``: ``parser`` is about to be given ``size`` more characters.

        One parser is one parse. It is recorded once it has been given ``threshold`` characters,
        with the call site and the write transaction of that moment (the thread that feeds a parser
        is the one that parses with it), and its size follows what it is given after that."""
        parse, _, given = self._parses.give(parser, size)
        if parse.operation is not None:
            parse.operation.size = given
        elif given >= max(self.threshold, 1):
            headers_only = bool(getattr(parser, "_headersonly", False))
            parse.operation = self._record("parse", "feed", given, headers_only)

    def _hashed(self, digest: _CountedHash, size: int) -> None:
        """``digest`` has been given ``size`` more bytes. One digest is one hash: it is recorded
        once it has been given ``threshold`` bytes, with the call site and the write transaction of
        that moment (the thread that feeds a digest is the one that hashes with it), and its size
        follows what it is given after that."""
        digest.given += size
        if digest.operation is not None:
            digest.operation.size = digest.given
        elif digest.given >= max(self.threshold, 1):
            digest.operation = self._record("hash", "sha256", digest.given)

    def _began(self, conn, cursor, statement, parameters, context, executemany) -> None:  # noqa: ANN001
        """``after_cursor_execute``: the write lock is taken once ``BEGIN IMMEDIATE`` has run."""
        if statement != "BEGIN IMMEDIATE":
            return
        txn = WriteTransaction(
            thread=threading.get_ident(),
            site=_call_chain()[0],
            acquired_at=time.monotonic(),
            cpu_acquired=time.thread_time(),
        )
        with self._guard:
            self._open[id(conn.connection)] = txn
            self._transactions.append(txn)

    def _ended(self, end: str, dbapi_connection: Any) -> None:
        with self._guard:
            txn = self._open.pop(id(dbapi_connection), None)
        if txn is not None:
            txn.released_at = time.monotonic()
            txn.cpu_released = time.thread_time()
            txn.end = end


def _nbytes(data: Any) -> int:
    """How many bytes a hash is given with ``data`` (a ``memoryview`` of any shape counts its
    bytes, not its items)."""
    if isinstance(data, memoryview):
        return data.nbytes
    return _size(data)


class _CountedHash:
    """A ``hashlib`` digest that tells its probe how many bytes it has been given. Everything else
    is the real digest's (``digest``, ``hexdigest``, ``name``, ``block_size``...), so the wrapper
    can stand wherever the digest did (``hmac`` takes ``hashlib.sha256`` as its digest too)."""

    __slots__ = ("_inner", "_probe", "given", "operation")

    def __init__(self, probe: LockProbe, inner: Any, given: int = 0) -> None:
        self._inner = inner
        self._probe = probe
        self.given = 0
        self.operation: LargeOperation | None = None
        if given:
            probe._hashed(self, given)

    def update(self, data: Any) -> None:
        self._inner.update(data)
        self._probe._hashed(self, _nbytes(data))

    def copy(self) -> _CountedHash:
        twin = _CountedHash(self._probe, self._inner.copy())
        twin.given, twin.operation = self.given, self.operation
        return twin

    def digest(self) -> bytes:
        return self._inner.digest()

    def hexdigest(self) -> str:
        return self._inner.hexdigest()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _Patches:
    """Class attributes (or a module's) replaced for a while, and put back exactly as they were."""

    def __init__(self) -> None:
        self._saved: list[tuple[type | ModuleType, str, bool, Any]] = []

    def replace(self, cls: type | ModuleType, name: str, make: Callable[[Any], Any]) -> None:
        """Set ``cls.name`` to ``make(the function it has now)``; a function, not a descriptor."""
        own = name in vars(cls)
        original = vars(cls)[name] if own else getattr(cls, name)
        self._saved.append((cls, name, own, original))
        setattr(cls, name, make(original))

    def restore(self) -> None:
        while self._saved:
            cls, name, own, original = self._saved.pop()
            if own:
                setattr(cls, name, original)
            else:
                delattr(cls, name)  # it was inherited: let it be inherited again


def _patch_email(probe: LockProbe, patches: _Patches) -> None:
    def parse(original: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(original)
        def feed(parser: Any, data: Any) -> Any:
            probe._given(parser, _size(data))
            return original(parser, data)

        return feed

    def serialize(how: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def make(original: Callable[..., Any]) -> Callable[..., Any]:
            @functools.wraps(original)
            def serializer(self: Any, *args: Any, **kwargs: Any) -> Any:
                out = original(self, *args, **kwargs)
                if len(out) >= probe.threshold:
                    probe._record("serialize", how, len(out))
                return out

            return serializer

        return make

    def fill(original: Callable[..., Any]) -> Callable[..., Any]:
        # The lean composer writes the message of a send without ``Message.as_bytes`` (which
        # serializes a skeleton): what ``_fill`` returns is the serialization. The long way, which
        # encodes the files into the tree, never reaches ``_fill``: ``as_bytes`` records it.
        @functools.wraps(original)
        def filled(self: Any, *args: Any, **kwargs: Any) -> Any:
            out = original(self, *args, **kwargs)
            if len(out) >= probe.threshold:
                probe._record("serialize", "AttachedFiles", len(out))
            return out

        return filled

    def payload(original: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(original)
        def get_payload(self: Any, i: Any = None, decode: bool = False) -> Any:
            out = original(self, i, decode)
            if decode and isinstance(out, bytes | bytearray) and len(out) >= probe.threshold:
                probe._record("decode", "get_payload", len(out))
            return out

        return get_payload

    def lean_decode(original: Callable[..., Any]) -> Callable[..., Any]:
        # The decode a lean tree makes as the parser sets a base64 leaf is the decode
        # ``get_payload(decode=True)`` made when the reader walked the tree: seen as one.
        @functools.wraps(original)
        def let_go(self: Any) -> Any:
            out = original(self)
            decoded = self._decoded
            if decoded is not None and len(decoded) >= probe.threshold:
                probe._record("decode", "get_payload", len(decoded))
            return out

        return let_go

    patches.replace(FeedParser, "feed", parse)
    patches.replace(Message, "as_bytes", serialize("as_bytes"))
    patches.replace(Message, "as_string", serialize("as_string"))
    patches.replace(AttachedFiles, "_fill", fill)
    patches.replace(Message, "get_payload", payload)
    patches.replace(DecodedMessage, "_let_go", lean_decode)


def _patch_hashlib(probe: LockProbe, patches: _Patches) -> None:
    def sha256(original: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(original)
        def counted(*args: Any, **kwargs: Any) -> Any:
            digest = original(*args, **kwargs)
            data = args[0] if args else kwargs.get("string", kwargs.get("data", b""))
            return _CountedHash(probe, digest, _nbytes(data))

        return counted

    patches.replace(hashlib, "sha256", sha256)


def _patch_dialect(probe: LockProbe, patches: _Patches) -> None:
    def ends(end: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        def make(original: Callable[..., Any]) -> Callable[..., Any]:
            @functools.wraps(original)
            def finish(dialect: Any, dbapi_connection: Any) -> Any:
                try:
                    return original(dialect, dbapi_connection)
                finally:
                    probe._ended(end, dbapi_connection)  # the lock is gone once this returns

            return finish

        return make

    patches.replace(SQLiteDialect_pysqlite, "do_commit", ends("commit"))
    patches.replace(SQLiteDialect_pysqlite, "do_rollback", ends("rollback"))


# ----------------------------------------------------------------------------- SQLite's memory


class SqliteMemory(NamedTuple):
    """SQLite's own memory over a probe's block, in bytes, as ``sqlite3_memory_used`` counts it:
    what SQLite has allocated for its page caches, its statements and the copies it makes of the
    values it is given to bind (a blob is copied, and the record is built from the copy)."""

    #: In use when the block began.
    start: int
    #: In use now (or when the block ended).
    used: int
    #: The most in use at any moment since the block began.
    peak: int

    @property
    def growth(self) -> int:
        """How far above its start SQLite's memory went."""
        return self.peak - self.start


class _SqliteCounters:
    """``sqlite3_memory_used`` and ``sqlite3_memory_highwater``, called through ctypes."""

    def __init__(self, library: ctypes.CDLL) -> None:
        library.sqlite3_memory_used.restype = ctypes.c_int64
        library.sqlite3_memory_highwater.restype = ctypes.c_int64
        library.sqlite3_memory_highwater.argtypes = [ctypes.c_int]
        self._library = library

    def used(self) -> int:
        return int(self._library.sqlite3_memory_used())

    def highwater(self, *, reset: bool = False) -> int:
        """The most ``used`` has been since the mark was last reset; with ``reset`` the mark begins
        again from ``used`` now, and the answer is the mark that ended."""
        return int(self._library.sqlite3_memory_highwater(1 if reset else 0))


def _moved_by_the_sqlite3_module(counters: _SqliteCounters) -> bool:
    """Whether Python's own ``sqlite3`` module moves these counters. It may be linked to another
    copy of the library, or have one built in, and the counters of the one loaded here would stay
    at zero; and a library built without memory statistics reads zero too.

    The counters are the process's: another thread freeing memory at that very moment could hide
    the megabyte, so the answer is yes if any of a few tries sees it."""
    size = 1 << 20
    for _ in range(3):
        before = counters.used()
        with contextlib.closing(sqlite3.connect(":memory:")) as connection:
            connection.execute("CREATE TABLE probe (b BLOB)")
            connection.execute("INSERT INTO probe VALUES (?)", (bytes(size),))
            if counters.used() - before >= size:
                return True
    return False


def _sqlite_library_names() -> Iterator[str]:
    yield "libsqlite3.so.0"
    yield "libsqlite3.dylib"
    found = ctypes.util.find_library("sqlite3")  # (slow: asked last)
    if found:
        yield found


@functools.cache
def _sqlite_counters() -> _SqliteCounters | None:
    """The counters of the SQLite library Python's ``sqlite3`` module runs on, or None where they
    cannot be read (no such shared library to load, or not the one the module uses)."""
    for name in _sqlite_library_names():
        try:
            counters = _SqliteCounters(ctypes.CDLL(name))
        except (OSError, AttributeError):
            continue
        if _moved_by_the_sqlite3_module(counters):
            return counters
    return None


def sqlite_memory_available() -> bool:
    """Whether :meth:`LockProbe.sqlite_memory` can read SQLite's memory on this machine."""
    return _sqlite_counters() is not None


_WINDOWS_GUARD = threading.Lock()
_OPEN_WINDOWS: list[_SqliteWindow] = []


class _SqliteWindow:
    """One probe's reading of SQLite's memory, from its start to now or to its end.

    The high-water mark is the process's, and there is one: a window begins by starting a new one.
    The peak that mark held so far belongs to every window already open (probes nest), so it is
    handed to them as it ends. A window starts from the mark it has just begun (what is in use at
    that moment), so its growth is never negative, whatever another thread frees meanwhile."""

    def __init__(self, counters: _SqliteCounters) -> None:
        self._counters = counters
        self._frozen: SqliteMemory | None = None
        with _WINDOWS_GUARD:
            before = counters.highwater(reset=True)
            for window in _OPEN_WINDOWS:
                window._carried = max(window._carried, before)
            self.start = counters.highwater()
            self._carried = self.start
            _OPEN_WINDOWS.append(self)

    def _read(self) -> SqliteMemory:
        used = self._counters.used()
        peak = max(self._carried, self._counters.highwater(), used)
        return SqliteMemory(self.start, used, peak)

    def reading(self) -> SqliteMemory:
        with _WINDOWS_GUARD:
            return self._frozen if self._frozen is not None else self._read()

    def close(self) -> None:
        with _WINDOWS_GUARD:
            self._frozen = self._read()
            _OPEN_WINDOWS.remove(self)


@contextmanager
def lock_probe(threshold: int = DEFAULT_THRESHOLD) -> Iterator[LockProbe]:
    """Record write transactions, large email operations and SQLite's memory until the block
    ends."""
    probe = LockProbe(threshold)
    patches = _Patches()
    listeners: list[tuple[str, Callable[..., Any]]] = []
    try:
        _patch_email(probe, patches)
        _patch_hashlib(probe, patches)
        _patch_dialect(probe, patches)
        # Keep the bound method: ``event.remove`` takes the very object ``event.listen`` was given.
        began = probe._began
        event.listen(Engine, "after_cursor_execute", began)
        listeners.append(("after_cursor_execute", began))
        counters = _sqlite_counters()
        if counters is not None:
            probe._sqlite = _SqliteWindow(counters)
        yield probe
    finally:
        try:
            if probe._sqlite is not None:
                probe._sqlite.close()
        finally:
            try:
                for identifier, listener in reversed(listeners):
                    event.remove(Engine, identifier, listener)
            finally:
                patches.restore()


@dataclass
class SlowPreparation:
    """What ``slow_first_large_parse`` did, to assert that the delay really happened."""

    seconds: float
    threshold: int
    #: True once a parse has been picked for the delay (while it sleeps, and after).
    fired: bool = False
    #: The thread whose parse was delayed.
    thread: int | None = None


@contextmanager
def slow_first_large_parse(
    seconds: float = 6.0,
    *,
    threshold: int = DEFAULT_THRESHOLD,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[SlowPreparation]:
    """Make the first large whole-message parse sleep ``seconds``, then behave.

    The sleep comes when the parser has been given ``threshold`` characters (the first piece that
    takes it there), before that piece and the rest of the message are read. Later parses, parses
    below ``threshold`` and header-only parses are not slowed. Exactly one thread is, however many
    parse at once. The default is longer than the 5 s busy timeout, so a writer that has to wait the
    preparation out fails. ``sleep`` is replaceable so that a test of the helper itself need not
    wait.
    """
    slow = SlowPreparation(seconds, threshold)
    claim = threading.Lock()
    parses = _Parses()

    def make(original: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(original)
        def feed(parser: Any, data: Any) -> Any:
            _, before, given = parses.give(parser, _size(data))
            limit = max(threshold, 1)
            if before < limit <= given and not getattr(parser, "_headersonly", False):
                with claim:
                    mine = not slow.fired
                    slow.fired = True
                if mine:
                    slow.thread = threading.get_ident()
                    sleep(seconds)
            return original(parser, data)

        return feed

    patches = _Patches()
    try:
        patches.replace(FeedParser, "feed", make)
        yield slow
    finally:
        patches.restore()


# ------------------------------------------------------------------------------- the write set
# What the code asks the database to write, per table and column:
# see the end of the module docstring.

#: How a write reached the database: incremental blob I/O, a copy inside SQLite, a bound value.
BLOB_IO = "blob_io"
COPY = "copy"
BOUND = "bound"

#: The column of a bound value whose statement was not understood.
UNKNOWN_COLUMN = "?"


def _unquote(name: str) -> str:
    """``name`` as written in SQL, less its quotes and its table or schema prefix."""
    return name.strip().rpartition(".")[2].strip("\"`[]'")


def _masked(text: str) -> str:
    """``text`` with everything inside a quoted string or a pair of parentheses blanked to ``_``
    (the outermost parentheses stay): the places where a top-level comma, ``WHERE`` or ``VALUES``
    is can then be found by searching the masked copy, and read from the original at the same
    index."""
    out: list[str] = []
    depth = 0
    quote = ""
    for char in text:
        if quote:
            out.append("_")
            quote = "" if char == quote else quote
        elif char in "'\"`":
            quote = char
            out.append("_")
        elif char == "(":
            out.append("(" if depth == 0 else "_")
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
            out.append(")" if depth == 0 else "_")
        else:
            out.append(char if depth == 0 else "_")
    return "".join(out)


def _top_level_commas(text: str) -> list[str]:
    """``text`` split at the commas that are not inside parentheses or quotes."""
    masked = _masked(text)
    parts: list[str] = []
    start = 0
    for index, char in enumerate(masked):
        if char == ",":
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def _placeholders(text: str) -> int:
    """How many ``?`` parameters ``text`` binds (a ``?`` inside a quoted string binds nothing)."""
    quote = ""
    count = 0
    for char in text:
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"`":
            quote = char
        elif char == "?":
            count += 1
    return count


_INSERT = re.compile(r"\s*INSERT\s+(?:OR\s+\w+\s+)?INTO\s+(?P<table>\S+?)\s*\(", re.IGNORECASE)
_UPDATE = re.compile(r"\s*UPDATE\s+(?:OR\s+\w+\s+)?(?P<table>\S+)\s+SET\s+", re.IGNORECASE)
_VALUES = re.compile(r"\s*VALUES\b", re.IGNORECASE)
_NEXT_ROW = re.compile(r"\s*,?\s*\(")
_AFTER_ASSIGNMENTS = re.compile(r"\b(?:WHERE|RETURNING|FROM)\b", re.IGNORECASE)


def bound_slots(statement: str) -> tuple[str, list[str | None]] | None:
    """The table an INSERT or UPDATE writes and, for each ``?`` of its text in order, the column
    that parameter is the value of (``None``: it is not a written value, such as the one in the
    ``WHERE``). ``None`` for any other statement, or one this does not understand (a
    ``DEFAULT VALUES``, an ``INSERT .. SELECT``, a row whose cells are not its columns)::

        INSERT INTO item (subject, mime_blob) VALUES (?, ?)
            ->  item, [subject, mime_blob]
        UPDATE item SET change_number=?, size=? WHERE item.id = ?
            ->  item, [change_number, size, None]
    """
    insert = _INSERT.match(statement)
    if insert is not None:
        masked = _masked(statement)
        opening = insert.end() - 1
        closing = masked.index(")", opening)
        columns = [_unquote(c) for c in statement[opening + 1 : closing].split(",")]
        values = _VALUES.match(masked, closing + 1)
        if values is None:
            return None
        slots: list[str | None] = []
        position = values.end()
        rows = 0
        while (row := _NEXT_ROW.match(masked, position)) is not None:
            opening = row.end() - 1
            closing = masked.index(")", opening)
            cells = _top_level_commas(statement[opening + 1 : closing])
            if len(cells) != len(columns):
                return None
            for column, cell in zip(columns, cells, strict=True):
                slots.extend([column] * _placeholders(cell))
            position = closing + 1
            rows += 1
        return (_unquote(insert.group("table")), slots) if rows else None
    update = _UPDATE.match(statement)
    if update is not None:
        rest = statement[update.end() :]
        end = _AFTER_ASSIGNMENTS.search(_masked(rest))
        assignments = rest[: end.start()] if end is not None else rest
        slots = []
        for assignment in _top_level_commas(assignments):
            name, equals, value = assignment.partition("=")
            if not equals:
                return None
            slots.extend([_unquote(name)] * _placeholders(value))
        slots.extend([None] * _placeholders(rest[len(assignments) :]))
        return _unquote(update.group("table")), slots
    return None


@dataclass(frozen=True, slots=True)
class Write:
    """One value the code asked the database to write."""

    #: :data:`BLOB_IO`, :data:`COPY` or :data:`BOUND`.
    kind: str
    table: str
    column: str
    #: Bytes (a ``str`` value: its length in UTF-8).
    size: int
    #: A ``str`` value, counted apart from the bytes.
    text: bool
    #: The code that asked: the nearest frame of the server outside the blob I/O helpers.
    site: str
    thread: int


def _blob_size(value: Any) -> int | None:
    if isinstance(value, memoryview):
        return value.nbytes
    if isinstance(value, bytes | bytearray):
        return len(value)
    return None


class WriteSet:
    """What :func:`write_set` recorded. Safe to read from any thread.

    ``written`` is the number to assert on. ``text=True`` asks for the ``str`` values instead of
    the bytes; ``kinds`` narrows to some of :data:`BLOB_IO`, :data:`COPY` and :data:`BOUND`."""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._writes: list[Write] = []

    @property
    def writes(self) -> list[Write]:
        """Every write, in the order it was asked for."""
        with self._guard:
            return list(self._writes)

    def _select(
        self,
        table: str | None,
        column: str | None,
        kinds: Iterable[str] | None,
        text: bool,
    ) -> list[Write]:
        wanted = None if kinds is None else frozenset([kinds] if isinstance(kinds, str) else kinds)
        return [
            w
            for w in self.writes
            if w.text == text
            and (table is None or w.table == table)
            and (column is None or w.column == column)
            and (wanted is None or w.kind in wanted)
        ]

    def written(
        self,
        table: str | None = None,
        column: str | None = None,
        *,
        kinds: Iterable[str] | None = None,
        text: bool = False,
    ) -> int:
        """The bytes written into ``table`` (all tables), ``column`` (all its columns)."""
        return sum(w.size for w in self._select(table, column, kinds, text))

    def sizes(
        self,
        table: str,
        column: str | None = None,
        *,
        kinds: Iterable[str] | None = None,
        text: bool = False,
    ) -> list[int]:
        """The size of each value written into ``table``, in order: how many blobs, and how big."""
        return [w.size for w in self._select(table, column, kinds, text)]

    def by_table(self, *, text: bool = False) -> dict[str, int]:
        """``{table: bytes}``, the tables that were written to only."""
        totals: dict[str, int] = {}
        for w in self._select(None, None, None, text):
            totals[w.table] = totals.get(w.table, 0) + w.size
        return dict(sorted(totals.items()))

    def by_column(self, *, text: bool = False) -> dict[tuple[str, str], int]:
        """``{(table, column): bytes}``."""
        totals: dict[tuple[str, str], int] = {}
        for w in self._select(None, None, None, text):
            key = (w.table, w.column)
            totals[key] = totals.get(key, 0) + w.size
        return dict(sorted(totals.items()))

    def describe(self) -> str:
        """The writes summed per table, column and way, for a failure message: every bytes value,
        and the text of a column only when it comes to a kilobyte (a message body, not a name)."""
        sums: dict[tuple[str, str, str, bool], tuple[int, int]] = {}
        for w in self.writes:
            key = (w.table, w.column, w.kind, w.text)
            count, total = sums.get(key, (0, 0))
            sums[key] = (count + 1, total + w.size)
        lines = [
            f"  {table}.{column} {kind}{' (text)' if text else ''}: "
            f"{count} write(s), {total:,} bytes"
            for (table, column, kind, text), (count, total) in sorted(sums.items())
            if not text or total >= 1024
        ]
        return "\n".join(lines) or "  (nothing)"

    def assert_written(
        self,
        table: str,
        expected: int,
        column: str | None = None,
        *,
        kinds: Iterable[str] | None = None,
    ) -> None:
        """``written(table, column)`` is exactly ``expected``."""
        got = self.written(table, column, kinds=kinds)
        if got != expected:
            raise AssertionError(
                f"expected {expected:,} bytes written into {table}"
                f"{'.' + column if column else ''}, saw {got:,}:\n" + self.describe()
            )

    # ------------------------------------------------------------ what the hooks call into
    def _add(self, kind: str, table: str, column: str, size: int, *, text: bool = False) -> None:
        chain = _call_chain()
        site = next((f for f in chain if not f.startswith("store/blobio.py:")), chain[0])
        write = Write(kind, table, column, size, text, site, threading.get_ident())
        with self._guard:
            self._writes.append(write)

    def _statement(self, conn, cursor, statement, parameters, context, executemany) -> None:  # noqa: ANN001
        """``before_cursor_execute``: the bound values of an INSERT or an UPDATE."""
        if statement.lstrip()[:6].upper() not in ("INSERT", "UPDATE"):
            return
        try:
            understood = bound_slots(statement)
        except (ValueError, IndexError):  # (a statement this does not read: never one it breaks)
            understood = None
        table = understood[0] if understood is not None else _statement_table(statement)
        slots = understood[1] if understood is not None else []
        # (one statement of several rows, ``insertmanyvalues``, is executed with ONE tuple of all
        # their values; ``executemany`` is a list of tuples)
        groups = parameters if executemany and isinstance(parameters, list) else [parameters]
        for group in groups:
            values = group.values() if isinstance(group, Mapping) else group or ()
            aligned = len(slots) == len(values) if isinstance(values, Sequence) else False
            for index, value in enumerate(values):
                size = _blob_size(value)
                text = size is None and isinstance(value, str)
                if size is None and not text:
                    continue
                column = slots[index] if aligned else UNKNOWN_COLUMN
                if column is None:  # a value in the WHERE
                    continue
                if text:
                    assert isinstance(value, str)
                    if not value:
                        continue
                    size = len(value) if value.isascii() else len(value.encode("utf-8"))
                assert size is not None
                self._add(BOUND, table, column or UNKNOWN_COLUMN, size, text=text)

    def _wrap_blob_io(self, kind: str, size_argument: str) -> Callable[[Any], Any]:
        """The wrapper of ``blobio.write_blob`` (``size_argument`` ``"data"``) or ``copy_blob``
        (``"length"``): the arguments are read by name, so a signature the helpers change is a
        failure here and not a count of something else."""

        def make(original: Callable[..., Any]) -> Callable[..., Any]:
            signature = inspect.signature(original)

            @functools.wraps(original)
            def traced(*args: Any, **kwargs: Any) -> Any:
                result = original(*args, **kwargs)
                named = signature.bind(*args, **kwargs).arguments
                size = named[size_argument]
                if not isinstance(size, int):
                    size = _blob_size(size) or 0
                self._add(kind, named["table"], named["column"], size)
                return result

            return traced

        return make


def _statement_table(statement: str) -> str:
    """The table of an INSERT or UPDATE that :func:`bound_slots` did not read, as well as it can be
    told (``"?"`` if not at all): its bytes are still counted, against the table."""
    found = re.match(
        r"\s*(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|UPDATE(?:\s+OR\s+\w+)?)\s+(\S+)", statement, re.I
    )
    return _unquote(found.group(1)) if found else UNKNOWN_COLUMN


@contextmanager
def write_set() -> Iterator[WriteSet]:
    """Record the bytes the code writes to the database until the block ends (see the module
    docstring). Every hook is put back on exit, even when the body raised; probes nest."""
    writes = WriteSet()
    patches = _Patches()
    hook = writes._statement
    try:
        patches.replace(blobio, "write_blob", writes._wrap_blob_io(BLOB_IO, "data"))
        patches.replace(blobio, "copy_blob", writes._wrap_blob_io(COPY, "length"))
        event.listen(Engine, "before_cursor_execute", hook)
        yield writes
    finally:
        try:
            event.remove(Engine, "before_cursor_execute", hook)
        finally:
            patches.restore()
