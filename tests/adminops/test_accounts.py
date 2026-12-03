"""Accounts (list, create, edit names; reset, disable, delete)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import accounts
from pyexchangeserver.adminops.accounts import AccountError
from pyexchangeserver.adminops.audit import Actor
from pyexchangeserver.store import User, session_scope
from pyexchangeserver.store.models import AdminAudit, MailDomain

GOOD = "purple-otter-lamp-92"
ADMIN = Actor(address="boss@x.test", id=999, ip="192.0.2.1")


@pytest.fixture
def domain(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        s.add(MailDomain(name="x.test"))


def test_the_first_account_that_can_sign_in_becomes_admin_and_the_second_does_not(
    factory: sessionmaker[Session], domain: None
) -> None:
    with session_scope(factory) as s:
        first = accounts.create_account(s, address="a@x.test", kind="User", password=GOOD)
        second = accounts.create_account(s, address="b@x.test", kind="User", password=GOOD)
        assert first.is_admin and not second.is_admin


def test_a_first_room_or_no_login_account_is_not_promoted(
    factory: sessionmaker[Session], domain: None
) -> None:
    with session_scope(factory) as s:
        room = accounts.create_account(s, address="r@x.test", kind="Room")
        silent = accounts.create_account(s, address="n@x.test", kind="NoLogin")
        assert not room.is_admin and not silent.is_admin


def test_a_refused_create_leaves_no_row_and_no_audit(
    factory: sessionmaker[Session], domain: None
) -> None:
    with session_scope(factory) as s:
        for bad in ("a@other.test", "not an address", "a@x.test\nBcc: z@x.test"):
            with pytest.raises(AccountError):
                accounts.create_account(s, address=bad, kind="User", password=GOOD)
        with pytest.raises(AccountError):
            accounts.create_account(s, address="a@x.test", kind="User", password="short")
        with pytest.raises(AccountError):
            accounts.create_account(s, address="a@x.test", kind="Spy", password=GOOD)
        assert s.scalar(select(User.id)) is None and s.scalar(select(AdminAudit.id)) is None


def test_edit_names_keeps_the_address_and_writes_one_row(
    factory: sessionmaker[Session], domain: None
) -> None:
    with session_scope(factory) as s:
        user = accounts.create_account(s, address="a@x.test", kind="User", password=GOOD)
        accounts.edit_names(
            s, user, display_name="  A <i>", given_name="A", surname="B", actor=ADMIN
        )
        accounts.edit_names(s, user, display_name="A <i>", given_name="A", surname="B", actor=ADMIN)
        assert user.display_name == "A <i>" and user.primary_address == "a@x.test"
        actions = s.scalars(select(AdminAudit.action).order_by(AdminAudit.id)).all()
        assert actions == ["user-create", "admin-first-user", "user-edit-names"]


def test_the_list_pages_and_searches_by_alias_without_counting_wildcards(
    factory: sessionmaker[Session], domain: None
) -> None:
    from pyexchangeserver.store import add_alias

    with session_scope(factory) as s:
        for n in range(5):
            u = accounts.create_account(s, address=f"u{n}@x.test", kind="User", password=GOOD)
        add_alias(s, u, "zed@x.test")
        rows, total = accounts.list_users(s, limit=2, offset=2)
        assert total == 5 and [r.address for r in rows] == ["u2@x.test", "u3@x.test"]
        found, count = accounts.list_users(s, query="ZED")
        assert [r.address for r in found] == ["u4@x.test"] and count == 1 and found[0].aliases == 1
        assert accounts.list_users(s, query="%")[1] == 0
