"""The trusted-forwarder list: add, list, remove, the limit, and rows going with the user."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import accounts
from pyexchangeserver.store import TrustedForwarder, User, create_user, session_scope
from pyexchangeserver.store.forwarders import add_forwarder, list_forwarders, remove_forwarder


def _two_users(factory: sessionmaker[Session]) -> tuple[int, int]:
    with session_scope(factory) as session:
        a = create_user(session, "a@example.com", "pw")
        b = create_user(session, "b@example.com", "pw")
        session.flush()
        return a.id, b.id


def test_add_list_remove(factory: sessionmaker[Session]) -> None:
    a, b = _two_users(factory)
    with session_scope(factory) as session:
        assert add_forwarder(session, a, "Fwd@Outlook.com", limit=20)
        assert add_forwarder(session, a, "other@gmail.com", limit=20)
        assert add_forwarder(session, b, "fwd@outlook.com", limit=20)
    with session_scope(factory) as session:
        assert list_forwarders(session, a) == ["fwd@outlook.com", "other@gmail.com"]
        assert list_forwarders(session, b) == ["fwd@outlook.com"]
        assert remove_forwarder(session, a, "FWD@outlook.com")
        assert not remove_forwarder(session, a, "fwd@outlook.com")
    with session_scope(factory) as session:
        assert list_forwarders(session, a) == ["other@gmail.com"]
        assert list_forwarders(session, b) == ["fwd@outlook.com"]


def test_a_duplicate_is_a_no_op(factory: sessionmaker[Session]) -> None:
    a, _b = _two_users(factory)
    with session_scope(factory) as session:
        assert add_forwarder(session, a, "fwd@outlook.com", limit=1)
        assert add_forwarder(session, a, "FWD@outlook.com", limit=1)  # held already, within limit
        assert list_forwarders(session, a) == ["fwd@outlook.com"]


def test_the_limit(factory: sessionmaker[Session]) -> None:
    a, _b = _two_users(factory)
    with session_scope(factory) as session:
        for n in range(3):
            assert add_forwarder(session, a, f"n{n}@outlook.com", limit=3)
        assert not add_forwarder(session, a, "n3@outlook.com", limit=3)
        assert len(list_forwarders(session, a)) == 3


def test_the_rows_go_with_the_user(factory: sessionmaker[Session]) -> None:
    a, b = _two_users(factory)
    with session_scope(factory) as session:
        add_forwarder(session, a, "fwd@outlook.com", limit=20)
        add_forwarder(session, b, "fwd@outlook.com", limit=20)
        user = session.get(User, a)
        assert user is not None
        user.is_active = False
    accounts.delete_user(factory, a, confirm_address="a@example.com")
    with session_scope(factory) as session:
        assert session.scalar(select(func.count()).select_from(TrustedForwarder)) == 1
        assert list_forwarders(session, b) == ["fwd@outlook.com"]
