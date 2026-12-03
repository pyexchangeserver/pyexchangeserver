"""Helpers of the blob-store schema tests: a database of the application's own schema, a mailbox
to put messages in, rows that refer to blobs, and a plain ``sqlite3`` connection for seeding what
the audit must find.

The rows are written with Core statements, the way the triggers meet them in bulk SQL, and name the
columns of the blob store directly: until the accessor, nothing in the application sets them.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, func, insert, select, text
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.store import (
    Attachment,
    Folder,
    Item,
    Mailbox,
    OutboundMessage,
    User,
    create_db_engine,
    create_session_factory,
    init_schema,
)


@dataclass(frozen=True)
class Db:
    """A file-backed database made by ``init_schema``, the way a new installation's is."""

    path: Path
    url: str
    engine: Engine
    factory: sessionmaker[Session]


def make_db(directory: Path, name: str = "store.db") -> Db:
    path = directory / name
    url = f"sqlite+pysqlite:///{path}"
    engine = create_db_engine(url)
    init_schema(engine)
    return Db(path, url, engine, create_session_factory(engine))


@dataclass(frozen=True)
class World:
    """The rows a message row needs to exist: its mailbox and a folder."""

    mailbox_id: int
    folder_id: int


def seed_world(session: Session, address: str = "alice@example.com") -> World:
    user = User(primary_address=address)
    session.add(user)
    session.flush()
    mailbox = Mailbox(owner_user_id=user.id)
    session.add(mailbox)
    session.flush()
    folder = Folder(
        mailbox_id=mailbox.id, fid=1, created_cn=1, change_number=1, display_name="Inbox"
    )
    session.add(folder)
    session.flush()
    return World(mailbox.id, folder.id)


def insert_id(session: Session, table: Any, **values: Any) -> int:
    """INSERT a row of ``table`` (a model or a Table) with Core, in the session's transaction; the
    primary key it was given."""
    key = session.connection().execute(insert(table).values(**values)).inserted_primary_key
    assert key is not None
    return int(key[0])


def add_item(session: Session, world: World, **columns: Any) -> int:
    """An ``item`` row (a Core INSERT: the columns given set the blob store's, e.g. ``mime_head``,
    ``mime_body_id``, ``mime_len``); its id."""
    mid = session.scalar(select(func.coalesce(func.max(Item.mid), 0) + 1))
    return insert_id(
        session,
        Item,
        **{
            "mailbox_id": world.mailbox_id,
            "folder_id": world.folder_id,
            "mid": mid,
            "added_to_folder_cn": 1,
            "change_number": 1,
            **columns,
        },
    )


def add_attachment(session: Session, item_id: int, **columns: Any) -> int:
    number = session.scalar(
        select(func.coalesce(func.max(Attachment.attach_number), 0) + 1).where(
            Attachment.item_id == item_id
        )
    )
    return insert_id(
        session, Attachment, **{"item_id": item_id, "attach_number": number, **columns}
    )


def add_outbound(session: Session, **columns: Any) -> int:
    """An ``outbound_message`` row; ``mime_blob_legacy`` (the old column, ``mime_blob`` in the
    database, NOT NULL) is ``b""`` unless given."""
    return insert_id(
        session,
        OutboundMessage,
        **{
            "envelope_from": "alice@example.com",
            "envelope_to": "[]",
            "mime_blob_legacy": b"",
            **columns,
        },
    )


def refs(session: Session) -> dict[int, int]:
    """``{blob id: refs}`` as the triggers have kept it."""
    return {
        int(blob_id): int(count)
        for blob_id, count in session.execute(text("SELECT id, refs FROM blob ORDER BY id"))
    }


def seed_connection(path: Path) -> closing[sqlite3.Connection]:
    """A plain connection to the database (autocommit, ``foreign_keys`` off as SQLite's default
    is), for the corruptions the audit must find: write the rows the application never would."""
    return closing(sqlite3.connect(path, isolation_level=None))
