"""Mail_domain rows from the configuration, idempotent, never overwritten."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import domains
from pyexchangeserver.config import Config
from pyexchangeserver.store import add_alias, create_user, session_scope
from pyexchangeserver.store.models import MailDomain


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for name in list(os.environ):
        if name.startswith("PYEXCHANGE_"):
            monkeypatch.delenv(name)


def _rows(s: Session) -> dict[str, MailDomain]:
    return {d.name: d for d in s.scalars(select(MailDomain))}


def test_domains_come_from_users_aliases_and_env(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DKIM_DOMAIN", "Main.Test.")
    monkeypatch.setenv("PYEXCHANGE_DKIM_SELECTOR", "s1")
    monkeypatch.setenv("PYEXCHANGE_DKIM_KEY_PATH", str(tmp_path / "main.pem"))
    monkeypatch.setenv("PYEXCHANGE_DKIM_KEYS", f"other.test:s2:{tmp_path / 'other.pem'}")
    with session_scope(factory) as s:
        user = create_user(s, "A@Users.Test", "pw")
        s.flush()
        add_alias(s, user, "a@alias.test")
    with session_scope(factory) as s:
        result = domains.sync_from_config(s, Config.from_env())
        assert sorted(result.created) == ["alias.test", "main.test", "other.test", "users.test"]
    with session_scope(factory) as s:
        rows = _rows(s)
        main = rows["main.test"]
        assert (main.is_primary, main.selector, main.key_path) == (
            True,
            "s1",
            str(tmp_path / "main.pem"),
        )
        other = rows["other.test"]
        assert (other.is_primary, other.selector) == (False, "s2")
        assert rows["users.test"].key_path == "" and not rows["users.test"].is_primary
        assert sum(d.is_primary for d in rows.values()) == 1


def test_idempotent_and_never_overwrites(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DKIM_DOMAIN", "main.test")
    with session_scope(factory) as s:
        create_user(s, "a@main.test", "pw")
    with session_scope(factory) as s:
        assert domains.sync_from_config(s, Config.from_env()).created == ["main.test"]
    with session_scope(factory) as s:
        row = _rows(s)["main.test"]
        row.selector, row.key_path, row.is_primary = "rotated", "/etc/k.pem", False
    monkeypatch.setenv("PYEXCHANGE_DKIM_SELECTOR", "env-sel")
    monkeypatch.setenv("PYEXCHANGE_DKIM_KEY_PATH", "/env/key.pem")
    with session_scope(factory) as s:
        assert domains.sync_from_config(s, Config.from_env()).created == []
    with session_scope(factory) as s:
        row = _rows(s)["main.test"]
        assert (row.selector, row.key_path, row.is_primary) == ("rotated", "/etc/k.pem", False)
        assert len(_rows(s)) == 1


def test_an_empty_server_has_no_domains_and_no_primary(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        assert domains.sync_from_config(s, Config.from_env()).created == []
        assert _rows(s) == {}


def test_address_domain() -> None:
    assert domains.address_domain("x@Y.Z.") == "y.z"
    assert domains.address_domain("nodomain") == ""
