"""Helpers of the shared-store tests: a database in the form the previous release wrote.

Until the backfill converts them, the messages and files of the live database are what the
previous release stored: their bytes in the old columns (``item.mime_blob``, ``attachment.content``,
``outbound_message.mime_blob``) and the blob store's columns NULL. Release N reads both forms and
writes only the new, so a test of the transition needs rows in the old one.

* :func:`to_legacy` rewrites a database made by the current code into that form, row by row and byte
  for byte, and empties the store of what nothing then refers to. It is what ``unshare-blobs`` will
  do, and the rows it leaves are the ones the previous release made:
  ``tests/store/test_legacy_world.py`` runs the code on a database that release wrote
  (``tests/fixtures/legacy_world.sqlite``, see ``legacy_world_support.py``), and
  ``tests/store/test_forms.py`` runs the corpus of the scenarios through this conversion.
* :func:`legacy_item`, :func:`legacy_file` and :func:`legacy_outbound` write one such row with Core
  statements on the tables, which name the columns as they are in the database.
* :func:`form_of` says which form a row is in.

The statements are on ``Table`` objects, not on the models: a model's ``mime_blob`` is the accessor,
and the old column is mapped as ``mime_blob_legacy``.
"""

from __future__ import annotations

from typing import Any, Literal, cast

from sqlalchemy import Table, func, insert, select, update
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.store import (
    Attachment,
    Item,
    OutboundMessage,
    allocate_change_number,
    allocate_object_id,
    blobstore,
    session_scope,
)

ITEM = cast("Table", Item.__table__)
FILE = cast("Table", Attachment.__table__)
QUEUE = cast("Table", OutboundMessage.__table__)


def to_legacy(factory: sessionmaker[Session], *, reclaim: bool = True) -> dict[str, int]:
    """Every message and file of the database in the form of the previous release; how many rows
    of each kind were rewritten. The store is then emptied of the blobs nothing refers to (the
    previous release had none), unless ``reclaim`` is False."""
    done = {"item": 0, "attachment": 0, "outbound_message": 0}
    with session_scope(factory) as session:
        for item_id in session.scalars(
            select(ITEM.c.id).where(ITEM.c.mime_head.is_not(None))
        ).all():
            raw = Item.mime_blob.read_row(session, item_id)
            session.execute(
                update(ITEM)
                .where(ITEM.c.id == item_id)
                .values(mime_blob=raw, mime_head=None, mime_body_id=None, mime_len=None)
            )
            done["item"] += 1
        for file_id in session.scalars(select(FILE.c.id).where(FILE.c.blob_id.is_not(None))).all():
            data = Attachment.content.read_row(session, file_id)
            session.execute(
                update(FILE).where(FILE.c.id == file_id).values(content=data, blob_id=None)
            )
            done["attachment"] += 1
        for row_id in session.scalars(
            select(QUEUE.c.id).where(QUEUE.c.mime_head.is_not(None))
        ).all():
            raw = OutboundMessage.mime_blob.read_row(session, row_id)
            session.execute(
                update(QUEUE)
                .where(QUEUE.c.id == row_id)
                .values(mime_blob=raw, mime_head=None, body_id=None, mime_len=None)
            )
            done["outbound_message"] += 1
    if reclaim:
        blobstore.reclaim(factory)
    return done


def legacy_item(
    session: Session, mailbox_id: int, folder_id: int, raw: bytes | None, **more: Any
) -> int:
    """An ``item`` row as the previous release wrote it: ``raw`` in the old column. Its id."""
    change = allocate_change_number(session, mailbox_id)
    values = {
        "mailbox_id": mailbox_id,
        "folder_id": folder_id,
        "mid": allocate_object_id(session, mailbox_id),
        "added_to_folder_cn": change,
        "change_number": change,
        "mime_blob": raw,
        **more,
    }
    key = session.connection().execute(insert(ITEM).values(**values)).inserted_primary_key
    assert key is not None
    return int(key[0])


def legacy_file(session: Session, item_id: int, data: bytes | None, **more: Any) -> int:
    """An ``attachment`` row as the previous release wrote it: ``data`` in the old column."""
    number = session.scalar(
        select(func.coalesce(func.max(FILE.c.attach_number) + 1, 0)).where(
            FILE.c.item_id == item_id
        )
    )
    values = {
        "item_id": item_id,
        "attach_number": number,
        "name": "f.bin",
        "size": 0 if data is None else len(data),
        "content": data,
        **more,
    }
    key = session.connection().execute(insert(FILE).values(**values)).inserted_primary_key
    assert key is not None
    return int(key[0])


def legacy_outbound(session: Session, raw: bytes, **more: Any) -> int:
    """An ``outbound_message`` row as the previous release queued it: ``raw`` in the old column."""
    values = {
        "envelope_from": "alice@example.com",
        "envelope_to": '["bob@remote.example"]',
        "state": "queued",
        "mime_blob": raw,
        **more,
    }
    key = session.connection().execute(insert(QUEUE).values(**values)).inserted_primary_key
    assert key is not None
    return int(key[0])


Form = Literal["new", "legacy", "none"]


def form_of(session: Session, table: Any, row_id: int) -> Form:
    """Which form the row ``row_id`` of ``item``, ``attachment`` or ``outbound_message`` is in: the
    blob store's (``new``), the previous release's (``legacy``: bytes in the old column), or no
    bytes at all (``none``)."""
    if table is FILE:
        reference, old = FILE.c.blob_id, FILE.c.content
    else:
        reference, old = table.c.mime_head, table.c.mime_blob
    new, legacy = session.execute(
        select(reference.is_not(None), old.is_not(None)).where(table.c.id == row_id)
    ).one()
    if new:
        return "new"
    return "legacy" if legacy else "none"
