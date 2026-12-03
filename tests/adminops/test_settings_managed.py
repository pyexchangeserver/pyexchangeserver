"""The managed settings (rspamd's address and password), the pending state and the
statistics parser. Hostile first."""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import settings
from pyexchangeserver.config import Config
from pyexchangeserver.rspamd import parse_stats
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit, ServerSetting


def test_parse_stats_keeps_numbers_and_short_printable_text_only() -> None:
    hostile = parse_stats(
        {
            "version": "<script>\x1b[31m" + "v" * 100,
            "scanned": float("inf"),
            "spam_count": -4,
            "ham_count": True,
            "learned": "7",
            "uptime": 12.9,
            "actions": {"<b>a</b>\r\n": 5, "b": "x"},
        }
    )
    assert "\x1b" not in hostile.version and len(hostile.version) <= 40
    assert (hostile.scanned, hostile.spam, hostile.ham, hostile.learned) == (0, 0, 0, 0)
    assert hostile.uptime_seconds == 12
    assert dict(hostile.actions) == {"<b>a</b>": 5, "b": 0}
    for junk in (None, [], "x", 5):
        assert parse_stats(junk).scanned == 0


def test_a_managed_setting_is_not_editable_by_put(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s, pytest.raises(settings.SettingsError):
        settings.put(s, "RSPAMD_URL", "http://127.0.0.1:11333")


def test_put_managed_audits_the_key_and_never_the_secret(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYEXCHANGE_RSPAMD_URL", raising=False)
    with session_scope(factory) as s:
        settings.put_managed(s, "RSPAMD_URL", settings.RSPAMD_LOOPBACK_URL)
        settings.put_managed(s, "RSPAMD_PASSWORD", "pw-123456")
        settings.put_managed(s, "RSPAMD_PASSWORD", None)
    with session_scope(factory) as s:
        text = json.dumps([a.detail for a in s.scalars(select(AdminAudit))])
        assert "pw-123456" not in text and "RSPAMD_PASSWORD" in text
        assert s.get(ServerSetting, "RSPAMD_PASSWORD") is None
    with session_scope(factory) as s, pytest.raises(settings.SettingsError):
        settings.put_managed(s, "RSPAMD_URL", "http://x\r\ny")
    with session_scope(factory) as s, pytest.raises(settings.SettingsError):
        settings.put_managed(s, "LOG_LEVEL", "DEBUG")


def test_the_env_file_wins_over_a_managed_setting(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYEXCHANGE_RSPAMD_URL", "http://127.0.0.1:11333")
    with session_scope(factory) as s, pytest.raises(settings.SettingsError):
        settings.put_managed(s, "RSPAMD_URL", None)


def test_pending_and_discard_and_revert_cover_the_managed_keys(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYEXCHANGE_RSPAMD_URL", raising=False)
    running = Config.from_env({"RSPAMD_URL": "http://127.0.0.1:11333", "RSPAMD_PASSWORD": "old"})
    assert settings.in_force(running) == {
        "RSPAMD_URL": "http://127.0.0.1:11333",
        "RSPAMD_PASSWORD": "old",
    }
    with session_scope(factory) as s:
        settings.put_managed(s, "RSPAMD_URL", "http://127.0.0.1:11333")
        settings.put_managed(s, "RSPAMD_PASSWORD", "old")
        assert settings.pending_changes(s, running) == []
        settings.put_managed(s, "RSPAMD_PASSWORD", "new")
        settings.put_managed(s, "RSPAMD_URL", None)
        keys = {p.key for p in settings.pending_changes(s, running)}
        assert keys == {"RSPAMD_URL", "RSPAMD_PASSWORD"}
        settings.snapshot_for_revert(s, settings.in_force(running))
    with session_scope(factory) as s:
        assert settings.revert(s)
        assert settings.read_overlay(s) == {
            "RSPAMD_URL": "http://127.0.0.1:11333",
            "RSPAMD_PASSWORD": "old",
        }
        settings.put_managed(s, "RSPAMD_URL", None)
        assert settings.discard_pending(s, running) == ["RSPAMD_URL"]
        assert settings.pending_changes(s, running) == []
