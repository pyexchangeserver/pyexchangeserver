"""The lock probe (``tests/support/write_lock_probe.py``) tests itself.

The send tests rest on this helper to say that no whole-message parse,
serialization or attachment decode runs while a write transaction is open, so it is checked here
against a real file-backed SQLite database (the ``factory`` fixture), with messages built by the
stdlib email package. These are not failing-first tests: the helper is new.

Later the probe changed what it hooks, and gained a reading: the parse layer feeds the
standard library's ``FeedParser`` in pieces and never calls ``BytesParser.parsebytes``, so parses
are counted where every parse of the email package ends up, ``FeedParser.feed``. The last sections
of this file pin that, and SQLite's own memory reading. Two tests changed with it, because they
pinned the name of what was patched (``_PATCHED``, which ``test_everything_is_put_back_*`` and
``test_probes_nest_*`` read, and ``test_the_slow_helper_puts_the_parser_back``); no expectation of
any ``test_send1_*`` test was lowered.

The probe also learned a message it could not see: the lean composer
(``compose.AttachedFiles``) writes a message of megabytes without ``Message.as_bytes``, which
serializes only a skeleton with a placeholder in each file's part. Its output is recorded as a
serialization of its own, so ``assert_nothing_inside_lock`` still sees a composition inside a write
transaction; the tests under "the lean composer" pin that, and ``_PATCHED`` lists the hook too.

The probe also has the write set (``write_set``: the bytes the code asks the database to
write, per table and column). It is a context manager of its own and changes nothing the lock probe
does, so no test above it is affected; the tests under "the write set" are at the end of this file.

The bytes of a message's body and of a file are in the rows of ``blob_data``, not in the columns
of the rows that refer to them: two tests of "the write set" that once named
``item.mime_blob`` and ``attachment.content`` for what ``create_item`` and ``copy_item`` write now
name ``blob_data.data`` (and the header block, ``item.mime_head``); the probe, and the tests of
what it counts, are as they were.

A fourth large operation is the SHA-256 (``hashlib.sha256``): the blob
store finds a body or a file by its hash, and a hash taken under the lock is the lock held for the
hashing. The section "the hash" at the end of this file pins it; ``_PATCHED`` lists the hook too.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import io
import os
import random
import sqlite3
import textwrap
import threading
import time
from collections.abc import Callable
from email import policy
from email.feedparser import BytesFeedParser, FeedParser
from email.message import EmailMessage, Message
from email.parser import BytesHeaderParser, BytesParser, Parser
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.dialects.sqlite.pysqlite import SQLiteDialect_pysqlite
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

import pyexchangeserver
import write_lock_probe
from pyexchangeserver.compose import AttachedFiles
from pyexchangeserver.content.headerguard import (
    COMPAT32_POLICY,
    check_mime_structure,
    parse_bytes,
    parse_headers,
)
from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    SpecialFolder,
    blobio,
    copy_item,
    create_item,
    create_user,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from write_lock_probe import (
    BLOB_IO,
    BOUND,
    COPY,
    DEFAULT_THRESHOLD,
    UNKNOWN_COLUMN,
    LockProbe,
    bound_slots,
    lock_probe,
    slow_first_large_parse,
    write_set,
)

PHOTO = 512 * 1024


def _message(photo_bytes: int) -> bytes:
    """A phone's message: a line of text and one photo of random bytes (base64 adds a third)."""
    message = EmailMessage()
    message["From"] = "alice@example.invalid"
    message["To"] = "bob@example.invalid"
    message["Subject"] = "Photos"
    message.set_content("Photos attached.\n")
    message.add_attachment(
        random.Random(1).randbytes(photo_bytes),
        maintype="image",
        subtype="jpeg",
        filename="IMG_0001.jpg",
    )
    return message.as_bytes()


# Built once, and before any probe is on: building a message serializes it.
@pytest.fixture(scope="module")
def large() -> bytes:
    return _message(PHOTO)


@pytest.fixture(scope="module")
def small() -> bytes:
    return _message(1024)


def parse(raw: bytes, headersonly: bool = False) -> EmailMessage:
    return BytesParser(policy=policy.default).parsebytes(raw, headersonly)


def _begin(session: Session) -> None:
    """Run a statement: a session's ``BEGIN IMMEDIATE`` is issued by its first one."""
    session.execute(text("SELECT 1"))


def _in_thread(work: Callable[[], object]) -> int:
    """Run ``work`` in another thread, to its end; its ident. What it raised is raised here."""
    outcome: dict[str, Any] = {}

    def run() -> None:
        outcome["ident"] = threading.get_ident()
        try:
            work()
        except BaseException as error:  # noqa: BLE001 - re-raised in the caller
            outcome["error"] = error

    worker = threading.Thread(target=run)
    worker.start()
    worker.join()
    if "error" in outcome:
        raise outcome["error"]
    return outcome["ident"]


# ---------------------------------------------------------------------- the write transaction
def test_a_large_parse_inside_a_write_transaction_is_inside_the_lock(
    factory: sessionmaker[Session], large: bytes
) -> None:
    with lock_probe() as probe:
        with session_scope(factory) as session:
            _begin(session)
            assert probe.write_transaction_open()
            parse(large)
        assert not probe.write_transaction_open()
        parse(large)

    inside, outside = probe.whole_parses()
    assert inside.size == outside.size == len(large)
    assert inside.in_write_transaction
    assert not outside.in_write_transaction
    assert probe.inside_lock() == [inside]
    (txn,) = probe.transactions
    assert inside.transaction is txn
    assert txn.thread == threading.get_ident()
    assert txn.end == "commit"
    assert txn.released_at is not None
    assert txn.held >= 0
    with pytest.raises(AssertionError):
        probe.assert_nothing_inside_lock()


def test_a_hold_is_told_in_cpu_seconds_as_well_as_in_seconds(
    factory: sessionmaker[Session],
) -> None:
    """``held`` is the lock's time on the wall, which a loaded box stretches; ``cpu_held`` is the
    CPU the holding thread spent while it held the lock. A thread that sleeps with the lock holds
    it and spends none; one that works spends about what it held it for."""
    with lock_probe() as probe:
        with session_scope(factory) as session:
            _begin(session)
            time.sleep(0.2)
        with session_scope(factory) as session:
            _begin(session)
            until = time.thread_time() + 0.2
            while time.thread_time() < until:
                pass

    slept, worked = probe.transactions
    assert slept.held >= 0.2 and slept.cpu_held < 0.1, (slept.held, slept.cpu_held)
    assert worked.cpu_held >= 0.2 and worked.held >= worked.cpu_held - 0.05
    assert probe.write_transaction_open() is False


def test_a_rollback_ends_the_write_transaction_too(
    factory: sessionmaker[Session], large: bytes
) -> None:
    with lock_probe() as probe:
        with pytest.raises(RuntimeError), session_scope(factory) as session:
            _begin(session)
            assert probe.write_transaction_open()
            raise RuntimeError("the send failed")
        assert not probe.write_transaction_open()
        parse(large)

    (txn,) = probe.transactions
    assert txn.end == "rollback"
    probe.assert_nothing_inside_lock()


def test_a_session_that_has_run_no_statement_holds_no_lock(
    factory: sessionmaker[Session], large: bytes
) -> None:
    """``BEGIN IMMEDIATE`` is issued lazily, by the first statement (``store/database.py``)."""
    with lock_probe() as probe, session_scope(factory):
        parse(large)

    assert probe.transactions == []
    probe.assert_nothing_inside_lock()


