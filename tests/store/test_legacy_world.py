"""Item 2b-03: a database written by the code before it (9fbbb8b), read by the code of the new form.

``tests/fixtures/legacy_world.sqlite`` is the file 9fbbb8b wrote (``legacy_world_support``): Alice's
world of seventeen messages, thirty files and two queued sends, every byte in the old columns and
the blob store's columns NULL. Every digest below was taken by 9fbbb8b itself: the same recorder
(``tests/support/record_legacy_world.py``), with ``9fbbb8b`` on ``PYTHONPATH``, run on this very
file (the digests were the same on two builds of the world, so none is a clock or an id). The new
code is asked the same of the same file:

* read and served by EWS, EAS and the web: the rows and every message as each channel gives it;
* the relay, which sends the two queued rows of the old form and settles them;
* an EWS CopyItem, a flag and a read mark, a MoveItem, a DeleteItem and a SendItem, each on a copy
  of the file, and what each leaves in the old form (a copy is the one row that is not; a flag, a
  move and a delete rewrite nothing; a send queues in the new form and the relay settles the rows
  it sent in it).

The same matrix over the corpus of 2b-01 with a conversion in the test (``to_legacy``) is in
``test_forms.py``; this file is what the code before really wrote.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import legacy_world_support as world

#: What 9fbbb8b gave for the world as it was: the rows, and everything EWS, EAS and the web serve.
WORLD = {"rows": "5f6ab153", "served": "075fd404"}
#: ... and, the relay having sent the two queued rows: what it sent and what it left in the queue.
WORLD_WIRE = {"rows": "5f6ab153", "served": "075fd404", "wire": "49c36da3"}
#: ... after each operation, on a copy of the world.
OPERATION_DIGESTS = {
    "copy": {"rows": "81c8190d", "served": "9f24fd78"},
    "flag": {"rows": "bf6df4fe", "served": "04b4f6ba"},
    "move": {"rows": "d1eefd75", "served": "4ea3c362"},
    "delete": {"rows": "0a8cf9ad", "served": "65460135"},
    # (recorded again when a draft got the time it is sent for its Date: nothing else differs)
    "senditem": {"rows": "177b3c35", "served": "dedaed9d", "wire": "7ab35322"},
}

#: How many rows are in each form: items (old, new), files (old, new), queued rows (old, new), and
#: the blob store (blobs, references to them). The old form is what 9fbbb8b wrote.
Forms = tuple[tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]]
AS_WRITTEN: Forms = ((17, 0), (30, 0), (2, 0), (0, 0))
FORMS_AFTER: dict[str, Forms] = {
    # the copy is the one new row, with its nine files (its body and each file stored once)
    "copy": ((17, 1), (30, 9), (2, 0), (10, 10)),
    "flag": AS_WRITTEN,
    "move": AS_WRITTEN,
    "delete": ((16, 0), (28, 0), (2, 0), (0, 0)),
    # the send queues in the new form, and the relay that follows settles the two rows of the old
    # form that were waiting (an empty value, in the new form: the column of the old is b"")
    "senditem": ((16, 2), (21, 18), (0, 3), (10, 20)),
}


def forms_of(path: Path) -> Forms:
    """The forms of the rows of the database at ``path``, as :data:`Forms`."""
    connection = sqlite3.connect(path)
    try:
        items = connection.execute(
            "SELECT coalesce(sum(mime_head IS NULL), 0), coalesce(sum(mime_head IS NOT NULL), 0) "
            "FROM item"
        ).fetchone()
        files = connection.execute(
            "SELECT coalesce(sum(blob_id IS NULL), 0), coalesce(sum(blob_id IS NOT NULL), 0) "
            "FROM attachment"
        ).fetchone()
        queue = connection.execute(
            "SELECT coalesce(sum(mime_head IS NULL), 0), coalesce(sum(mime_head IS NOT NULL), 0) "
            "FROM outbound_message"
        ).fetchone()
        blobs = connection.execute("SELECT count(*), coalesce(sum(refs), 0) FROM blob").fetchone()
    finally:
        connection.close()
    return (tuple(items), tuple(files), tuple(queue), tuple(blobs))  # type: ignore[return-value]


@pytest.fixture
def fixture_copy(tmp_path: Path) -> Path:
    assert world.FIXTURE.exists(), "tests/fixtures/legacy_world.sqlite is not there"
    return world.copy_of(world.FIXTURE, tmp_path)


def test_the_file_is_in_the_form_the_code_before_wrote(fixture_copy: Path) -> None:
    """Not a conversion of a new-form world: the old columns hold the messages (and the files, and
    the queued sends), and nothing is in the blob store, not a head, a reference or a length."""
    assert forms_of(fixture_copy) == AS_WRITTEN
    connection = sqlite3.connect(fixture_copy)
    try:
        held = connection.execute(
            "SELECT count(*) FROM item WHERE mime_blob IS NULL "
            "OR mime_head IS NOT NULL OR mime_body_id IS NOT NULL OR mime_len IS NOT NULL"
        ).fetchone()
        assert held == (0,)
        files = connection.execute(
            "SELECT count(*) FROM attachment WHERE content IS NULL OR blob_id IS NOT NULL"
        ).fetchone()
        assert files == (0,)
        queued = connection.execute(
            "SELECT count(*) FROM outbound_message WHERE mime_blob IS NULL "
            "OR mime_head IS NOT NULL OR body_id IS NOT NULL OR mime_len IS NOT NULL"
        ).fetchone()
        assert queued == (0,)
        assert connection.execute("SELECT count(*) FROM blob_data").fetchone() == (0,)
        # the world has the shapes of 2b-01 that matter at the edges of the split: an empty
        # message, a body and a header block of 256 KiB
        sizes = {row[0] for row in connection.execute("SELECT length(mime_blob) FROM item")}
        assert 0 in sizes and any(size > 262_144 for size in sizes)
    finally:
        connection.close()


async def test_the_world_is_read_and_served_as_9fbbb8b_did(
    fixture_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with world.opened(fixture_copy, monkeypatch) as env:
        assert await world.digests(env) == WORLD
    assert forms_of(fixture_copy) == AS_WRITTEN, "reading and serving rewrite nothing"


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
async def test_the_relay_sends_the_queued_rows_of_the_old_form_as_9fbbb8b_did(
    fixture_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with world.opened(fixture_copy, monkeypatch) as env:
        assert await world.digests(env, wire=True) == WORLD_WIRE
    # the two rows were sent and settled: an empty value, written in the new form
    assert forms_of(fixture_copy) == ((17, 0), (30, 0), (0, 2), (0, 0))


@pytest.mark.filterwarnings("ignore:Sending a large body:ResourceWarning")
@pytest.mark.parametrize("operation", world.OPERATIONS)
async def test_an_operation_on_the_world_gives_the_digests_of_9fbbb8b(
    operation: str, fixture_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with world.opened(fixture_copy, monkeypatch) as env:
        assert await world.operate(operation, env) == OPERATION_DIGESTS[operation]
    assert forms_of(fixture_copy) == FORMS_AFTER[operation], operation


def test_every_operation_has_its_digests_and_its_forms() -> None:
    assert set(OPERATION_DIGESTS) == set(FORMS_AFTER) == set(world.OPERATIONS)
