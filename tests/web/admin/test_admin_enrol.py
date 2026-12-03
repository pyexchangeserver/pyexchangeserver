"""An admin account without two-step cannot enrol from a session alone."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from pyexchangeserver.admin import cli
from pyexchangeserver.adminops import enrol
from pyexchangeserver.adminops.audit import CLI
from pyexchangeserver.store import User, WebTotp, session_scope
from pyexchangeserver.store.models import AdminAudit, Item, ServerSetting
from pyexchangeserver.web.core import totp

from ..harness import PASSWORD, WebHarness, current_code
from .support import Admin, make_admin, make_ready_admin, post


def _issue(harness: WebHarness, address: str) -> str:
    with session_scope(harness.factory) as s:
        user = s.scalar(select(User).where(User.primary_address == address))
        assert user is not None
        return enrol.issue(s, user, actor=CLI)


async def _enable(admin: Admin, secret: str, enrol_code: str | None, steps: int = 0):  # noqa: ANN202
    token = await admin.harness.csrf_token(admin.browser)
    data = {"secret": secret, "code": current_code(secret, steps)}
    if enrol_code is not None:
        data["enrol_code"] = enrol_code
    return await post(admin.browser, "/settings/two-step/enable", data, token=token)


def _has_totp(admin: Admin) -> bool:
    with session_scope(admin.harness.factory) as s:
        return s.get(WebTotp, admin.user.user_id) is not None


def _actions(admin: Admin) -> list[str]:
    with session_scope(admin.harness.factory) as s:
        return list(s.scalars(select(AdminAudit.action).order_by(AdminAudit.id)))


async def test_a_thief_with_only_the_password_cannot_enrol_or_elevate(make_web) -> None:
    """The reproduction of the review: no code, own secret, then elevate with the own code."""
    admin = await make_admin(make_web, two_step=False)
    secret = totp.new_secret()
    r = await _enable(admin, secret, None)
    assert r.status == 422 and "one-time code" in await r.text()
    assert not _has_totp(admin)
    r = await _enable(admin, secret, "ABCD-EFGH-JKMN-PQRS")  # a guess
    assert r.status == 422 and not _has_totp(admin)
    token = await admin.harness.csrf_token(admin.browser)
    r = await post(
        admin.browser,
        "/admin/elevate",
        {"password": PASSWORD, "code": current_code(secret, 1)},
        token=token,
    )
    assert r.status == 422
    assert (await admin.browser.get("/admin/users", allow_redirects=False)).status != 200


async def test_the_setup_page_asks_an_admin_for_the_code_and_a_user_for_none(make_web) -> None:
    admin = await make_admin(make_web, two_step=False)
    assert "enrol_code" in await (await admin.browser.get("/settings/two-step")).text()
    plain = await make_web()
    page = await (await plain.browser(plain.user).get("/settings/two-step")).text()
    assert "enrol_code" not in page


async def test_a_non_admin_enrols_as_before(make_web) -> None:
    harness = await make_web()
    assert harness.user is not None
    browser = harness.browser(harness.user)
    secret = totp.new_secret()
    token = await harness.csrf_token(browser)
    r = await post(
        browser,
        "/settings/two-step/enable",
        {"secret": secret, "code": current_code(secret)},
        token=token,
    )
    assert r.status == 200 and "recovery" in (await r.text()).lower()


async def test_the_right_code_enrols_once_and_tells_the_admins(make_web) -> None:
    admin = await make_admin(make_web, two_step=False)
    other = admin.harness.add_user("second@example.invalid")
    from .support import grant

    grant(admin.harness, other)
    code = _issue(admin.harness, admin.user.address)
    secret = totp.new_secret()
    r = await _enable(admin, secret, code.lower().replace("-", " "))  # typing is forgiving
    assert r.status == 200 and _has_totp(admin)
    assert "admin-enrolled" in _actions(admin)
    with session_scope(admin.harness.factory) as s:
        assert s.get(ServerSetting, enrol.KEY_PREFIX + str(admin.user.user_id)) is None
        subjects = [
            str(i.subject) for i in s.scalars(select(Item)) if "two-step set up" in str(i.subject)
        ]
    assert len(subjects) == 2  # both admins
    # the code is spent: with two-step off again it works no more
    with session_scope(admin.harness.factory) as s:
        row = s.get(WebTotp, admin.user.user_id)
        assert row is not None
        s.delete(row)
    assert (await _enable(admin, totp.new_secret(), code, steps=1)).status == 422


async def test_a_wrong_code_is_counted_audited_and_five_burn_it(make_web) -> None:
    admin = await make_admin(make_web, two_step=False)
    code = _issue(admin.harness, admin.user.address)
    secret = totp.new_secret()
    for _ in range(enrol.MAX_WRONG):
        assert (await _enable(admin, secret, "AAAA-AAAA-AAAA-AAAA")).status == 422
    assert _actions(admin).count("admin-enrol-refused") == enrol.MAX_WRONG
    # even the right code is dead now: a new one is needed
    assert (await _enable(admin, secret, code)).status == 422 and not _has_totp(admin)
    new = _issue(admin.harness, admin.user.address)
    assert (await _enable(admin, secret, new)).status == 200 and _has_totp(admin)
    with session_scope(admin.harness.factory) as s:  # no code is in the audit table
        text = " ".join(f"{r.detail} {r.action} {r.target}" for r in s.scalars(select(AdminAudit)))
    assert code.replace("-", "") not in text and new.replace("-", "") not in text


async def test_a_code_runs_out_after_an_hour_and_belongs_to_one_account(make_web) -> None:
    admin = await make_admin(make_web, two_step=False)
    other = admin.harness.add_user("second@example.invalid")
    from .support import grant

    grant(admin.harness, other)
    theirs = _issue(admin.harness, other.address)
    secret = totp.new_secret()
    assert (await _enable(admin, secret, theirs)).status == 422 and not _has_totp(admin)
    mine = _issue(admin.harness, admin.user.address)
    key = enrol.KEY_PREFIX + str(admin.user.user_id)
    with session_scope(admin.harness.factory) as s:
        row = s.get(ServerSetting, key)
        assert row is not None
        state = json.loads(row.value)
        state["until"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        row.value = json.dumps(state)
    assert (await _enable(admin, secret, mine)).status == 422 and not _has_totp(admin)
    with session_scope(admin.harness.factory) as s:
        assert s.get(ServerSetting, key) is None  # an expired code is swept when tried


async def test_the_panel_reset_of_an_admin_shows_a_code_once_to_the_resetting_admin(
    make_web,
) -> None:
    boss = await make_ready_admin(make_web)
    h = boss.harness
    peer = h.add_user("peer@example.invalid")
    from ..harness import add_totp
    from .support import grant

    add_totp(h.factory, peer)
    grant(h, peer)
    token = await h.csrf_token(boss.browser)
    r = await post(
        boss.browser, f"/admin/users/{peer.user_id}/access/two-step/reset", {}, token=token
    )
    assert r.status == 200
    page = await r.text()
    assert "One-time code for" in page and "peer@example.invalid" in page
    with session_scope(h.factory) as s:
        assert s.get(ServerSetting, enrol.KEY_PREFIX + str(peer.user_id)) is not None
        assert "admin-enrol-code" in list(s.scalars(select(AdminAudit.action)))
    again = await (await boss.browser.get(f"/admin/users/{peer.user_id}/access")).text()
    assert "One-time code for" not in again
    # and a plain user's reset shows none
    plain = h.add_user("plain@example.invalid")
    add_totp(h.factory, plain)
    r = await post(
        boss.browser, f"/admin/users/{plain.user_id}/access/two-step/reset", {}, token=token
    )
    assert r.status == 303


def _cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{tmp_path / 'c.db'}")


def test_the_command_line_prints_a_code_for_an_admin_without_two_step_and_only_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _cli_env(monkeypatch, tmp_path)
    assert cli.main(["add-user", "first@x.test", "--password", "pw"]) == 0
    out = capsys.readouterr().out
    assert "first account" in out and "one-time code is" in out
    assert cli.main(["add-user", "alex@x.test", "--password", "pw"]) == 0
    assert "one-time code" not in capsys.readouterr().out
    # alex@: grant-admin, then enrol with the code
    assert cli.main(["grant-admin", "alex@x.test"]) == 0
    out = capsys.readouterr().out
    assert "one-time code is" in out
    # an admin who already has two-step: nothing extra, and admin-enrol-code says so
    from pyexchangeserver.config import Config
    from pyexchangeserver.store import create_db_engine, create_session_factory

    factory = create_session_factory(create_db_engine(Config.from_env().database_url))
    with session_scope(factory) as s:
        user = s.scalar(select(User).where(User.primary_address == "first@x.test"))
        assert user is not None
        s.add(WebTotp(user_id=user.id, secret="s"))
    assert cli.main(["admin-enrol-code", "first@x.test"]) == 0
    assert "needs no code" in capsys.readouterr().out
    assert cli.main(["admin-enrol-code", "nobody@x.test"]) == 1
    assert cli.main(["add-user", "bob@x.test", "--password", "pw"]) == 0
    capsys.readouterr()
    assert cli.main(["admin-enrol-code", "bob@x.test"]) == 1  # not an admin
    assert cli.main(["admin-enrol-code", "alex@x.test"]) == 0
    assert "one-time code is" in capsys.readouterr().out
    assert cli.main(["grant-admin", "first@x.test"]) == 0  # already admin, has two-step
    assert "one-time code" not in capsys.readouterr().out


async def test_an_existing_account_is_granted_admin_then_enrols_with_the_code(
    make_web, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The usual route: the account exists, two-step is off; grant-admin prints the code, the
    owner enrols with it in the browser, then elevates with password and an app code."""
    admin = await make_admin(make_web, two_step=False)
    code = _issue(admin.harness, admin.user.address)  # what grant-admin prints
    secret = totp.new_secret()
    assert (await _enable(admin, secret, code)).status == 200
    token = await admin.harness.csrf_token(admin.browser)
    r = await post(
        admin.browser,
        "/admin/elevate",
        {"password": PASSWORD, "code": current_code(secret, 1)},
        token=token,
    )
    assert r.status == 303
    assert (await admin.browser.get("/admin/users")).status == 200


async def test_the_forced_setup_path_asks_for_the_code_too(make_web) -> None:
    from ..harness import dev_config

    admin = await make_admin(make_web, two_step=False, config=dev_config(web_require_totp=True))
    home = await admin.browser.get("/", allow_redirects=False)
    assert home.status in (302, 303) and home.headers["Location"].endswith("/settings/two-step")
    page = await (await admin.browser.get("/settings/two-step")).text()
    assert "required" in page and "enrol_code" in page
    secret = totp.new_secret()
    assert (await _enable(admin, secret, None)).status == 422 and not _has_totp(admin)
    code = _issue(admin.harness, admin.user.address)
    assert (await _enable(admin, secret, code)).status == 200 and _has_totp(admin)
