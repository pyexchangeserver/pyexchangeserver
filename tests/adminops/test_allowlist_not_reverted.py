"""The admin allow-list is read at once, not at the next start, so a pending-settings
discard, a snapshot or a revert must never touch it (it used to be deleted: the panel opened to
everyone after a failed restart)."""

from __future__ import annotations

import dataclasses

import pytest
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import settings
from pyexchangeserver.config import Config
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import ServerSetting

KEY = "ADMIN_ALLOW_IPS"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for name in list(os.environ):
        if name.startswith("PYEXCHANGE_"):
            monkeypatch.delenv(name)


def _stored(factory: sessionmaker[Session], key: str) -> str | None:
    with session_scope(factory) as s:
        row = s.get(ServerSetting, key)
        return row.value if row else None


def _running() -> Config:
    return Config.from_env({"SMARTHOST": "old.example:25"})


def test_the_allow_list_is_never_pending(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        settings.put(s, "SMARTHOST", "new.example:25")
        settings.put(s, KEY, "10.0.0.1")
        keys = [p.key for p in settings.pending_changes(s, _running())]
    assert keys == ["SMARTHOST"]


def test_discard_keeps_the_allow_list(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        settings.put(s, "SMARTHOST", "new.example:25")
        settings.put(s, KEY, "10.0.0.1")
    with session_scope(factory) as s:
        assert settings.discard_pending(s, _running()) == ["SMARTHOST"]
    assert _stored(factory, KEY) == "10.0.0.1/32"
    assert _stored(factory, "SMARTHOST") == "old.example:25"


def test_revert_keeps_the_allow_list_and_the_snapshot_does_not_hold_it(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        settings.put(s, "SMARTHOST", "old.example:25")
        settings.put(s, KEY, "10.0.0.1")
        settings.snapshot_for_revert(s)  # nothing given: the stored ones
    assert KEY not in (_stored(factory, settings.REVERT_KEY) or "")
    with session_scope(factory) as s:
        settings.put(s, "SMARTHOST", "new.example:25")
        settings.put(s, KEY, "10.0.0.2")  # changed after the snapshot: it is hot, it stays
        assert settings.revert(s) is True
    assert _stored(factory, "SMARTHOST") == "old.example:25"
    assert _stored(factory, KEY) == "10.0.0.2/32"


def test_an_old_snapshot_that_names_the_allow_list_does_not_restore_it(
    factory: sessionmaker[Session],
) -> None:
    import json

    with session_scope(factory) as s:
        settings.put(s, KEY, "10.0.0.9")
        s.add(ServerSetting(key=settings.REVERT_KEY, value=json.dumps({KEY: "1.2.3.4/32"})))
    with session_scope(factory) as s:
        assert settings.revert(s) is True
    assert _stored(factory, KEY) == "10.0.0.9/32"


def test_it_is_the_only_hot_key() -> None:
    assert frozenset({KEY}) == settings.HOT_KEYS
    assert dataclasses.is_dataclass(settings.Pending)
