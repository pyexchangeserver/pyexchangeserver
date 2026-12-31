"""The audit chain detects accidents, not tampering. The fix: the journal line carries id
and hash and a log level cannot silence it; each committed row's id and hash go to the root
helper's append-only file; ``audit.verify`` takes those anchors and finds a cut-back tail or a
rewrite."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.__main__ import _configure_logging
from pyexchangeserver.adminops import audit
from pyexchangeserver.adminops.audit import Anchor
from pyexchangeserver.config import Config
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit

T0 = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _no_sink():  # noqa: ANN202
    audit.set_anchor_sink(None)
    yield
    audit.set_anchor_sink(None)


def _fill(factory: sessionmaker[Session], n: int = 6) -> list[Anchor]:
    anchors: list[Anchor] = []
    with factory() as s:
        for i in range(n):
            row = audit.record(
                s,
                action="grant-admin",
                actor=f"admin{i}@x.test",
                actor_id=i,
                target="y@x.test",
                detail={"n": i},
                now=T0 + timedelta(seconds=i),
            )
            anchors.append(Anchor(row.id, row.hash))
        s.commit()
    return anchors


# ---- the journal line --------------------------------------------------------------------------


def test_the_journal_line_carries_the_id_and_the_hash(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.admin.audit"):
        (anchor,) = _fill(factory, 1)
    assert f"admin-audit id={anchor.id} hash={anchor.hash} " in caplog.text


@pytest.mark.parametrize("level", ["WARNING", "ERROR", "CRITICAL"])
def test_the_log_level_setting_cannot_silence_the_audit_lines(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture, level: str
) -> None:
    """LOG_LEVEL=WARNING, then Apply, used to stop the journal copy §2.3 relies on."""
    _configure_logging(Config(log_level=level))
    try:
        assert logging.getLogger("pyexchangeserver").level == getattr(logging, level)
        caplog.set_level(logging.DEBUG)
        _fill(factory, 1)
        assert "admin-audit id=" in caplog.text
        # even something that set the audit logger back is undone by the next record
        logging.getLogger("pyexchangeserver.admin.audit").setLevel(logging.ERROR)
        caplog.clear()
        _fill(factory, 1)
        assert "admin-audit id=" in caplog.text
    finally:
        logging.getLogger("pyexchangeserver").setLevel(logging.NOTSET)
        logging.getLogger("pyexchangeserver.admin.audit").setLevel(audit.LOG_LEVEL)


# ---- verify with anchors -----------------------------------------------------------------------


def test_untouched_rows_verify_with_anchors(factory: sessionmaker[Session]) -> None:
    anchors = _fill(factory)
    with factory() as s:
        result = audit.verify(s, [anchors[1], anchors[-1]])
    assert result.ok and result.checked == 6
    assert result.anchors_checked == 2 and result.last_anchored_id == anchors[-1].id


def test_without_anchors_verify_is_what_it_was(factory: sessionmaker[Session]) -> None:
    _fill(factory, 3)
    with factory() as s:
        assert audit.verify(s) == audit.Verification(True, 3)
        assert audit.verify(s, []) == audit.Verification(True, 3)
        assert audit.verify(s).anchors_checked == 0


def test_a_cut_back_tail_is_found(factory: sessionmaker[Session]) -> None:
    """The PoC: deleting the last rows left verify() ok."""
    anchors = _fill(factory)
    with factory() as s:
        s.execute(text("DELETE FROM admin_audit WHERE id > 3"))
        s.commit()
        assert audit.verify(s).ok  # the chain alone cannot tell
        result = audit.verify(s, anchors)
    assert not result.ok and result.bad_id == anchors[3].id
    assert "missing" in result.reason and "cut back" in result.reason


def test_a_rewritten_history_with_a_recomputed_chain_is_found(
    factory: sessionmaker[Session],
) -> None:
    """The PoC: editing an old row's actor and recomputing the chain with the public row_hash
    verified ok."""
    anchors = _fill(factory)
    with factory() as s:
        rows = list(s.scalars(select(AdminAudit).order_by(AdminAudit.id)))
        prev = ""
        for row in rows:
            if row.id == rows[1].id:
                row.actor = "someone-else@x.test"
            row.prev_hash = prev
            row.hash = audit.row_hash(
                prev,
                at=row.at,
                actor_id=row.actor_id,
                actor=row.actor,
                ip=row.ip,
                action=row.action,
                target=row.target,
                detail=row.detail,
            )
            prev = row.hash
        s.commit()
        assert audit.verify(s).ok  # internally consistent
        result = audit.verify(s, anchors)
    assert not result.ok and result.bad_id in {a.id for a in anchors}
    assert "rewritten" in result.reason


def test_a_false_anchor_never_gives_a_clean_log(factory: sessionmaker[Session]) -> None:
    anchors = _fill(factory, 3)
    with factory() as s:
        assert not audit.verify(s, [*anchors, Anchor(99, "0" * 64)]).ok
        assert not audit.verify(s, [Anchor(anchors[0].id, "f" * 64)]).ok


def test_many_anchors_are_compared(factory: sessionmaker[Session]) -> None:
    anchors = _fill(factory, 3)
    big = [*anchors] * 400  # duplicates collapse; the lookup is chunked
    with factory() as s:
        assert audit.verify(s, big).anchors_checked == 3


# ---- the sink: after the commit, best effort ---------------------------------------------------


def test_the_sink_gets_the_row_after_the_commit_and_not_before(
    factory: sessionmaker[Session],
) -> None:
    seen: list[tuple[int, str]] = []
    audit.set_anchor_sink(lambda i, h: seen.append((i, h)))
    with factory() as s:
        row = audit.record(s, action="x", now=T0)
        assert seen == []  # still in the caller's transaction
        s.commit()
        assert seen == [(row.id, row.hash)]
        s.commit()
    assert len(seen) == 1  # once


def test_a_rolled_back_row_is_never_anchored(factory: sessionmaker[Session]) -> None:
    seen: list[tuple[int, str]] = []
    audit.set_anchor_sink(lambda i, h: seen.append((i, h)))
    with factory() as s:
        audit.record(s, action="x", now=T0)
        s.rollback()
        s.commit()
    with pytest.raises(RuntimeError), session_scope(factory) as s:
        audit.record(s, action="y", now=T0)
        raise RuntimeError("the change failed")
    assert seen == []


def test_a_row_in_a_rolled_back_savepoint_is_not_anchored(factory: sessionmaker[Session]) -> None:
    seen: list[tuple[int, str]] = []
    audit.set_anchor_sink(lambda i, h: seen.append((i, h)))
    with factory() as s:
        kept = audit.record(s, action="kept", now=T0)
        savepoint = s.begin_nested()
        audit.record(s, action="undone", now=T0 + timedelta(seconds=1))
        savepoint.rollback()
        s.commit()
        assert seen == [(kept.id, kept.hash)]
    with factory() as s:
        assert [r.action for r in s.scalars(select(AdminAudit))] == ["kept"]


@pytest.mark.parametrize("stored", [True, False], ids=["committed", "rolled back"])
def test_a_released_savepoint_is_no_commit(factory: sessionmaker[Session], stored: bool) -> None:
    """A notice to the admins is written in a savepoint of its own, right after the row about the
    change. Its release handed the row on, though the change could still be undone."""
    seen: list[tuple[int, str]] = []
    audit.set_anchor_sink(lambda i, h: seen.append((i, h)))
    with factory() as s:
        row = audit.record(s, action="grant-admin", now=T0)
        anchor = (row.id, row.hash)
        with s.begin_nested():
            pass
        assert seen == []
        if stored:
            s.commit()
        else:
            s.rollback()
    assert seen == ([anchor] if stored else [])


def test_a_broken_sink_never_fails_the_commit(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    def boom(_i: int, _h: str) -> None:
        raise OSError("helper gone")

    audit.set_anchor_sink(boom)
    with factory() as s:
        audit.record(s, action="x", now=T0)
        s.commit()
    with factory() as s:
        assert s.scalars(select(AdminAudit)).all()
        assert audit.verify(s).ok
    assert "could not be handed on" in caplog.text


def test_with_no_sink_nothing_is_armed(factory: sessionmaker[Session]) -> None:
    with factory() as s:
        audit.record(s, action="x", now=T0)
        assert "audit_anchors_pending" not in s.info
        s.commit()


def test_a_session_that_records_twice_keeps_one_listener(factory: sessionmaker[Session]) -> None:
    seen: list[tuple[int, str]] = []
    audit.set_anchor_sink(lambda i, h: seen.append((i, h)))
    with factory() as s:
        audit.record(s, action="a", now=T0)
        audit.record(s, action="b", now=T0 + timedelta(seconds=1))
        s.commit()
        audit.record(s, action="c", now=T0 + timedelta(seconds=2))
        s.commit()
    assert [i for i, _h in seen] == [1, 2, 3]