def test_only_the_threads_own_transaction_counts(
    factory: sessionmaker[Session], large: bytes
) -> None:
    def work_in_a_transaction() -> None:
        with session_scope(factory) as session:
            _begin(session)
            parse(large)

    with lock_probe() as probe:

        def work_beside_a_transaction() -> None:
            assert not probe.write_transaction_open()  # the main thread's is not this one's
            parse(large)

        with session_scope(factory) as session:
            _begin(session)  # this thread holds the write lock ...
            assert probe.write_transaction_open(threading.get_ident())
            beside = _in_thread(work_beside_a_transaction)  # ... while another one parses
        within = _in_thread(work_in_a_transaction)  # and the other way round

    parsed_beside, parsed_within = probe.whole_parses()
    assert parsed_beside.thread == beside != threading.get_ident()
    assert not parsed_beside.in_write_transaction
    assert parsed_within.thread == within
    assert parsed_within.in_write_transaction
    assert parsed_within.transaction is not None
    assert parsed_within.transaction.thread == within
    assert probe.inside_lock() == [parsed_within]


# ----------------------------------------------------------------------- what is recorded
def test_a_header_only_parse_is_recorded_with_its_flag_and_a_small_parse_is_not(
    large: bytes, small: bytes
) -> None:
    with lock_probe() as probe:
        parse(large, headersonly=True)
        BytesHeaderParser().parsebytes(large)  # asks for headersonly itself
        parse(large)
        parse(small)

    assert [(op.kind, op.headers_only, op.size) for op in probe.operations] == [
        ("parse", True, len(large)),
        ("parse", True, len(large)),
        ("parse", False, len(large)),
    ]
    assert probe.whole_parses() == probe.operations[2:]


def test_a_parse_is_large_at_the_threshold_and_the_threshold_can_be_changed(small: bytes) -> None:
    with lock_probe(threshold=len(small)) as at_it:
        parse(small)
    with lock_probe(threshold=len(small) + 1) as above_it:
        parse(small)
    with lock_probe() as default:
        parse(small)

    assert len(at_it.whole_parses()) == 1
    assert above_it.operations == []
    assert default.operations == []
    assert default.threshold == DEFAULT_THRESHOLD == 256 * 1024


def test_serialization_and_payload_decode_are_recorded(large: bytes, small: bytes) -> None:
    message, little = parse(large), parse(small)
    photo = next(message.iter_attachments())
    little_photo = next(little.iter_attachments())

    with lock_probe() as probe:
        message.as_bytes()
        message.as_string()  # an EmailMessage's own as_string calls Message's: still one record
        photo.get_payload(decode=True)
        photo.get_content()  # the content manager decodes through get_payload too
        photo.get_payload()  # not a decode
        little.as_bytes()
        little.as_string()
        little_photo.get_payload(decode=True)

    assert [(op.kind, op.how) for op in probe.operations] == [
        ("serialize", "as_bytes"),
        ("serialize", "as_string"),
        ("decode", "get_payload"),
        ("decode", "get_payload"),
    ]
    assert [op.size for op in probe.decodes()] == [PHOTO, PHOTO]
    assert all(op.size >= DEFAULT_THRESHOLD for op in probe.serializations())
    assert probe.parses() == []


def test_serialization_and_decode_under_a_transaction_are_inside_the_lock(
    factory: sessionmaker[Session], large: bytes
) -> None:
    message = parse(large)
    photo = next(message.iter_attachments())

    with lock_probe() as probe, session_scope(factory) as session:
        _begin(session)
        message.as_bytes()
        photo.get_payload(decode=True)

    assert [op.kind for op in probe.inside_lock()] == ["serialize", "decode"]


# ------------------------------------------------------------- the lean composer
def _lean_composition(file_bytes: int) -> bytes:
    """A message composed the way the lean composers compose one: a tree
    with a small placeholder in the file's part, and the file's base64 written in pieces into the
    message (``compose.AttachedFiles``). ``Message.as_bytes`` only serializes the skeleton, a few
    hundred bytes, so the message of megabytes is made without it."""
    message = EmailMessage(policy=policy.default)
    message["From"] = "alice@example.invalid"
    message["To"] = "bob@example.invalid"
    message.set_content("Photos attached.\n")
    files = AttachedFiles(message)
    files.append(
        [
            Attachment(
                attach_number=0,
                name="IMG_0001.jpg",
                content_type="image/jpeg",
                content=random.Random(1).randbytes(file_bytes),
                is_inline=False,
            )
        ],
        0,
    )
    return files.as_bytes()


def test_a_lean_composition_is_a_serialization_and_inside_the_lock_under_a_transaction(
    factory: sessionmaker[Session],
) -> None:
    """The probe watches ``Message.as_bytes``, and the lean composer does not make its message with
    it: its output is recorded as a serialization of its own (``AttachedFiles``) or a composition
    inside a write transaction would go unseen, everywhere the suite asserts that none runs."""
    with lock_probe() as probe:
        with session_scope(factory) as session:
            _begin(session)
            inside = _lean_composition(PHOTO)
        outside = _lean_composition(PHOTO)

    assert [(op.kind, op.how) for op in probe.operations] == [("serialize", "AttachedFiles")] * 2
    assert [op.size for op in probe.serializations()] == [len(inside), len(outside)]
    assert len(inside) >= DEFAULT_THRESHOLD
    assert [op.in_write_transaction for op in probe.serializations()] == [True, False]
    assert [op.how for op in probe.inside_lock()] == ["AttachedFiles"]
    with pytest.raises(AssertionError) as failure:
        probe.assert_nothing_inside_lock()
    report = str(failure.value)
    assert "1 large operation(s)" in report and "serialization (AttachedFiles)" in report
    assert "compose.py:as_bytes" in report, "the site is the composer's, not the probe's"


def test_the_same_lean_composition_outside_a_transaction_passes(
    factory: sessionmaker[Session],
) -> None:
    with lock_probe() as probe:
        _lean_composition(PHOTO)
        with session_scope(factory) as session:
            _begin(session)  # a transaction, with nothing large in it
        assert not probe.write_transaction_open()

    assert [op.how for op in probe.serializations()] == ["AttachedFiles"]
    probe.assert_nothing_inside_lock()


def test_a_lean_composition_below_the_threshold_is_not_recorded(
    factory: sessionmaker[Session],
) -> None:
    with lock_probe() as probe, session_scope(factory) as session:
        _begin(session)
        small = _lean_composition(1024)

    assert len(small) < DEFAULT_THRESHOLD
    assert probe.operations == []
    with lock_probe(threshold=1024) as probe:
        _lean_composition(2048)
    assert [op.how for op in probe.serializations()] == ["AttachedFiles"]


def test_the_long_way_is_one_serialization_not_two(monkeypatch: pytest.MonkeyPatch) -> None:
    """When a placeholder is not found the composer encodes the files into the tree and serializes
    it with ``Message.as_bytes``, which the probe already records: not recorded a second time."""
    monkeypatch.setattr(AttachedFiles, "_places", lambda self, skeleton: None)

    with lock_probe() as probe:
        composed = _lean_composition(PHOTO)

    assert len(composed) >= DEFAULT_THRESHOLD
    assert [(op.kind, op.how) for op in probe.operations] == [("serialize", "as_bytes")]


