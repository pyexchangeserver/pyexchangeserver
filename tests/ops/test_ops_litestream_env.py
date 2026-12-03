"""The environment litestream is run with names the database: litestream.yml says
``path: ${PYX_DB_FILE}``, and only the ``pyx-litestream`` wrapper exports it, while the drill and
the monitor call the binary directly."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from pyxops import checks, drill
from pyxops.common import Completed, Secrets, Settings


def test_the_drill_restores_with_the_database_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYX_DB_FILE", raising=False)
    seen: dict[str, str] = {}

    def runner(_cmd: list[str], **kw: Any) -> Completed:
        seen.update(kw["env"])
        return Completed(0, "", "")

    live = tmp_path / "live.db"
    drill.restore_latest(Settings(), Secrets(bucket="b"), live, tmp_path / "out.db", runner)
    assert seen["PYX_DB_FILE"] == str(live)


def test_the_monitors_litestream_calls_name_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYX_DB_FILE", raising=False)
    seen: dict[str, str] = {}

    def run(_cmd: list[str], **kw: Any) -> Completed:
        seen.update(kw["env"])
        return Completed(0, "", "")

    settings = Settings(database_file=tmp_path / "x.db")
    deps = checks.Deps(settings=settings, secrets=Secrets(bucket="b"), run=run)
    checks._litestream(deps, "ltx", "-level", "9")
    assert seen["PYX_DB_FILE"] == str(tmp_path / "x.db")
