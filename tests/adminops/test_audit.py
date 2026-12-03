"""The audit hash chain, the journal copy, and that no secret reaches either."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import audit
from pyexchangeserver.store.models import AdminAudit

T0 = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)


def _fill(factory: sessionmaker[Session], n: int = 4) -> None:
    with factory() as s:
        for i in range(n):
            audit.record(
                s,
                action="grant-admin",
                actor=f"admin{i}@x.test",
                actor_id=i,
                ip="203.0.113.5",
                target="y@x.test",
                detail={"n": i},
                now=T0 + timedelta(seconds=i),
            )
        s.commit()


def test_an_empty_log_verifies(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        assert audit.verify(s) == audit.Verification(True, 0)


def test_rows_chain_and_verify(factory: sessionmaker[Session]) -> None:
    _fill(factory)
    with factory() as s:
        rows = list(s.scalars(select(AdminAudit).order_by(AdminAudit.id)))
        assert rows[0].prev_hash == ""
        assert all(rows[i].prev_hash == rows[i - 1].hash for i in range(1, 4))
        assert len({r.hash for r in rows}) == 4
        assert audit.verify(s) == audit.Verification(True, 4)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE admin_audit SET target = 'evil@x.test' WHERE id = 2",
        "UPDATE admin_audit SET detail = '{}' WHERE id = 3",
        "UPDATE admin_audit SET at = '2020-01-01 00:00:00.000000' WHERE id = 2",
        "DELETE FROM admin_audit WHERE id = 2",
    ],
)
def test_a_changed_or_removed_row_is_found(factory: sessionmaker[Session], sql: str) -> None:
    _fill(factory)
    with factory() as s:
        s.execute(text(sql))
        s.commit()
        result = audit.verify(s)
        assert not result.ok
        assert result.bad_id in (2, 3)


def test_removing_the_last_row_is_not_detectable_but_the_rest_still_verifies(
    factory: sessionmaker[Session],
) -> None:
    # A truncated tail holds no later hash to contradict it: the journal copy is what catches it.
    _fill(factory)
    with factory() as s:
        s.execute(text("DELETE FROM admin_audit WHERE id = 4"))
        s.commit()
        assert audit.verify(s).ok


def test_a_rolled_back_change_leaves_no_row(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        audit.record(s, action="x", now=T0)
        s.rollback()
    with factory() as s:
        assert s.scalars(select(AdminAudit)).all() == []


def test_the_journal_gets_a_copy(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.admin.audit"):
        _fill(factory, 1)
    assert "action=grant-admin" in caplog.text and "target=y@x.test" in caplog.text


def test_no_secret_reaches_the_table_or_the_log(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.admin.audit"), factory() as s:
        audit.record(
            s,
            action="settings-set",
            detail={
                "SMARTHOST_PASSWORD": "hunter2-canary",
                "password": "hunter2-canary",
                "totp_code": "hunter2-canary",
                "nested": {"api_key": "hunter2-canary", "ok": "fine"},
                "keys": ["hunter2-canary"],
                "name": "SMARTHOST",
            },
            now=T0,
        )
        s.commit()
        row = s.scalars(select(AdminAudit)).one()
        assert "hunter2-canary" not in row.detail
        assert "fine" in row.detail and "SMARTHOST" in row.detail
        assert audit.verify(s).ok
    assert "hunter2-canary" not in caplog.text


def test_long_values_are_capped(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        row = audit.record(s, action="a" * 500, target="t" * 900, detail={"v": "x" * 5000}, now=T0)
        assert len(row.action) <= 64 and len(row.target) <= 320 and len(row.detail) < 700
        s.commit()
        assert audit.verify(s).ok