def test_a_header_only_parse_under_a_transaction_counts_unless_asked_not_to(
    factory: sessionmaker[Session], large: bytes
) -> None:
    with lock_probe() as probe, session_scope(factory) as session:
        _begin(session)
        parse(large, headersonly=True)

    assert len(probe.inside_lock()) == 1
    assert probe.inside_lock(include_header_only=False) == []
    probe.assert_nothing_inside_lock(include_header_only=False)
    with pytest.raises(AssertionError):
        probe.assert_nothing_inside_lock()


# --------------------------------------------------------------------------- the call sites
def _parse_in_a_helper(raw: bytes) -> None:
    BytesParser().parsebytes(raw)  # the site of a call outside the package is its nearest frame


def test_a_failure_names_each_operation_and_its_call_site(
    factory: sessionmaker[Session], large: bytes
) -> None:
    message = parse(large)

    with lock_probe() as probe, session_scope(factory) as session:
        _begin(session)
        _parse_in_a_helper(large)
        message.as_bytes()

    with pytest.raises(AssertionError) as failure:
        probe.assert_nothing_inside_lock()
    report = str(failure.value)
    assert "2 large operation(s)" in report
    assert (
        f"whole-message parse of {len(large):,} bytes at "
        "tests/harness/test_probe.py:_parse_in_a_helper:"
    ) in report
    assert "serialization (as_bytes) of " in report
    assert "its thread held the write transaction begun at tests/harness/test_probe.py:" in report

    # A site excuses an operation by any frame of its chain, and a lone string is one pattern.
    with pytest.raises(AssertionError, match=r"1 large operation\(s\)"):
        probe.assert_nothing_inside_lock(exclude_sites=["_parse_in_a_helper"])
    probe.assert_nothing_inside_lock(exclude_sites=["_parse_in_a_helper", "test_a_failure_names"])
    probe.assert_nothing_inside_lock(exclude_sites="tests/harness/test_probe.py")
    for elsewhere in (["somewhere/else.py"], "somewhere-else.py"):  # a string is not its letters
        with pytest.raises(AssertionError, match=r"2 large operation\(s\)"):
            probe.assert_nothing_inside_lock(exclude_sites=elsewhere)


def _as_package_module(name: str, source: str) -> dict[str, Any]:
    """Run ``source`` as ``src/pyexchangeserver/<name>``, a file that is not there.

    A call site is read off the file name of a frame, so nothing else of the package is needed.
    """
    path = os.path.join(os.path.dirname(pyexchangeserver.__file__), *name.split("/"))
    namespace: dict[str, Any] = {}
    exec(compile(textwrap.dedent(source), path, "exec"), namespace)
    return namespace


def test_a_site_is_read_from_the_frames_inside_the_package(
    factory: sessionmaker[Session], large: bytes
) -> None:
    service = _as_package_module(
        "zz_probe/service.py",
        """
        def parse_it(parse, raw):
            return parse(raw)

        def run(parse, raw):
            return parse_it(parse, raw)

        def first_statement(session, statement):
            return session.execute(statement)
        """,
    )

    with lock_probe() as probe, session_scope(factory) as session:
        service["first_statement"](session, text("SELECT 1"))
        service["run"](parse, large)

    (op,) = probe.whole_parses()
    assert [frame.rsplit(":", 1)[0] for frame in op.stack] == [
        "zz_probe/service.py:parse_it",
        "zz_probe/service.py:run",
    ]
    assert op.site.startswith("zz_probe/service.py:parse_it:")
    assert "(called from zz_probe/service.py:run:" in op.describe()
    # The engine's begin hook (store/database.py) and SQLAlchemy are not the site of a transaction.
    (txn,) = probe.transactions
    assert txn.site.startswith("zz_probe/service.py:first_statement:")
    probe.assert_nothing_inside_lock(exclude_sites=["zz_probe/service.py:run"])


def test_assert_whole_parses_counts_whole_message_parses_only(large: bytes, small: bytes) -> None:
    with lock_probe() as probe:
        parse(large)
        parse(large, headersonly=True)
        parse(small)
        parse(large)

    probe.assert_whole_parses(2)
    with pytest.raises(AssertionError) as failure:
        probe.assert_whole_parses(1)
    report = str(failure.value)
    assert "expected 1 whole-message parse(s) of at least 262,144 bytes, saw 2:" in report
    assert report.count("whole-message parse of") == 2


# ---------------------------------------------------------------------------- put back on exit
_PATCHED = (
    (FeedParser, "feed"),
    (Message, "as_bytes"),
    (Message, "as_string"),
    (Message, "get_payload"),
    (AttachedFiles, "_fill"),
    (hashlib, "sha256"),
    (SQLiteDialect_pysqlite, "do_commit"),
    (SQLiteDialect_pysqlite, "do_rollback"),
)


def _state() -> tuple[list[object], set[str]]:
    """What the probe patches, and what the dialect class holds of its own."""
    return [getattr(cls, name) for cls, name in _PATCHED], set(vars(SQLiteDialect_pysqlite))


def _assert_restored(before: tuple[list[object], set[str]]) -> None:
    objects, own = before
    now, own_now = _state()
    for (cls, name), a, b in zip(_PATCHED, now, objects, strict=True):
        assert a is b, f"{cls.__name__}.{name} is not the original"
    assert own_now == own
    # Inherited again, not left as a copy on the subclass (an earlier test would show it too).
    assert not {"do_commit", "do_rollback"} & own_now


def _assert_listener_gone(probe: LockProbe, factory: sessionmaker[Session]) -> None:
    """A listener still registered would note this transaction, and nothing would end it."""
    with session_scope(factory) as session:
        _begin(session)
        assert not probe.write_transaction_open()
    assert probe.transactions == []


def test_everything_is_put_back_on_exit(factory: sessionmaker[Session], large: bytes) -> None:
    before = _state()

    with lock_probe() as probe:
        assert all(a is not b for a, b in zip(_state()[0], before[0], strict=True))

    _assert_restored(before)
    parse(large)
    assert probe.operations == []
    _assert_listener_gone(probe, factory)


def test_everything_is_put_back_when_the_body_raises(factory: sessionmaker[Session]) -> None:
    before = _state()

    with pytest.raises(RuntimeError, match="the body failed"), lock_probe() as probe:
        raise RuntimeError("the body failed")

    _assert_restored(before)
    _assert_listener_gone(probe, factory)


def test_probes_nest_and_each_sees_what_ran_inside_it(large: bytes) -> None:
    before = _state()

    with lock_probe() as outer:
        parse(large)
        with lock_probe() as inner:
            parse(large)
        parse(large)

    assert (len(outer.operations), len(inner.operations)) == (3, 1)
    _assert_restored(before)


# ------------------------------------------------------------------------------ the slow helper
def test_only_the_first_large_whole_message_parse_is_delayed(large: bytes, small: bytes) -> None:
    slept: list[float] = []

    with slow_first_large_parse(0.25, sleep=slept.append) as slow:
        parse(small)  # too small
        parse(large, headersonly=True)  # not a whole message
        assert slept == []
        assert not slow.fired
        parse(large)
        assert slept == [0.25]
        assert slow.fired
        assert slow.thread == threading.get_ident()
        parse(large)
        parse(large)

    assert slept == [0.25]


def test_the_delay_is_six_seconds_unless_told_otherwise(large: bytes) -> None:
    slept: list[float] = []

    with slow_first_large_parse(sleep=slept.append):
        parse(large)

    assert slept == [6.0]


