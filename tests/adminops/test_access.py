"""Devices, sync reset, web sign-ins, two-step (adminops.access)."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import access
from pyexchangeserver.adminops.accounts import AccountError
from pyexchangeserver.adminops.audit import Actor
from pyexchangeserver.store import Device, User, WebSession, create_user, session_scope
from pyexchangeserver.store.models import AdminAudit, WebTotp

ADMIN = Actor(address="boss@x.test", id=999, ip="192.0.2.1")


def _two(s: Session) -> tuple[User, User]:
    a, b = create_user(s, "a@x.test", "pw"), create_user(s, "b@x.test", "pw")
    s.flush()
    for user, name in ((a, "ios"), (b, "android")):
        s.add(Device(user_id=user.id, device_id=f"dev-{name}", device_type=name))
    s.flush()
    return a, b


def _actions(s: Session) -> list[str]:
    return list(s.scalars(select(AdminAudit.action).order_by(AdminAudit.id)))


def test_devices_are_listed_per_account_and_one_is_removed_with_an_audit_row(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        a, b = _two(s)
        assert [d.device_type for d in access.list_devices(s, a.id)] == ["ios"]
        assert access.remove_device_rows(s, a, device_id="dev-android", actor=ADMIN) == 0
        assert len(access.list_devices(s, b.id)) == 1
        assert _actions(s) == []  # nothing removed, nothing audited
        assert access.remove_device_rows(s, a, device_id="dev-ios", actor=ADMIN) == 1
        assert access.list_devices(s, a.id) == [] and len(access.list_devices(s, b.id)) == 1
        assert _actions(s) == ["device-remove"]


def test_reset_sync_rolls_the_epoch_and_counts_devices(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        a, _ = _two(s)
        assert a.mailbox is not None
        before = a.mailbox.sync_epoch
        done = access.reset_sync(s, a, actor=ADMIN)
        assert done.devices == 1 and done.old_epoch == before != done.new_epoch
        assert _actions(s) == ["sync-reset"]


def test_two_step_reset_and_session_revoke_refuse_oneself_and_change_nothing(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        a, _ = _two(s)
        me = Actor(address=a.primary_address, id=a.id)
        with pytest.raises(AccountError):
            access.reset_two_step(s, a, actor=me)
        with pytest.raises(AccountError):
            access.revoke_web_sessions(s, a, actor=me)
        assert _actions(s) == []


def test_two_step_reset_removes_the_secret_and_the_audit_row_holds_no_secret(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        a, _ = _two(s)
        s.add(WebTotp(user_id=a.id, secret="SECRETVALUE", recovery_hashes="[]"))
        s.flush()
        assert access.reset_two_step(s, a, actor=ADMIN) == (True, 0)
        assert s.get(WebTotp, a.id) is None
        assert access.reset_two_step(s, a, actor=ADMIN) == (False, 0)
        rows = list(s.scalars(select(AdminAudit)))
        assert [r.action for r in rows] == ["web-totp-reset"] * 2
        assert all("SECRETVALUE" not in r.detail for r in rows)
        assert not list(s.scalars(select(WebSession)))
