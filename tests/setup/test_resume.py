"""Setup mode survives a crash (the marker) and a resumed wizard reuses the account."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.setup import runner, state
from pyexchangeserver.store import create_user, session_scope
from pyexchangeserver.store.models import User
from pyexchangeserver.web.core import totp

from .harness import Browser, make_config, running
from .test_wizard import PASSWORD, _account, _through_domain


def _wanted(tmp_path: Path, factory: sessionmaker[Session]) -> bool:
    return state.setup_wanted(make_config(tmp_path, factory), factory)


def test_the_marker_decides_with_users(tmp_path: Path, factory: sessionmaker[Session]) -> None:
    assert _wanted(tmp_path, factory)  # empty
    with session_scope(factory) as s:
        create_user(s, "someone@example.test", PASSWORD)
    assert not _wanted(tmp_path, factory)  # the live box: users, no marker
    with session_scope(factory) as s:
        state.put(s, state.MARKER, "1")
    assert _wanted(tmp_path, factory)  # a crashed setup
    with session_scope(factory) as s:
        state.put(s, state.COMPLETE, "1")
    assert not _wanted(tmp_path, factory)  # finished wins


def test_claim_writes_the_marker_only_on_an_empty_database(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        create_user(s, "someone@example.test", PASSWORD)
        state.claim(s)
        assert state.get(s, state.MARKER) is None


def test_claim_on_an_empty_database_leaves_the_marker(factory: sessionmaker[Session]) -> None:
    with session_scope(factory) as s:
        state.claim(s)
        state.claim(s)
        assert state.get(s, state.MARKER) == "1"


def test_run_setup_leaves_the_marker(
    tmp_path: Path, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stub(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(runner, "serve_setup", stub)
    assert runner.run_setup(make_config(tmp_path, factory), factory) == 0
    with session_scope(factory) as s:
        assert state.get(s, state.MARKER) == "1"


async def _secret_of(b: Browser) -> str:
    session = next(iter(b.ctx.sessions._by_hash.values()))
    return str(session.data["totp_secret"])


async def test_a_resumed_wizard_asks_for_the_password_and_the_code(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    with session_scope(factory) as s:
        state.claim(s)
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        await _account(b)
        await b.get("/step/twostep")
        secret = await _secret_of(b)
        code = totp.code_for_step(secret, totp.step_at(datetime.now(UTC)))
        assert (await b.post("/step/twostep", {"code": code})).status == 303
        # the process dies here: the recovery codes were never acknowledged
    assert _wanted(tmp_path, factory)
    with session_scope(factory) as s:
        state.mark_done(s, "tls")  # the earlier steps are all saved; forget the two last
        s.delete(s.get(state.ServerSetting, "setup_account"))
    async with running(tmp_path, factory) as b:
        await b.sign_in()
        page = await b.get("/step/account")
        assert (
            "Continue with your account" in page.body_text and "admin@example.com" in page.body_text
        )
        assert 'name="code"' in page.body_text and 'name="confirm"' not in page.body_text
        # creating another account is still refused
        again = await b.post(
            "/step/account", {"local": "two", "password": PASSWORD, "confirm": PASSWORD}
        )
        assert again.status == 400
        bad_pw = await b.post("/step/account/resume", {"password": "nope", "code": code})
        assert bad_pw.status == 400 and "password is not right" in bad_pw.body_text
        bad_code = await b.post("/step/account/resume", {"password": PASSWORD, "code": "000000"})
        assert bad_code.status == 400 and "code is not right" in bad_code.body_text
        # twostep is redirected to the proof, not to a second enrolment
        step = await b.get("/step/twostep")
        assert step.status == 303 and step.headers["Location"] == "/step/account"
        good = totp.code_for_step(secret, totp.step_at(datetime.now(UTC)) + 1)
        ok = await b.post("/step/account/resume", {"password": PASSWORD, "code": good})
        assert ok.status == 303, ok.body_text
        with session_scope(factory) as s:
            done = state.done_steps(s)
            assert "account" in done and "twostep" in done
            assert s.scalar(select(func.count()).select_from(User)) == 1


async def test_a_resumed_wizard_with_no_two_step_yet_goes_on_to_it(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    with session_scope(factory) as s:
        state.claim(s)
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        await _account(b)
    with session_scope(factory) as s:
        s.delete(s.get(state.ServerSetting, "setup_account"))
    async with running(tmp_path, factory) as b:
        await b.sign_in()
        page = await b.get("/step/account")
        assert 'name="code"' not in page.body_text
        assert (await b.post("/step/account/resume", {"password": PASSWORD})).status == 303
        step = await b.get("/step/twostep")
        assert step.status == 200 and "two-step-secret" in step.body_text