def test_the_delay_really_sleeps_and_the_message_still_parses(large: bytes) -> None:
    with slow_first_large_parse(0.3) as slow:
        started = time.monotonic()
        message = parse(large)
        waited = time.monotonic() - started

    assert waited >= 0.3
    assert slow.fired
    assert message["Subject"] == "Photos"


def test_one_thread_only_is_delayed_however_many_parse_at_once(large: bytes) -> None:
    slept: list[float] = []
    start = threading.Barrier(4)
    idents: list[int] = []

    def work() -> None:
        start.wait()
        parse(large)

    with slow_first_large_parse(0.1, sleep=slept.append) as slow:
        threads = [threading.Thread(target=work) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
            assert thread.ident is not None
            idents.append(thread.ident)

    assert slept == [0.1]
    assert slow.thread in idents


def test_the_slow_helper_puts_the_parser_back() -> None:
    original = FeedParser.feed

    with slow_first_large_parse(0.0, sleep=lambda seconds: None):
        assert FeedParser.feed is not original
    assert FeedParser.feed is original

    with pytest.raises(RuntimeError, match="the body failed"), slow_first_large_parse(0.0):
        raise RuntimeError("the body failed")
    assert FeedParser.feed is original


def test_a_slowed_parse_under_a_transaction_is_what_the_probe_finds(
    factory: sessionmaker[Session], large: bytes
) -> None:
    """The two helpers together, as the several-writers tests use them."""
    slept: list[float] = []

    with (
        slow_first_large_parse(sleep=slept.append) as slow,
        lock_probe() as probe,
        session_scope(factory) as session,
    ):
        _begin(session)
        parse(large)

    assert slow.fired
    assert slept == [6.0]
    assert len(probe.inside_lock()) == 1


# ------------------------------------------------------------------------ the parse layer
# The parse layer feeds the stdlib's ``FeedParser`` in pieces. It never calls
# ``BytesParser.parsebytes``, which the probe counted parses at, so they are counted where every
# parse of the email package ends up: the pieces a ``FeedParser`` is given. One parser is one
# parse, whatever it is called through; its size is what it was given in all.


def _block(raw: bytes) -> bytes:
    """The header block of ``_message``'s output (LF line ends), its blank line included."""
    return raw[: raw.index(b"\n\n") + 2]


def _many_parts(count: int, part_bytes: int) -> bytes:
    head = b"From: a@b.c\r\nContent-Type: multipart/mixed; boundary=XX\r\n\r\n"
    part = b"--XX\r\nContent-Type: application/octet-stream\r\n\r\n" + b"x" * part_bytes + b"\r\n"
    return head + part * count + b"--XX--\r\n"


def test_a_parse_by_the_parse_layer_is_one_whole_message_parse(large: bytes) -> None:
    """``parse_bytes`` gives the feed parser the message in pieces: still ONE parse, of the whole
    message, and the parse layer is its call site."""
    with lock_probe() as probe:
        parse_bytes(large)

    (op,) = probe.parses()
    assert (op.kind, op.how, op.size, op.headers_only) == ("parse", "feed", len(large), False)
    assert op.site.startswith("content/headerguard.py:")
    assert probe.whole_parses() == [op]
    probe.assert_whole_parses(1)


def test_the_structure_check_is_a_whole_message_parse_too(large: bytes) -> None:
    with lock_probe() as probe:
        check_mime_structure(large)
    probe.assert_whole_parses(1)
    assert probe.parses()[0].size == len(large)

    plain = b"From: a@b.c\r\nContent-Type: text/plain\r\n\r\n" + b"x" * (2 * PHOTO)
    with lock_probe() as nothing_to_count:
        check_mime_structure(plain)  # a message that cannot hold an entity is not parsed
    assert nothing_to_count.operations == []


def test_a_header_read_of_a_whole_message_reads_the_block_and_is_not_large(large: bytes) -> None:
    """``parse_headers`` hands the parser the header block alone: nothing large, and what it does
    read is recorded with its own size."""
    with lock_probe() as probe:
        parse_headers(large)
        parse_headers(large, COMPAT32_POLICY)
    assert probe.operations == []

    with lock_probe(threshold=1) as all_of_it:
        parse_headers(large)
    assert [(op.size, op.headers_only) for op in all_of_it.parses()] == [(len(_block(large)), True)]


def test_a_large_header_block_is_a_large_header_only_parse(factory: sessionmaker[Session]) -> None:
    raw = b"Subject: x\r\nX-Pad: " + b"p" * (2 * DEFAULT_THRESHOLD) + b"\r\n\r\nbody\r\n"

    with lock_probe() as probe, session_scope(factory) as session:
        _begin(session)
        parse_headers(raw)

    (op,) = probe.parses()
    assert op.headers_only and op.size == raw.index(b"\r\n\r\n") + 4
    assert probe.whole_parses() == []
    assert probe.inside_lock() == [op]
    assert probe.inside_lock(include_header_only=False) == []


def test_a_parse_by_the_parse_layer_inside_a_write_transaction_is_inside_the_lock(
    factory: sessionmaker[Session], large: bytes
) -> None:
    with lock_probe() as probe, session_scope(factory) as session:
        _begin(session)
        parse_bytes(large)
        check_mime_structure(large)
        parse_headers(large)  # the header block: not large

    inside = probe.inside_lock()
    assert [op.site.split(":")[0] for op in inside] == ["content/headerguard.py"] * 2
    assert all(op.in_write_transaction and op.size == len(large) for op in inside)
    with pytest.raises(AssertionError, match=r"2 large operation\(s\)") as failure:
        probe.assert_nothing_inside_lock()
    assert f"whole-message parse of {len(large):,} bytes at content/headerguard.py:" in str(
        failure.value
    )
    assert probe.inside_lock(exclude_sites="content/headerguard.py") == []


def test_pieces_fed_to_one_parser_are_one_parse_seen_as_soon_as_it_is_large() -> None:
    head = b"Subject: x\r\n\r\n"
    pieces = [head + b"y" * (100_000 - len(head)), *([b"y" * 100_000] * 3)]
    assert 2 * 100_000 < DEFAULT_THRESHOLD <= 3 * 100_000
    feeder = BytesFeedParser(policy=policy.default)

    with lock_probe() as probe:
        feeder.feed(pieces[0])
        feeder.feed(pieces[1])
        assert probe.operations == []  # not large yet
        feeder.feed(pieces[2])
        (op,) = probe.operations  # the parse is known as soon as it is large, while it still runs
        assert (op.kind, op.size, op.headers_only) == ("parse", 300_000, False)
        feeder.feed(pieces[3])
        assert probe.operations == [op] and op.size == 400_000
        message = feeder.close()

    assert probe.operations == [op] and op.size == 400_000
    assert len(message.get_payload()) == 400_000 - len(head)


def test_a_parse_cut_short_is_recorded_by_what_it_was_given() -> None:
    """Stopped by the entity limit after about 500 KB of 740 KB: a parse of what it read."""
    raw = _many_parts(700, 1000)
    with lock_probe() as probe:
        message = parse_bytes(raw, max_parts=500)

    assert len(list(message.iter_parts())) == 499
    (op,) = probe.whole_parses()
    assert DEFAULT_THRESHOLD <= op.size < len(raw)


def test_every_parse_of_the_email_package_is_counted_once_however_it_is_called(
    large: bytes,
) -> None:
    text_ = large.decode("ascii", "surrogateescape")
    with lock_probe() as probe:
        BytesParser(policy=policy.default).parsebytes(large)
        BytesParser(policy=policy.default).parse(io.BytesIO(large))
        Parser(policy=policy.default).parsestr(text_)
        Parser(policy=policy.default).parse(io.StringIO(text_))
        BytesHeaderParser().parsebytes(large)
        feeder = BytesFeedParser(policy=policy.default)
        feeder.feed(large)
        feeder.close()

    assert [(op.kind, op.headers_only, op.size) for op in probe.operations] == [
        ("parse", False, len(large)),
        ("parse", False, len(large)),
        ("parse", False, len(large)),
        ("parse", False, len(large)),
        ("parse", True, len(large)),
        ("parse", False, len(large)),
    ]


def test_a_parse_below_the_threshold_in_pieces_is_not_recorded(small: bytes) -> None:
    with lock_probe() as probe:
        parse_bytes(small)
        check_mime_structure(small)
    assert probe.operations == []


def test_the_first_large_parse_of_the_parse_layer_is_the_one_delayed(
    large: bytes, small: bytes
) -> None:
    slept: list[float] = []

    with slow_first_large_parse(0.25, sleep=slept.append) as slow:
        parse_bytes(small)  # too small
        parse_headers(large)  # reads the header block: nothing large to wait for
        assert slept == []
        assert not slow.fired
        parse_bytes(large)
        assert slept == [0.25]
        assert slow.fired
        assert slow.thread == threading.get_ident()
        check_mime_structure(large)
        parse_bytes(large)

    assert slept == [0.25]


def test_the_delay_comes_when_the_threshold_is_reached_and_before_the_rest_is_read() -> None:
    fed: list[int] = []
    slept: list[tuple[int, int]] = []
    feeder = BytesFeedParser(policy=policy.default)

    def sleep(seconds: float) -> None:
        slept.append((len(fed), int(seconds * 1000)))  # how many pieces were read when it began

    with slow_first_large_parse(0.1, sleep=sleep):
        for piece in [b"Subject: x\r\n\r\n" + b"y" * 99_986] + [b"y" * 100_000] * 4:
            feeder.feed(piece)
            fed.append(len(piece))
        feeder.close()

    assert slept == [(2, 100)]  # inside the feed of the third piece, which crossed 256 KiB


# ---------------------------------------------------------------------- SQLite's own memory
# ``tracemalloc`` sees Python's allocations only. SQLite copies a blob it is handed to bind (twice,
# with the stored record), and keeps its page cache, in memory the interpreter never sees: the
# probe reads SQLite's own counters (``sqlite3_memory_used`` and ``sqlite3_memory_highwater``)
# through ctypes. They count the process, every thread and every connection.

BLOB = 3 * 1024 * 1024


@pytest.fixture
def sqlite_counters() -> None:
    if not write_lock_probe.sqlite_memory_available():
        pytest.skip("libsqlite3's allocation counters cannot be read here")


def _insert(path: Path, size: int) -> None:
    """Store ``size`` bytes the way pysqlite does: bound as a parameter, then committed."""
    with contextlib.closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS t (b BLOB)")
        connection.execute("INSERT INTO t VALUES (?)", (bytes(size),))
        connection.commit()


def test_sqlite_memory_sees_what_sqlite_allocates_for_a_bound_blob(
    tmp_path: Path, sqlite_counters: None
) -> None:
    with lock_probe() as probe:
        began = probe.sqlite_memory()
        _insert(tmp_path / "a.db", BLOB)
        during = probe.sqlite_memory()
    after = probe.sqlite_memory()

    assert began is not None and during is not None and after is not None
    assert began.growth < 64 * 1024  # at the start, the peak is the start
    assert during.start == began.start
    assert during.growth >= BLOB, "SQLite copies a bound blob, and stores the row besides"
    assert during.peak >= during.used
    assert after.start == during.start and after.peak >= during.peak


def test_sqlite_memory_sees_the_servers_own_inserts(
    factory: sessionmaker[Session], sqlite_counters: None
) -> None:
    """Through SQLAlchemy and its connection pool, as every write of the server goes."""
    with lock_probe() as probe, session_scope(factory) as session:
        session.execute(text("CREATE TABLE scratch (b BLOB)"))
        session.execute(text("INSERT INTO scratch VALUES (:b)"), {"b": bytes(BLOB)})

    reading = probe.sqlite_memory()
    assert reading is not None and reading.growth >= BLOB


def test_sqlite_memory_sees_other_threads(tmp_path: Path, sqlite_counters: None) -> None:
    """The server's work happens in worker threads: the counters are the process's."""
    with lock_probe() as probe:
        _in_thread(lambda: _insert(tmp_path / "t.db", BLOB))

    reading = probe.sqlite_memory()
    assert reading is not None and reading.growth >= BLOB


def test_the_reading_is_of_the_probes_own_window(tmp_path: Path, sqlite_counters: None) -> None:
    """A high-water mark made before the probe began is not the probe's."""
    _insert(tmp_path / "before.db", 2 * BLOB)

    with lock_probe() as probe:
        _insert(tmp_path / "small.db", 1024)

    reading = probe.sqlite_memory()
    assert reading is not None and reading.growth < BLOB


def test_the_reading_is_frozen_when_the_probe_ends(tmp_path: Path, sqlite_counters: None) -> None:
    with lock_probe() as probe:
        _insert(tmp_path / "a.db", BLOB)
    frozen = probe.sqlite_memory()
    assert frozen is not None and frozen.growth >= BLOB

    _insert(tmp_path / "b.db", 2 * BLOB)  # after the block: not the probe's

    assert probe.sqlite_memory() == frozen


def test_nested_probes_each_read_their_own_window(tmp_path: Path, sqlite_counters: None) -> None:
    """The inner probe starts a new high-water mark: the outer one must keep the peak from before
    it, and still see the inner window's."""
    with lock_probe() as outer:
        _insert(tmp_path / "first.db", BLOB)  # a peak of the outer window, before the inner one
        with lock_probe() as small_inner:
            _insert(tmp_path / "small.db", 1024)
        with lock_probe() as big_inner:
            _insert(tmp_path / "second.db", 2 * BLOB)

    readings = [probe.sqlite_memory() for probe in (outer, small_inner, big_inner)]
    assert all(reading is not None for reading in readings)
    outer_reading, small_reading, big_reading = readings
    assert outer_reading is not None and small_reading is not None and big_reading is not None
    assert small_reading.growth < BLOB, "the inner window began after the first blob went"
    assert big_reading.growth >= 2 * BLOB
    assert outer_reading.growth >= 2 * BLOB, "the outer window holds the inner one's peak"

    with lock_probe() as outer_again:
        with lock_probe():
            _insert(tmp_path / "third.db", 2 * BLOB)
        _insert(tmp_path / "fourth.db", 1024)  # after the inner window: the peak must still be kept
    kept = outer_again.sqlite_memory()
    assert kept is not None and kept.growth >= 2 * BLOB


def test_the_growth_is_the_peak_above_the_start() -> None:
    reading = write_lock_probe.SqliteMemory(start=10, used=20, peak=50)
    assert reading.growth == 40


def test_without_the_counters_the_reading_is_none_and_the_probe_still_works(
    monkeypatch: pytest.MonkeyPatch, large: bytes
) -> None:
    """A platform where libsqlite3 cannot be read: no reading, and no other change."""
    monkeypatch.setattr(write_lock_probe, "_sqlite_counters", lambda: None)
    assert not write_lock_probe.sqlite_memory_available()

    with lock_probe() as probe:
        parse(large)

    assert probe.sqlite_memory() is None
    assert len(probe.whole_parses()) == 1


# ------------------------------------------------------------------------------- the write set
# ``write_set`` counts what the code asks the database to write, by
# the three ways the server writes: a value bound to an INSERT or UPDATE, incremental blob I/O, a
# copy inside SQLite. A known write of N bytes must read N, whatever the statement looks like: the
# per-path figures of ``test_gates.py`` (3 x the message and 2 x its files for EAS
# SendMail) rest on it.

LARGE = blobio.LARGE_BLOB_BYTES


def _scratch(session: Session) -> None:
    session.execute(
        text("CREATE TABLE scratch (id INTEGER PRIMARY KEY, b BLOB, n INTEGER, t TEXT)")
    )


def _store_blob(factory: sessionmaker[Session], size: int) -> None:
    with session_scope(factory) as session:
        session.execute(text("INSERT INTO scratch (b) VALUES (:b)"), {"b": bytes(size)})


@pytest.fixture
def scratch(factory: sessionmaker[Session]) -> sessionmaker[Session]:
    """``factory``'s database with the table ``scratch`` made, so that a probe sees only inserts."""
    with session_scope(factory) as session:
        _scratch(session)
    return factory


@pytest.fixture
def mailbox_id(factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> int:
    """Alice's mailbox in ``factory``'s database (argon2 is slow on purpose: one fixed hash)."""
    monkeypatch.setattr("pyexchangeserver.store.provisioning.hash_password", lambda _password: "x")
    with session_scope(factory) as session:
        user = create_user(session, "alice@example.com", "pw", display_name="Alice")
        session.flush()
        assert user.mailbox is not None
        return user.mailbox.id


def _folder(session: Session, mailbox: int, role: SpecialFolder) -> Folder:
    folder = folder_by_role(session, mailbox, role)
    assert folder is not None
    return folder


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        (
            "INSERT INTO item (mailbox_id, subject, mime_blob) VALUES (?, ?, ?)",
            ("item", ["mailbox_id", "subject", "mime_blob"]),
        ),
        (
            "INSERT INTO attachment (item_id, content) VALUES (?, ?), (?, ?), (?, ?) RETURNING id",
            ("attachment", ["item_id", "content"] * 3),
        ),
        ("INSERT INTO item (a, b, c) VALUES (?, zeroblob(?), NULL)", ("item", ["a", "b"])),
        ("INSERT INTO t (a, b) VALUES (?, coalesce(?, ','))", ("t", ["a", "b"])),
        ("INSERT INTO t (a, b) VALUES ('?', ?)", ("t", ["b"])),
        ('INSERT INTO "user" ("a", "b") VALUES (?, ?)', ("user", ["a", "b"])),
        ("INSERT OR REPLACE INTO main.t (a) VALUES (?)", ("t", ["a"])),
        (
            "UPDATE item SET change_number=?, mime_blob=? WHERE item.id = ?",
            ("item", ["change_number", "mime_blob", None]),
        ),
        (
            "UPDATE mailbox SET next_object_id=(mailbox.next_object_id + ?) WHERE mailbox.id = ?"
            " RETURNING next_object_id",
            ("mailbox", ["next_object_id", None]),
        ),
        (
            "UPDATE item SET mime_blob=zeroblob(?), size=? WHERE id IN (?, ?)",
            ("item", ["mime_blob", "size", None, None]),
        ),
        ("UPDATE item SET subject='what? why', size=? WHERE id = ?", ("item", ["size", None])),
    ],
)
def test_the_column_of_each_parameter_is_read_off_the_statement(
    statement: str, expected: tuple[str, list[str | None]]
) -> None:
    """For each ``?`` of an INSERT or UPDATE, the column it is the value of: the cells of every
    row of a multi-row INSERT, the assignments of an UPDATE, a function around the ``?``, a quoted
    name, a comma or a ``?`` inside a string, and the ``WHERE`` (``None``: not a written value)."""
    assert bound_slots(statement) == expected


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT ?",
        "DELETE FROM t WHERE x = ?",
        "INSERT INTO t DEFAULT VALUES",
        "INSERT INTO t (a) SELECT ?",
        "INSERT INTO t (a, b) VALUES (?, ?, ?)",
        "INSERT INTO t (a) VALUES",
        "UPDATE t SET a",
    ],
)
def test_a_statement_that_is_not_understood_has_no_slots(statement: str) -> None:
    assert bound_slots(statement) is None


