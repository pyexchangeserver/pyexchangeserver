"""What the server does after SQLite has taken a transaction back by itself.

A statement that meets a full disk, an I/O error or no memory can cost the whole transaction, not
only itself (sqlite.org/lang_transaction.html, "Response To Errors Within A Transaction"), and
Python's ``commit()`` does nothing and says nothing when no transaction is open. Several places take
the error of one statement as no reason to stop: a folder is synced although the end of one item
cannot be worked out, a mail is delivered although a rule failed. They must not go on without the
transaction: every further statement would be stored by itself, and the commit would call stored
what is gone.
"""

from __future__ import annotations

import contextlib
import sqlite3

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.store import Item, Mailbox, blobstore, create_user, session_scope
from pyexchangeserver.store.garbage import add_garbage_waker
from pyexchangeserver.store.models import ServerSetting

MAIL = b"From: sam@example.org\r\nTo: alice@example.com\r\nSubject: Lunch\r\n\r\nAt noon?\r\n"


def meet_a_full_disk(session: Session) -> None:
    """A statement of ``session`` that needs more pages than there are: ``database or disk is
    full``, as SQLite says it when a file cannot grow."""
    connection = session.connection()
    driver = connection.connection.driver_connection
    assert isinstance(driver, sqlite3.Connection)
    (pages,) = driver.execute("PRAGMA page_count").fetchone()
    driver.execute(f"PRAGMA max_page_count = {pages}")
    try:
        connection.execute(insert(ServerSetting).values(key="filler", value="x" * 1_000_000))
    finally:
        driver.execute("PRAGMA max_page_count = 1073741823")


def settings(factory: sessionmaker[Session]) -> list[str]:
    with session_scope(factory) as session:
        return list(session.scalars(select(ServerSetting.key).order_by(ServerSetting.key)))


def subjects(factory: sessionmaker[Session]) -> list[str]:
    with session_scope(factory) as session:
        return list(session.scalars(select(Item.subject).order_by(Item.id)))


def alices(session: Session) -> Mailbox:
    return session.scalars(select(Mailbox)).one()


def receive(factory: sessionmaker[Session]) -> int:
    """One mail for alice, in a transaction of its own, as the SMTP door takes it."""
    with session_scope(factory) as session:
        return deliver(session, alices(session), MAIL).id


def test_a_full_disk_costs_the_whole_transaction(factory: sessionmaker[Session]) -> None:
    """The ground of all this: SQLite takes back more than the statement that failed."""
    with factory() as session:
        driver = session.connection().connection.driver_connection
        assert isinstance(driver, sqlite3.Connection) and driver.in_transaction
        with pytest.raises(OperationalError, match="database or disk is full"):
            meet_a_full_disk(session)
        assert not driver.in_transaction


def test_the_commit_after_that_is_an_error(factory: sessionmaker[Session]) -> None:
    with pytest.raises(OperationalError), session_scope(factory) as session:
        session.execute(insert(ServerSetting).values(key="told", value="stored"))
        with contextlib.suppress(OperationalError):
            meet_a_full_disk(session)
    assert settings(factory) == []


def test_no_statement_after_that_is_stored_by_itself(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as session:
        with contextlib.suppress(OperationalError):
            meet_a_full_disk(session)
        with pytest.raises(OperationalError):
            session.execute(insert(ServerSetting).values(key="half", value="a change"))
        session.rollback()  # (and the session has a transaction again)
        session.execute(insert(ServerSetting).values(key="whole", value="a change"))
    assert settings(factory) == ["whole"]


def test_a_mail_whose_rule_met_a_full_disk_is_not_taken(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")

    def rules(session: Session, *_args: object, **_kwargs: object) -> list[object]:
        meet_a_full_disk(session)
        return []

    with monkeypatch.context() as patched:
        patched.setattr("pyexchangeserver.rules.engine.maybe_apply_rules", rules)
        with pytest.raises(OperationalError):
            receive(factory)
    assert subjects(factory) == []
    receive(factory)
    assert subjects(factory) == ["Lunch"], "the sender's next attempt arrives"


def test_a_delete_whose_look_for_garbage_met_a_full_disk_is_not_confirmed(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    item_id = receive(factory)
    add_garbage_waker(factory, lambda: None)

    def look(session: Session, *, up_to: int) -> int:
        meet_a_full_disk(session)
        return up_to

    monkeypatch.setattr(blobstore, "reclaimable_bytes", look)
    with pytest.raises(OperationalError), session_scope(factory) as session:
        session.delete(session.get_one(Item, item_id))
    assert subjects(factory) == ["Lunch"]
