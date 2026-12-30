"""The monitor's certificate check surfaces a failing renewal (the server's daily task
writes ``<state dir>/tls/renewal.json``) while there are still weeks of validity left."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pyxops import checks
from pyxops.checks import Deps
from pyxops.common import Settings

NOW = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)


@pytest.fixture
def state(box: Settings, tmp_path: Path) -> tuple[Settings, Path]:
    state_dir = tmp_path / "state"
    (state_dir / "tls").mkdir(parents=True)
    env = box.app_env_file
    env.write_text(
        env.read_text(encoding="utf-8") + f"PYEXCHANGE_STATE_DIR={state_dir}\n", encoding="utf-8"
    )
    return replace(box), state_dir / "tls" / "renewal.json"


def result(settings: Settings, days: float):  # noqa: ANN201
    d = Deps(settings=settings, now=lambda: NOW.timestamp())
    not_after = (NOW + timedelta(days=days)).timestamp()
    return checks._cert_result(d, "tls.https", "TLS certificate on 443", not_after, hint="HINT")


def write(path: Path, **kw: object) -> None:
    record = {"ok": False, "outcome": "failed", "error": "ChallengeFailed: no", "failures": 3}
    path.write_text(json.dumps({**record, **kw}), encoding="utf-8")


def test_a_failing_renewal_is_an_alert_inside_the_renewal_window(
    state: tuple[Settings, Path],
) -> None:
    settings, path = state
    write(path)
    res = result(settings, 20)
    assert not res.ok
    assert "certificate renewal is failing, 3 tries: ChallengeFailed: no" in res.detail


def test_a_failing_renewal_far_from_expiry_is_not_yet_an_alert(
    state: tuple[Settings, Path],
) -> None:
    settings, path = state
    write(path)
    assert result(settings, 60).ok


@pytest.mark.parametrize("days", [89, 60, 20, 5])
def test_a_damaged_certificate_is_an_alert_however_long_the_loaded_one_lasts(
    state: tuple[Settings, Path], days: int
) -> None:
    """The next start of the server would fail, whoever or whatever causes it."""
    settings, path = state
    write(path, damaged=True)
    res = result(settings, days)
    assert not res.ok and "do not restart the server" in res.detail
    assert "renewal is failing, 3 tries: ChallengeFailed: no" in res.detail
    write(path, damaged=False)
    assert result(settings, 60).ok and "restart" not in result(settings, 20).detail
    write(path, ok=True, outcome="renewed", failures=0, error="", damaged=True)
    assert result(settings, 60).ok  # (only a failure says so)


def test_near_expiry_the_alert_carries_both_reasons(state: tuple[Settings, Path]) -> None:
    settings, path = state
    write(path)
    res = result(settings, 5)
    assert not res.ok and "HINT" in res.detail and "renewal is failing" in res.detail


def test_a_good_record_or_none_changes_nothing(state: tuple[Settings, Path]) -> None:
    settings, path = state
    assert result(settings, 20).ok  # no record
    write(path, ok=True, outcome="not due", failures=0, error="")
    assert result(settings, 20).ok
    assert not result(settings, 5).ok  # the old rule still holds


def test_hostile_records_are_ignored_or_made_safe(
    state: tuple[Settings, Path], tmp_path: Path
) -> None:
    settings, path = state
    write(path, error="bad\nline\x1b[31m" + "x" * 1000)
    res = result(settings, 20)
    assert "\n" not in res.detail and "\x1b" not in res.detail and len(res.detail) < 400
    path.write_text("not json", encoding="utf-8")
    assert result(settings, 20).ok
    path.write_text("[1, 2]", encoding="utf-8")
    assert result(settings, 20).ok
    path.write_text(json.dumps({"ok": False, "error": "x" * 100000}), encoding="utf-8")
    assert result(settings, 20).ok  # over the size limit: not read as a record
    path.unlink()
    secret = tmp_path / "secret"
    secret.write_text(json.dumps({"ok": False, "error": "FROM-A-LINK"}), encoding="utf-8")
    path.symlink_to(secret)
    assert result(settings, 20).ok  # a symlink is not followed


def test_without_a_state_directory_there_is_nothing_to_read(box: Settings) -> None:
    assert checks.renewal_status_path(box) is None
    assert result(box, 20).ok