@pytest.mark.parametrize("size", [0, 1, 1000, LARGE - 1, LARGE, 3 * LARGE + 5])
def test_a_known_value_bound_to_an_insert_reads_its_size(
    scratch: sessionmaker[Session], size: int
) -> None:
    with write_set() as writes:
        _store_blob(scratch, size)

    (write,) = writes.writes
    assert (write.kind, write.table, write.column, write.size, write.text) == (
        BOUND,
        "scratch",
        "b",
        size,
        False,
    )
    assert writes.written() == writes.written("scratch") == writes.written("scratch", "b") == size
    assert writes.sizes("scratch") == [size]
    assert writes.by_table() == {"scratch": size}
    assert writes.by_column() == {("scratch", "b"): size}
    writes.assert_written("scratch", size)
    with pytest.raises(AssertionError, match=rf"expected {size + 1:,} bytes .* saw {size:,}"):
        writes.assert_written("scratch", size + 1, "b")


@pytest.mark.parametrize("kind", [bytes, bytearray, memoryview])
def test_blob_io_and_a_copy_read_their_length_and_the_zeroblob_reads_nothing(
    scratch: sessionmaker[Session], kind: type
) -> None:
    """``write_blob`` is given the bytes (any bytes-like) and ``copy_blob`` the length: both are
    N. The ``zeroblob(N)`` that makes the room in the INSERT is an integer, not a write."""
    data = random.Random(3).randbytes(300_000)
    with write_set() as writes, session_scope(scratch) as session:
        session.execute(
            text("INSERT INTO scratch (id, b) VALUES (1, zeroblob(:n)), (2, zeroblob(:n))"),
            {"n": len(data)},
        )
        connection = blobio.blob_connection(session)
        assert connection is not None
        blobio.write_blob(connection, "scratch", "b", 1, kind(data))
        blobio.copy_blob(connection, "scratch", "b", 1, 2, len(data))

    assert [(w.kind, w.table, w.column, w.size) for w in writes.writes] == [
        (BLOB_IO, "scratch", "b", len(data)),
        (COPY, "scratch", "b", len(data)),
    ]
    assert writes.written("scratch", kinds=BLOB_IO) == len(data)
    assert writes.written("scratch", kinds=[COPY]) == len(data)
    assert writes.written("scratch", kinds=BOUND) == 0
    assert writes.written("scratch") == 2 * len(data)
    with session_scope(scratch) as session:  # and it was really written, and copied
        stored = session.execute(text("SELECT b FROM scratch ORDER BY id")).scalars().all()
    assert stored == [data, data]


