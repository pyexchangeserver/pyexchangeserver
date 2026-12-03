"""Delegates and folder permissions (adminops.sharing), strict and CLI modes."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import sharing
from pyexchangeserver.adminops.accounts import AccountError
from pyexchangeserver.adminops.audit import Actor
from pyexchangeserver.store import User, create_user, session_scope
from pyexchangeserver.store.models import AdminAudit

ADMIN = Actor(address="boss@x.test", id=999)


def _users(s: Session) -> tuple[User, User, User]:
    a, b, room = (
        create_user(s, "a@x.test", "pw"),
        create_user(s, "b@x.test", "pw"),
        create_user(s, "room@x.test", "pw", mailbox_type="Room"),
    )
    s.flush()
    return a, b, room


def test_a_delegate_is_added_changed_listed_and_removed_with_audit_rows(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        a, b, _ = _users(s)
        assert [c.address for c in sharing.candidates(s, a.id)] == ["b@x.test"]
        sharing.add_delegate(s, a, b, strict=True, actor=ADMIN)
        sharing.add_delegate(s, a, b, can_impersonate=True, strict=True, actor=ADMIN)
        (row,) = sharing.delegates_of(s, a)
        assert row.address == "b@x.test" and row.can_impersonate and row.can_send_on_behalf
        assert sharing.candidates(s, a.id) == []
        assert sharing.drop_delegate(s, a, b, actor=ADMIN) is True
        assert sharing.drop_delegate(s, a, b, actor=ADMIN) is False
        actions = list(s.scalars(select(AdminAudit.action).order_by(AdminAudit.id)))
        assert actions == ["delegate-set", "delegate-set", "delegate-remove"]


def test_strict_refuses_oneself_a_room_and_a_disabled_account_but_the_cli_mode_does_not(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        a, b, room = _users(s)
        b.is_active = False
        for target in (a, b, room):
            with pytest.raises(AccountError):
                sharing.add_delegate(s, a, target, strict=True, actor=ADMIN)
        assert sharing.delegates_of(s, a) == []
        sharing.add_delegate(s, a, room)  # the CLI keeps working as before
        assert len(sharing.delegates_of(s, a)) == 1


def test_a_folder_permission_is_read_and_set_and_junk_is_refused(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        a, b, _ = _users(s)
        assert sharing.get_permission(s, a, "calendar", "default") == "AvailabilityOnly"
        assert (
            sharing.set_permission(s, a, "calendar", "B@x.test", "reviewer", strict=True)
            == "Reviewer"
        )
        assert sharing.get_permission(s, a, "calendar", "b@x.test") == "Reviewer"
        for folder, who, role in (
            ("nope", "default", "Reviewer"),
            ("calendar", "default", "Godlike"),
            ("calendar", "stranger@elsewhere.test", "Reviewer"),
            ("calendar", "a@x.test", "Reviewer"),
            ("root", "default", "Reviewer"),
        ):
            with pytest.raises(AccountError):
                sharing.set_permission(s, a, folder, who, role, strict=True)
        rows = {(r.folder, r.grantee, r.role) for r in sharing.permission_rows(s, a)}
        assert ("calendar", "b@x.test", "Reviewer") in rows
        assert ("calendar", "default", "AvailabilityOnly") in rows
        assert list(s.scalars(select(AdminAudit.action))) == ["folder-permission-set"]
