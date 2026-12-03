"""The settings overlay under the env file, validation, revert, the CLI."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin import cli
from pyexchangeserver.adminops import audit, settings
from pyexchangeserver.config import Config
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit, ServerSetting


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for name in list(os.environ):
        if name.startswith("PYEXCHANGE_"):
            monkeypatch.delenv(name)


def test_no_overlay_is_byte_for_byte_today(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYEXCHANGE_SMARTHOST", "relay.example:587")
    monkeypatch.setenv("PYEXCHANGE_GREYLIST", "0")
    assert Config.from_env({}) == Config.from_env() == Config.from_env(None)
    assert Config.from_env().smarthost == "relay.example:587"
    assert Config.from_env() == dataclasses.replace(Config.from_env())


def test_overlay_fills_gaps_and_the_env_file_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    overlay = {"SMARTHOST": "db.example:25", "GREYLIST": "0", "SMTP_MAX_CONNECTIONS": "3"}
    config = Config.from_env(overlay)
    assert (config.smarthost, config.greylist_enabled, config.smtp_max_connections) == (
        "db.example:25",
        False,
        3,
    )
    monkeypatch.setenv("PYEXCHANGE_SMARTHOST", "env.example")
    monkeypatch.setenv("PYEXCHANGE_GREYLIST", "")  # set but empty: still the env file's word
    config = Config.from_env(overlay)
    assert config.smarthost == "env.example" and config.greylist_enabled is True
    assert config.smtp_max_connections == 3
    # the overlay never leaks into a later call without one
    monkeypatch.delenv("PYEXCHANGE_SMARTHOST")
    assert Config.from_env().smarthost is None


def test_put_validates_by_building_a_config(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        assert settings.put(s, "SMARTHOST", " Relay.Example:587 ") == "Relay.Example:587"
        assert settings.put(s, "GREYLIST", "off") == "0"
        assert settings.put(s, "LOG_LEVEL", "debug") == "DEBUG"
        assert settings.put(s, "ADMIN_ALLOW_IPS", "10.0.0.1, 192.168.0.0/16") == (
            "10.0.0.1/32,192.168.0.0/16"
        )
        for key, bad in [
            ("SMARTHOST", "bad host:99999"),
            ("SMTP_MAX_CONNECTIONS", "0"),
            ("SMTP_MAX_CONNECTIONS", "ten"),
            ("GREYLIST", "maybe"),
            ("GREYLIST_MIN_WAIT", "-5"),
            ("LOG_LEVEL", "LOUD"),
            ("ADMIN_ALLOW_IPS", "not-an-ip"),
            ("AUTH_LIMIT_BLOCKS", "x,y"),
            ("DMARC_REPORT_ADDRESS", "nope"),
            ("SMARTHOST_USER", "a\nb"),
            ("PYEXCHANGE_X", "1"),
            ("DATABASE_URL", "sqlite:///x"),
        ]:
            with pytest.raises(settings.SettingsError):
                settings.put(s, key, bad)
        assert settings.read_overlay(s) == {
            "SMARTHOST": "Relay.Example:587",
            "GREYLIST": "0",
            "LOG_LEVEL": "DEBUG",
            "ADMIN_ALLOW_IPS": "10.0.0.1/32,192.168.0.0/16",
        }


def test_a_key_the_env_sets_is_read_only(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYEXCHANGE_SMARTHOST", "env.example")
    assert settings.env_locked("SMARTHOST") and not settings.env_locked("GREYLIST")
    with session_scope(factory) as s, pytest.raises(settings.SettingsError, match="env file"):
        settings.put(s, "SMARTHOST", "other.example")


def test_empty_value_clears_and_audit_never_holds_a_secret(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        settings.put(s, "SMARTHOST_PASSWORD", "hunter2-canary")
        settings.put(s, "SMARTHOST", "relay.example")
        settings.put(s, "SMARTHOST", "")
        settings.put(s, "SMARTHOST_PASSWORD", "")
    with session_scope(factory) as s:
        rows = s.scalars(select(AdminAudit).order_by(AdminAudit.id)).all()
        assert [r.action for r in rows] == [
            "settings-set",
            "settings-set",
            "settings-clear",
            "settings-clear",
        ]
        assert all("hunter2-canary" not in r.detail for r in rows)
        assert audit.verify(s).ok
        assert settings.read_overlay(s) == {}


def test_load_overlay_reads_the_database_and_never_creates_one(
    factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with session_scope(factory) as s:
        settings.put(s, "SMTP_MAX_CONNECTIONS", "7")
        s.add(ServerSetting(key="NOT_EDITABLE", value="x"))
    url = str(factory.kw["bind"].url)
    assert settings.load_overlay(url) == {"SMTP_MAX_CONNECTIONS": "7"}
    missing = tmp_path / "nope.db"
    assert settings.load_overlay(f"sqlite+pysqlite:///{missing}") == {}
    assert not missing.exists()
    # a database from before this release has no table: also {}
    import sqlite3

    old = tmp_path / "old.db"
    sqlite3.connect(old).close()
    before = old.read_bytes()
    assert settings.load_overlay(f"sqlite+pysqlite:///{old}") == {}
    assert old.read_bytes() == before  # found as it was: not switched to WAL, nothing written


def test_revert(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        settings.put(s, "SMARTHOST", "old.example")
        settings.put(s, "GREYLIST", "0")
        settings.snapshot_for_revert(s)
        settings.put(s, "SMARTHOST", "new.example")
        settings.put(s, "LOG_LEVEL", "DEBUG")
        settings.remove(s, "GREYLIST")
    with session_scope(factory) as s:
        assert settings.revert(s)
        assert settings.read_overlay(s) == {"SMARTHOST": "old.example", "GREYLIST": "0"}
        assert not settings.revert(s)  # the snapshot is spent
        assert s.get(ServerSetting, settings.REVERT_KEY) is None


def test_client_allowed() -> None:
    open_ = Config.from_env()
    assert settings.client_allowed(open_, "203.0.113.9")
    closed = Config.from_env({"ADMIN_ALLOW_IPS": "10.0.0.0/8,2001:db8::/32"})
    assert settings.client_allowed(closed, "10.1.2.3")
    assert settings.client_allowed(closed, "2001:db8::1")
    assert not settings.client_allowed(closed, "203.0.113.9")
    assert not settings.client_allowed(closed, "garbage")


def test_cli_reads_the_overlay_and_clears_the_allow_list(
    factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(factory.kw["bind"].url))
    with session_scope(factory) as s:
        settings.put(s, "ADMIN_ALLOW_IPS", "10.0.0.0/8")
        settings.put(s, "GREYLIST", "0")
        settings.snapshot_for_revert(s)
    seen: list[Config] = []

    def spy(config: Config, _args: object) -> int:
        seen.append(config)
        return 0

    monkeypatch.setattr(cli, "cmd_list_admins", spy)
    # the parser bound the old function; build the parser after the patch
    assert cli.main(["list-admins"]) == 0
    assert seen[0].admin_allow_ips == ("10.0.0.0/8",) and seen[0].greylist_enabled is False

    assert cli.main(["admin-allow-clear"]) == 0
    assert "cleared" in capsys.readouterr().out
    assert cli.main(["admin-allow-clear"]) == 0
    assert "no admin allow-list" in capsys.readouterr().out
    with session_scope(factory) as s:
        assert settings.read_overlay(s) == {"GREYLIST": "0"}
        actors = {r.actor for r in s.scalars(select(AdminAudit))}
        assert actors == {"cli"}
    assert cli.main(["settings-revert"]) == 0
    with session_scope(factory) as s:
        # The allow-list is hot; a revert leaves it as it is (here: cleared by root)
        assert settings.read_overlay(s) == {"GREYLIST": "0"}
    assert cli.main(["settings-revert"]) == 0
    assert "nothing changed" in capsys.readouterr().out