@pytest.mark.parametrize(("size", "kind"), [(LARGE - 1, BOUND), (LARGE, BLOB_IO)])
def test_an_item_the_server_stores_reads_its_message_and_each_file(
    factory: sessionmaker[Session], mailbox_id: int, size: int, kind: str
) -> None:
    """The way a blob reaches its row follows its size (256 KiB and over: blob I/O); the figure is
    the same, in the same column. (The bytes of a message's body and of a
    file are rows of ``blob_data``, and the message's header block is bound to its own row. The
    body is ``size`` bytes after a header block of a few bytes, so that the three blobs are of the
    size the way follows.)"""
    head = b"Subject: s\r\n\r\n"
    mime = head + random.Random(1).randbytes(size)
    files = [random.Random(n).randbytes(size) for n in (2, 3)]
    with write_set() as writes, session_scope(factory) as session:
        create_item(
            session,
            folder=_folder(session, mailbox_id, SpecialFolder.INBOX),
            subject="s",
            mime_blob=mime,
            attachments=[
                Attachment(name=f"f{n}", content=data, size=len(data))
                for n, data in enumerate(files)
            ],
        )

    assert writes.written("blob_data", "data", kinds=kind) == 3 * size
    assert writes.sizes("blob_data", "data") == [size, size, size]
    other = BLOB_IO if kind == BOUND else BOUND
    assert writes.written("blob_data", "data", kinds=other) == 0
    assert writes.written("item", "mime_head") == len(head)
    assert writes.written("item", "mime_blob") == writes.written("attachment", "content") == 0
    blob_io = [w for w in writes.writes if w.kind == BLOB_IO]
    assert all(w.site.startswith("store/blobstore.py:put:") for w in blob_io), (
        "the site is the caller of the blob helper, not the helper"
    )


