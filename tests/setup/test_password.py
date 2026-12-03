"""The wizard uses the real password policy of adminops/passwords.py."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.setup import steps

from .harness import running
from .test_wizard import _through_domain


def test_policy_is_the_shared_one() -> None:
    assert steps.password_problem("short", "admin", "example.com")
    assert steps.password_problem("a-fine-passphrase-of-words", "admin", "example.com") is None
    assert "name of your address" in str(
        steps.password_problem("my-admin-passphrase-1", "admin", "example.com")
    )
    assert steps.password_problem("password1234", "admin", "example.com")  # a common one


async def test_the_form_refuses_a_common_password(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        await b.get("/step/account")
        r = await b.post(
            "/step/account", {"local": "ann", "password": "password1234", "confirm": "password1234"}
        )
        assert r.status == 400 and "password1234" not in r.body_text
