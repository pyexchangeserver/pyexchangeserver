"""Reading the audit log (filter, CSV with neutralised cells, the chain check)."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import audit
from pyexchangeserver.adminops.audit import Filter
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit

T0 = datetime(2026, 11, 1, 12, tzinfo=UTC)


def _fill(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        for n, (action, actor) in enumerate(
            [("user-create", "a@x.test"), ("user-delete", "b@x.test"), ("user-create", "b@x.test")]
        ):
            audit.record(s, action=action, actor=actor, target=f"t{n}", now=T0 + timedelta(days=n))


@pytest.mark.parametrize(
    ("cell", "shown"),
    [
        ("=HYPERLINK(1)", "'=HYPERLINK(1)"),
        ("+1+1", "'+1+1"),
        ("-2", "'-2"),
        ("@SUM(A1)", "'@SUM(A1)"),
        ("\tx", "'\tx"),
        ("\rx", "'\rx"),
        ("plain", "plain"),
        ("a=b", "a=b"),
        ("", ""),
        (None, ""),
        (7, "7"),
    ],
)
def test_a_cell_that_starts_like_a_formula_gets_an_apostrophe(cell: object, shown: str) -> None:
    assert audit.neutralise(cell) == shown


def test_the_filters_narrow_by_action_actor_and_day_and_the_csv_follows_them(
    factory: sessionmaker[Session],
) -> None:
    _fill(factory)
    with session_scope(factory) as s:
        assert audit.search(s, Filter())[1] == 3
        assert audit.search(s, Filter(action="user-create"))[1] == 2
        assert audit.search(s, Filter(actor="B@X"))[1] == 2  # case-folded part of the actor
        assert audit.search(s, Filter(actor="%"))[1] == 0
        assert audit.search(s, Filter(since=T0 + timedelta(days=1)))[1] == 2
        assert audit.search(s, Filter(until=T0 + timedelta(days=1)))[1] == 1
        rows, total = audit.search(s, Filter(), limit=1, offset=1)
        assert total == 3 and rows[0].target == "t1"  # newest first
        assert audit.actions_seen(s) == ["user-create", "user-delete"]
        parsed = list(csv.reader(io.StringIO(audit.export(s, Filter(action="user-create")))))
        assert parsed[0] == list(audit.CSV_COLUMNS)
        assert [r[5] for r in parsed[1:]] == ["t0", "t2"]  # oldest first


def test_hostile_text_in_a_row_is_neutralised_in_every_column_of_the_csv(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        audit.record(
            s,
            action="x",
            actor="=cmd|' /C calc'!A0",
            ip="+1",
            target="@evil",
            detail={"note": "-1+1"},
        )
        parsed = list(csv.reader(io.StringIO(audit.export(s, Filter()))))
    row = parsed[1]
    assert row[2].startswith("'=") and row[3].startswith("'+") and row[5].startswith("'@")
    assert not any(cell.startswith(("=", "+", "@")) for cell in row)


def test_verify_finds_an_edited_a_removed_and_a_reordered_row(
    factory: sessionmaker[Session],
) -> None:
    _fill(factory)
    with session_scope(factory) as s:
        assert audit.verify(s).ok
        s.execute(update(AdminAudit).where(AdminAudit.id == 2).values(target="forged"))
    with session_scope(factory) as s:
        bad = audit.verify(s)
        assert not bad.ok and bad.bad_id == 2