@pytest.mark.parametrize("size", [LARGE - 1, LARGE])
def test_a_copied_item_shares_its_blobs_whatever_their_size(
    factory: sessionmaker[Session], mailbox_id: int, size: int
) -> None:
    """``copy_item`` copied a large blob row to row inside SQLite (a ``copy``), and read and bound
    a small one: the same bytes written, the other way. Now a copy refers to the same
    body and the same file: it writes its header block and no byte of a blob, and the probe sees
    no copy, no blob I/O and nothing bound to the store."""
    head = b"Subject: s\r\n\r\n"
    mime, content = head + random.Random(1).randbytes(size), random.Random(2).randbytes(size)
    with session_scope(factory) as session:
        item = create_item(
            session,
            folder=_folder(session, mailbox_id, SpecialFolder.INBOX),
            subject="s",
            mime_blob=mime,
            attachments=[Attachment(name="f", content=content, size=size)],
        )
        session.flush()
        item_id = item.id

    with write_set() as writes, session_scope(factory) as session:
        source = session.get(Item, item_id)
        assert source is not None
        copy_item(session, source, _folder(session, mailbox_id, SpecialFolder.DRAFTS))

    assert writes.written("blob_data", "data") == 0, writes.describe()
    assert writes.written(kinds=[COPY]) == 0 and writes.written(kinds=[BLOB_IO]) == 0
    assert writes.written("item", "mime_head") == len(head)
    assert writes.written("item", "mime_blob") == writes.written("attachment", "content") == 0


def test_a_value_bound_to_an_update_is_a_write_and_a_value_in_the_where_is_not(
    scratch: sessionmaker[Session],
) -> None:
    with write_set() as writes, session_scope(scratch) as session:
        session.execute(text("INSERT INTO scratch (id, b, n) VALUES (1, :b, 5)"), {"b": bytes(10)})
        session.execute(text("UPDATE scratch SET b = :b WHERE id = 1"), {"b": bytes(70)})
        session.execute(text("UPDATE scratch SET n = 6 WHERE b = :b"), {"b": bytes(400)})

    assert writes.sizes("scratch", "b") == [10, 70]
    assert writes.written("scratch") == 80


def test_every_row_of_an_executemany_and_of_a_multi_row_insert_is_a_write(
    scratch: sessionmaker[Session],
) -> None:
    with write_set() as writes, session_scope(scratch) as session:
        session.execute(
            text("INSERT INTO scratch (b) VALUES (:b)"), [{"b": bytes(n)} for n in (10, 20, 30)]
        )
        session.execute(
            text("INSERT INTO scratch (b, n) VALUES (:a, 1), (:b, 2)"),
            {"a": bytes(1000), "b": bytes(2000)},
        )

    assert writes.sizes("scratch", "b") == [10, 20, 30, 1000, 2000]


def test_text_is_counted_apart_from_bytes(scratch: sessionmaker[Session]) -> None:
    """A message's text is megabytes on its own and is not what a blob table will hold: a ``str``
    value is recorded as text (its UTF-8 length), and the bytes are the bytes."""
    with write_set() as writes, session_scope(scratch) as session:
        session.execute(
            text("INSERT INTO scratch (b, t) VALUES (:b, :t)"),
            {"b": bytes(5), "t": "é" * 10 + "abc"},
        )

    assert writes.written("scratch") == 5
    assert writes.written("scratch", text=True) == 23
    assert writes.by_table() == {"scratch": 5}
    assert writes.by_table(text=True) == {"scratch": 23}
    assert writes.by_column() == {("scratch", "b"): 5}


def test_the_bytes_of_a_statement_that_is_not_understood_count_against_its_table(
    scratch: sessionmaker[Session],
) -> None:
    with write_set() as writes, session_scope(scratch) as session:
        session.execute(text("INSERT INTO scratch (b) SELECT :b"), {"b": bytes(33)})

    assert writes.by_column() == {("scratch", UNKNOWN_COLUMN): 33}


def test_a_statement_the_probe_cannot_read_is_the_databases_to_refuse_not_the_probes(
    scratch: sessionmaker[Session],
) -> None:
    """The probe is a listener on every statement of every engine: whatever it makes of one, it
    never raises, and the statement goes on to the database (which refuses this one)."""
    with (
        write_set() as writes,
        pytest.raises(OperationalError),
        session_scope(scratch) as session,
    ):
        session.execute(text("INSERT INTO scratch (b VALUES (:b)"), {"b": bytes(21)})

    assert writes.by_column() == {("scratch", UNKNOWN_COLUMN): 21}


def test_a_write_that_is_rolled_back_was_written_all_the_same(
    scratch: sessionmaker[Session],
) -> None:
    with (
        write_set() as writes,
        pytest.raises(RuntimeError, match="the send failed"),
        session_scope(scratch) as session,
    ):
        session.execute(text("INSERT INTO scratch (b) VALUES (:b)"), {"b": bytes(40)})
        raise RuntimeError("the send failed")

    assert writes.written("scratch") == 40
    with session_scope(scratch) as session:
        assert session.scalar(text("SELECT count(*) FROM scratch")) == 0


def test_writes_made_by_other_threads_are_seen(scratch: sessionmaker[Session]) -> None:
    """The server's sends run in worker threads, and the probe is the process's."""
    with write_set() as writes:
        ident = _in_thread(lambda: _store_blob(scratch, 123))

    (write,) = writes.writes
    assert write.size == 123 and write.thread == ident != threading.get_ident()


def test_everything_is_put_back_on_exit_and_when_the_body_raises(
    scratch: sessionmaker[Session],
) -> None:
    saved = (blobio.write_blob, blobio.copy_blob)

    with write_set() as writes:
        assert blobio.write_blob is not saved[0] and blobio.copy_blob is not saved[1]
    assert (blobio.write_blob, blobio.copy_blob) == saved
    _store_blob(scratch, 50)  # after the block: not recorded
    assert writes.writes == []

    with pytest.raises(RuntimeError, match="the body failed"), write_set() as failed:
        raise RuntimeError("the body failed")
    assert (blobio.write_blob, blobio.copy_blob) == saved
    _store_blob(scratch, 50)
    assert failed.writes == []


