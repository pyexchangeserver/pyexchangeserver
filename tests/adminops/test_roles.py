"""The admin role, the first-user rule, the last-admin guard, the CLI."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin import cli
from pyexchangeserver.adminops import audit, roles
from pyexchangeserver.store import create_user, session_scope
from pyexchangeserver.store.models import AdminAudit, User, WebTotp

A, B, ROOM = "a@x.test", "b@x.test", "room@x.test"


def _user(s: Session, address: str, **kw: str) -> User:
    user = create_user(s, address, "pw", **kw)
    s.flush()
    return user


def _two_step(s: Session, user: User) -> None:
    s.add(WebTotp(user_id=user.id, secret="s"))
    s.flush()


def test_first_user_becomes_admin_second_does_not(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        first = _user(s, A)
        assert roles.promote_first_user(s, first)
        second = _user(s, B)
        assert not roles.promote_first_user(s, second)
    with session_scope(factory) as s:
        assert [u.primary_address for u in roles.list_admins(s)] == [A]
        assert s.scalars(select(AdminAudit.action)).all() == ["admin-first-user"]


def test_a_no_login_or_room_first_user_is_not_promoted(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        assert not roles.promote_first_user(s, _user(s, A), no_login=True)


def test_a_room_is_never_promoted(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        room = create_user(s, ROOM, "pw", mailbox_type="Room")
        s.flush()
        assert not roles.promote_first_user(s, room)
        assert roles.list_admins(s) == []


def test_web_grant_needs_active_user_mailbox_with_two_step(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        user = _user(s, A)
        with pytest.raises(roles.RoleError, match="two-step"):
            roles.grant_admin(s, user)
        _two_step(s, user)
        user.is_active = False
        with pytest.raises(roles.RoleError, match="disabled"):
            roles.grant_admin(s, user)
        user.is_active = True
        room = create_user(s, ROOM, "pw", mailbox_type="Room")
        s.flush()
        _two_step(s, room)
        with pytest.raises(roles.RoleError, match="not a user mailbox"):
            roles.grant_admin(s, room)
        assert roles.grant_admin(s, user)
        assert not roles.grant_admin(s, user)


def test_cli_grant_skips_the_two_step_rule(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        user = _user(s, A)
        assert roles.grant_admin(s, user, strict=False)
        assert user.is_admin


def test_last_admin_guard(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        a, b = _user(s, A), _user(s, B)
        roles.grant_admin(s, a, strict=False)
        with pytest.raises(roles.LastAdminError):
            roles.revoke_admin(s, a)
        with pytest.raises(roles.LastAdminError):
            roles.guard_last_admin(s, a, "disabled")
        roles.guard_last_admin(s, b, "deleted")  # not an admin: never trips
        roles.grant_admin(s, b, strict=False)
        a.is_active = False  # a disabled admin does not count
        with pytest.raises(roles.LastAdminError):
            roles.revoke_admin(s, b)
        a.is_active = True
        assert roles.revoke_admin(s, a)
        assert not roles.revoke_admin(s, a)


def test_transfer(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        a, b = _user(s, A), _user(s, B)
        roles.grant_admin(s, a, strict=False)
        with pytest.raises(roles.RoleError):
            roles.transfer_admin(s, a, b)  # b has no two-step
        _two_step(s, b)
        roles.transfer_admin(s, a, b, actor=audit.Actor("a@x.test", a.id, "203.0.113.1"))
        assert [u.primary_address for u in roles.list_admins(s)] == [B]
        rows = s.scalars(select(AdminAudit).order_by(AdminAudit.id)).all()
        assert [r.action for r in rows] == ["admin-grant", "admin-grant", "admin-revoke"]
        assert rows[1].actor == "a@x.test" and rows[1].ip == "203.0.113.1"


def test_cli(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(factory.kw["bind"].url))
    with session_scope(factory) as s:
        _user(s, A)
        _user(s, B)
    assert cli.main(["list-admins"]) == 0
    assert "(no admins)" in capsys.readouterr().out
    assert cli.main(["grant-admin", "nobody@x.test"]) == 1
    assert cli.main(["grant-admin", A.upper()]) == 0
    assert cli.main(["grant-admin", A]) == 0
    assert "already" in capsys.readouterr().out
    assert cli.main(["list-admins"]) == 0 and A in capsys.readouterr().out
    assert cli.main(["revoke-admin", A]) == 1
    assert "last active admin" in capsys.readouterr().err
    assert cli.main(["grant-admin", B]) == 0
    assert cli.main(["revoke-admin", A]) == 0
    with session_scope(factory) as s:
        assert audit.verify(s).ok
        rows = s.scalars(select(AdminAudit)).all()
        # three role changes, and a one-time enrolment code for each of the two grants
        assert [r.actor for r in rows] == ["cli"] * len(rows) and len(rows) == 5


def test_cli_add_user_promotes_only_the_first(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(factory.kw["bind"].url))
    assert cli.main(["add-user", "dmarc@x.test", "--no-login"]) == 0
    assert cli.main(["add-user", A, "--password", "pw"]) == 0  # users exist: not the first
    assert cli.main(["list-admins"]) == 0
    assert "(no admins)" in capsys.readouterr().out


def test_cli_add_user_first_account_is_admin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{tmp_path / 'f.db'}")
    assert cli.main(["add-user", A, "--password", "pw"]) == 0
    assert cli.main(["add-user", B, "--password", "pw"]) == 0
    capsys.readouterr()
    assert cli.main(["list-admins"]) == 0
    out = capsys.readouterr().out
    assert A in out and B not in out
