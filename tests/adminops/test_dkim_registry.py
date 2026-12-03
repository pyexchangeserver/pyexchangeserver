"""The DKIM registry follows mail_domain rows; reload() changes the next signature."""

from __future__ import annotations

import logging
import re
import stat
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin.dkim_keygen import generate_key
from pyexchangeserver.adminops import dkim as dk
from pyexchangeserver.adminops.dkim import DkimError, DkimRegistry
from pyexchangeserver.adminops.domains import sync_from_config
from pyexchangeserver.config import Config
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import MailDomain


def _mail(sender: str) -> bytes:
    return (
        f"From: {sender}\r\nTo: bob@example.net\r\nSubject: Hi\r\n"
        "Date: Fri, 16 Oct 2026 10:00:00 +0000\r\nMessage-ID: <a@x>\r\n\r\nhello\r\n"
    ).encode()


def _sig(signed: bytes) -> tuple[str | None, str | None]:
    d = re.search(rb"DKIM-Signature:.*?\bd=([^;\s]+)", signed, re.S)
    s = re.search(rb"DKIM-Signature:.*?\bs=([^;\s]+)", signed, re.S)
    return (d.group(1).decode() if d else None, s.group(1).decode() if s else None)


def _add(factory: sessionmaker[Session], name: str, **kw: object) -> None:
    with session_scope(factory) as s:
        s.add(MailDomain(name=name, **kw))


def test_env_seeded_rows_sign_like_the_env_signer(
    factory: sessionmaker[Session], tmp_path: Path
) -> None:
    main = generate_key("main.test", "s1", tmp_path)
    other = generate_key("other.test", "s2", tmp_path)
    config = Config(
        dkim_domain="main.test",
        dkim_selector="s1",
        dkim_key_path=main.path,
        dkim_keys=(("other.test", "s2", other.path),),
    )
    with session_scope(factory) as s:
        sync_from_config(s, config)
    reg = DkimRegistry(factory, config)
    reg.reload()
    assert _sig(reg.signer(_mail("a@other.test"))) == ("other.test", "s2")
    assert _sig(reg.signer(_mail("a@sub.other.test"))) == ("other.test", "s2")
    assert _sig(reg.signer(_mail("a@main.test"))) == ("main.test", "s1")
    assert _sig(reg.signer(_mail("a@unknown.test"))) == ("main.test", "s1")  # primary fallback


def test_no_keys_leaves_mail_unsigned(factory: sessionmaker[Session]) -> None:
    _add(factory, "plain.test")
    reg = DkimRegistry(factory)
    assert reg.reload() == ()
    mail = _mail("a@plain.test")
    assert reg.signer(mail) == mail


def test_bad_key_warns_and_falls_back(
    factory: sessionmaker[Session], tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    main = generate_key("main.test", "s1", tmp_path)
    bad = tmp_path / "bad.pem"
    bad.write_bytes(b"not a key")
    _add(factory, "main.test", selector="s1", key_path=str(main.path), is_primary=True)
    _add(factory, "bad.test", selector="s2", key_path=str(bad))
    _add(factory, "gone.test", selector="s3", key_path=str(tmp_path / "missing.pem"))
    reg = DkimRegistry(factory)
    with caplog.at_level(logging.WARNING, logger="pyexchangeserver"):
        reg.reload()
    texts = [r.getMessage() for r in caplog.records]
    assert any("bad.test" in t and "unusable" in t for t in texts)
    assert any("gone.test" in t and "unreadable" in t for t in texts)
    assert _sig(reg.signer(_mail("a@bad.test"))) == ("main.test", "s1")


def test_reload_changes_the_next_signature_with_no_restart(
    factory: sessionmaker[Session], tmp_path: Path
) -> None:
    _add(factory, "a.test", is_primary=True)
    reg = DkimRegistry(factory)
    signer = reg.signer  # what the relay holds
    reg.reload()
    mail = _mail("x@a.test")
    assert signer(mail) == mail  # no key yet
    with session_scope(factory) as s:
        dk.make_domain_key(s, "a.test", "k1", tmp_path)
    assert signer(mail) == mail  # committed but not reloaded: unchanged
    reg.reload()
    assert _sig(signer(mail)) == ("a.test", "k1")
    with session_scope(factory) as s:
        dk.stage_rotation(s, "a.test", "k2", tmp_path)
    reg.reload()
    assert _sig(signer(mail)) == ("a.test", "k1")  # staged only
    with session_scope(factory) as s:
        dk.complete_rotation(s, "a.test")
    reg.reload()
    assert _sig(signer(mail)) == ("a.test", "k2")
    with session_scope(factory) as s:
        dk.drop_domain_key(s, "a.test", tmp_path)
    reg.reload()
    assert signer(mail) == mail
    # the dropped key is gone; the rotated-out k1 file was left for the caller
    assert [p.name for p in tmp_path.glob("*.pem")] == ["a.test.k1.pem"]


def test_rotation_rules_and_files(factory: sessionmaker[Session], tmp_path: Path) -> None:
    _add(factory, "a.test")
    with session_scope(factory) as s:
        with pytest.raises(DkimError):
            dk.stage_rotation(s, "a.test", "k2", tmp_path)  # nothing to rotate
        key = dk.make_domain_key(s, "a.test", "k1", tmp_path)
        assert stat.S_IMODE(key.path.stat().st_mode) == 0o600
        with pytest.raises(DkimError):
            dk.make_domain_key(s, "a.test", "k9", tmp_path)  # has a key
        with pytest.raises(DkimError):
            dk.stage_rotation(s, "a.test", "k1", tmp_path)  # same selector
        nxt = dk.stage_rotation(s, "a.test", "k2", tmp_path)
        with pytest.raises(DkimError):
            dk.stage_rotation(s, "a.test", "k3", tmp_path)  # already staged
        assert dk.staged_txt_value(s, "a.test") == nxt.txt_value
        with pytest.raises(DkimError):
            dk.make_domain_key(s, "nope.test", "k1", tmp_path)
    with session_scope(factory) as s:
        row = s.scalars(select(MailDomain)).one()
        assert (row.selector, row.next_selector) == ("k1", "k2")
        old = dk.complete_rotation(s, "a.test")
        assert old == str(key.path) and key.path.exists()
        assert (row.selector, row.next_selector, row.next_key_path) == ("k2", "", "")
        with pytest.raises(DkimError):
            dk.complete_rotation(s, "a.test")


def test_drop_leaves_files_outside_the_dkim_dir(
    factory: sessionmaker[Session], tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    mine = tmp_path / "mine"
    key = generate_key("a.test", "k1", elsewhere)
    _add(factory, "a.test", selector="k1", key_path=str(key.path))
    with session_scope(factory) as s:
        dk.drop_domain_key(s, "a.test", mine)
        row = s.scalars(select(MailDomain)).one()
        assert row.selector == "" and row.key_path == ""
    assert key.path.exists()


def test_config_reads_dkim_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_DKIM_DIR", raising=False)
    assert Config.from_env().dkim_dir == Path("/etc/pyexchangeserver/dkim")
    monkeypatch.setenv("PYEXCHANGE_DKIM_DIR", "/x/dkim")
    assert Config.from_env().dkim_dir == Path("/x/dkim")