def test_write_set_probes_nest_and_each_sees_what_ran_inside_it(
    scratch: sessionmaker[Session],
) -> None:
    saved = (blobio.write_blob, blobio.copy_blob)

    with write_set() as outer:
        _store_blob(scratch, 10)
        with write_set() as inner:
            _store_blob(scratch, 20)
        _store_blob(scratch, 30)

    assert outer.sizes("scratch") == [10, 20, 30]
    assert inner.sizes("scratch") == [20]
    assert (blobio.write_blob, blobio.copy_blob) == saved


def test_the_two_probes_are_independent_and_run_together(
    scratch: sessionmaker[Session], large: bytes
) -> None:
    with lock_probe() as locks, write_set() as writes:
        parse(large)
        _store_blob(scratch, 77)

    assert len(locks.whole_parses()) == 1
    assert writes.written("scratch") == 77


def test_the_writers_of_a_blob_are_the_two_functions_the_probe_wraps() -> None:
    """The probe sees blob I/O because every write of a send goes through ``blobio.write_blob`` and
    ``blobio.copy_blob``. A module that opened a blob for writing itself would write bytes the
    probe never counts: this fails when one does. (A later item that adds a writer routes it
    through those two, or extends the probe and names its module here.)

    The third is ``blobstore.write_stream``: it writes a message too large to hold,
    piece by piece through ONE handle, between the legacy columns and the blob store, for the
    admin commands ``store-blobs`` and ``unshare-blobs`` -- which are not a send, and which the
    probe does not measure. It cannot be ``write_blob`` (that writes bytes it is handed, from the
    start of a handle it opens itself), and ``tests/store/test_blobstore_primitives.py`` pins that
    it is the
    only one in its module and counts what it writes."""
    import ast

    package = Path(pyexchangeserver.__file__).parent
    writers: list[str] = []
    for path in sorted(package.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]:
            for call in [n for n in ast.walk(function) if isinstance(n, ast.Call)]:
                func = call.func
                if not (isinstance(func, ast.Attribute) and func.attr == "blobopen"):
                    continue
                read_only = any(
                    k.arg == "readonly" and isinstance(k.value, ast.Constant) and k.value.value
                    for k in call.keywords
                )
                if not read_only:
                    writers.append(f"{path.relative_to(package).as_posix()}:{function.name}")
    assert sorted(set(writers)) == [
        "store/blobio.py:copy_blob",
        "store/blobio.py:write_blob",
        "store/blobstore.py:write_stream",
    ]


# ------------------------------------------------------------------------------------ the hash
# A SHA-256 of a message or a file under the lock is the lock held
# for the hashing: the probe records it as it records a parse.


def test_a_large_hash_inside_a_write_transaction_is_inside_the_lock(
    factory: sessionmaker[Session],
) -> None:
    data = random.Random(2).randbytes(DEFAULT_THRESHOLD)
    with lock_probe() as probe:
        with session_scope(factory) as session:
            _begin(session)
            inside = hashlib.sha256(data).digest()
        outside = hashlib.sha256(data).digest()

    assert inside == outside == hashlib.sha256(data).digest(), "the digest is the real one"
    here, there = probe.hashes()
    assert (here.kind, here.how, here.size) == ("hash", "sha256", len(data))
    assert here.in_write_transaction and not there.in_write_transaction
    assert not here.headers_only
    assert probe.inside_lock() == [here]
    assert probe.inside_lock(kinds="hash") == [here]
    assert probe.inside_lock(kinds=["parse", "serialize", "decode"]) == []
    with pytest.raises(AssertionError, match=r"SHA-256 of 262,144 bytes at .*test_probe"):
        probe.assert_no_hash_inside_lock()
    with pytest.raises(AssertionError):
        probe.assert_nothing_inside_lock()
    probe.assert_nothing_inside_lock(kinds=["parse", "serialize", "decode"])


def test_a_hash_is_large_at_the_threshold_and_the_threshold_can_be_changed() -> None:
    data = bytes(1000)
    with lock_probe(threshold=1000) as at_it:
        hashlib.sha256(data)
    with lock_probe(threshold=1001) as above_it:
        hashlib.sha256(data)
    with lock_probe() as default:
        hashlib.sha256(data)

    assert [op.size for op in at_it.hashes()] == [1000]
    assert above_it.operations == [] and default.operations == []


def test_a_digest_given_its_bytes_in_pieces_is_one_hash_seen_as_soon_as_it_is_large() -> None:
    """The audit, the duplicate check and a streamed blob hash in pieces: the digest is recorded
    when it has been given the threshold, once, and its size follows what it is given."""
    piece = bytes(100)
    with lock_probe(threshold=250) as probe:
        digest = hashlib.sha256()
        digest.update(piece)
        digest.update(piece)
        assert probe.hashes() == []
        digest.update(piece)
        assert [op.size for op in probe.hashes()] == [300]
        digest.update(memoryview(piece))
        digest.update(bytearray(piece))
        small = hashlib.sha256(piece)
        small.update(piece)

    (operation,) = probe.hashes()
    assert operation.size == 500
    assert digest.hexdigest() == hashlib.sha256(piece * 5).hexdigest()
    assert small.hexdigest() == hashlib.sha256(piece * 2).hexdigest()


def test_a_view_is_hashed_by_its_bytes_not_by_its_items() -> None:
    wide = memoryview(bytes(400)).cast("I")  # 100 items of 4 bytes
    with lock_probe(threshold=400) as probe:
        hashlib.sha256(wide)
        hashlib.sha256(memoryview(bytes(399)))

    assert [op.size for op in probe.hashes()] == [400]


def test_the_counting_digest_stands_wherever_the_digest_did() -> None:
    """``hmac`` takes ``hashlib.sha256`` as its digest, and reads ``name``, ``digest_size`` and
    ``block_size`` off what it makes; a copy goes on from where the digest was."""
    data = random.Random(4).randbytes(5000)
    expected = hmac.new(b"key", data, hashlib.sha256).hexdigest()
    with lock_probe(threshold=4000) as probe:
        counted = hmac.new(b"key", data, hashlib.sha256)
        digest = hashlib.sha256(data[:3000])
        twin = digest.copy()
        digest.update(data[3000:])
        twin.update(data[3000:])
        assert (digest.name, digest.digest_size, digest.block_size) == ("sha256", 32, 64)
        assert digest.digest() == twin.digest() == hashlib.sha256(data).digest()

    assert counted.hexdigest() == expected
    assert len(probe.hashes()) >= 1


def test_the_blob_stores_hash_is_the_one_the_probe_records_and_a_carried_one_is_not(
    factory: sessionmaker[Session],
) -> None:
    """``Blob(data)`` is where the store takes the SHA-256 of a body or a file: inside a write
    transaction it is a large hash at ``blobstore.py``; a ``Blob`` made before the transaction and
    carried into it is not hashed again."""
    from pyexchangeserver.store import blobstore

    data = random.Random(5).randbytes(DEFAULT_THRESHOLD)
    with lock_probe() as probe:
        carried = blobstore.Blob(data)
        with session_scope(factory) as session:
            _begin(session)
            blobstore.put(session, carried)
            blobstore.put(session, data)

    before, inside = probe.hashes()
    assert not before.in_write_transaction and inside.in_write_transaction
    assert before.stack[0].startswith("store/blobstore.py:")
    assert inside.stack[0].startswith("store/blobstore.py:") and "put" in " ".join(inside.stack)
    assert probe.inside_lock() == [inside]
