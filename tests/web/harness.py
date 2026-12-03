"""Shared pieces of the web UI test fixtures (importable; ``conftest.py`` holds the fixtures)."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

from aiohttp import ClientSession, CookieJar, web
from aiohttp.test_utils import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.config import Config
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.store import User, add_alias, create_user, session_scope
from pyexchangeserver.web.core import totp
from pyexchangeserver.web.core.sessions import (
    CookieNames,
    NewSession,
    create_session,
)
from pyexchangeserver.web.core.twostep import enable_two_step

#: The origin the test apps are configured with (a POST must carry exactly this ``Origin``).
ORIGIN = "http://127.0.0.1:18444"
#: The password of every test user unless a test says otherwise.
PASSWORD = "correct horse battery staple"

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

_CSRF_META = re.compile(r'<meta name="csrf-token" content="([0-9a-f]+)">')


@dataclass(frozen=True)
class WebUser:
    """A user the test made (not collected by pytest: no ``Test`` prefix)."""

    user_id: int
    address: str
    password: str
    mailbox_id: int


def add_user(
    factory: sessionmaker[Session],
    address: str,
    *,
    password: str = PASSWORD,
    aliases: Sequence[str] = (),
    active: bool = True,
) -> WebUser:
    with session_scope(factory) as session:
        user = create_user(session, address, password)
        user.is_active = active
        for alias in aliases:
            add_alias(session, user, alias)
        session.flush()
        assert user.mailbox is not None
        return WebUser(user.id, user.primary_address, password, user.mailbox.id)


@dataclass(frozen=True)
class TotpSetup:
    """A user's two-step as a test made it: the secret and the recovery codes shown once."""

    secret: str
    recovery_codes: list[str]


def current_code(secret: str, steps: int = 0, *, now: datetime | None = None) -> str:
    """The code an authenticator app shows now (``steps`` 30 s later; negative: earlier)."""
    return totp.code_for_step(secret, totp.step_at(now or datetime.now(UTC)) + steps)


def add_totp(
    factory: sessionmaker[Session], user: WebUser, *, now: datetime | None = None
) -> TotpSetup:
    """Turn two-step on for ``user`` through the real setup function. It happens at ``now`` (by
    default two minutes ago): the code that confirms the setup cannot sign in, so the test's own
    codes must belong to a newer step than the setup's."""
    now = now or datetime.now(UTC) - timedelta(minutes=2)
    secret = totp.new_secret()
    with session_scope(factory) as session:
        codes = enable_two_step(session, user.user_id, secret, current_code(secret, now=now), now)
    assert codes is not None
    return TotpSetup(secret, codes)


def add_session(
    factory: sessionmaker[Session], user: WebUser, *, keep: bool = False, user_agent: str = ""
) -> NewSession:
    """A session for ``user`` made directly (no sign-in, no argon2): the fast way into a page."""
    with session_scope(factory) as session:
        row = session.get(User, user.user_id)
        assert row is not None
        new = create_session(
            session,
            user_id=user.user_id,
            password_hash=row.password_hash,
            keep=keep,
            user_agent=user_agent,
            ip="127.0.0.1",
        )
        assert new is not None
        return new


def cookie_arguments(names: CookieNames, value: str) -> dict[str, Any]:
    """``ClientSession`` arguments that present the session cookie: through the jar for the dev
    (unprefixed, non-Secure) names, a fixed header for ``__Host-`` ones (the jar would not send a
    ``Secure`` cookie over the test server's plain http)."""
    if names.secure:
        return {"headers": {"Cookie": f"{names.session}={value}"}}
    return {"cookies": {names.session: value}}


@dataclass
class WebHarness:
    app: web.Application
    client: TestClient
    config: Config
    factory: sessionmaker[Session]
    read_factory: sessionmaker[Session]
    write_engine: Engine
    read_engine: Engine
    bus: NotificationBus
    names: CookieNames
    #: The default user ``client`` is signed in as (``None`` when the test asked for no sign-in).
    user: WebUser | None = None
    _browsers: list[ClientSession] = field(default_factory=list)

    def add_user(self, address: str, **kwargs: Any) -> WebUser:
        return add_user(self.factory, address, **kwargs)

    def browser(
        self, user: WebUser | None = None, *, keep: bool = False, user_agent: str = ""
    ) -> ClientSession:
        """A fresh client (its own cookie jar) against this app: anonymous when ``user`` is
        ``None``, else signed in as ``user`` with a session made directly."""
        kwargs: dict[str, Any] = {}
        if user is not None:
            new = add_session(self.factory, user, keep=keep, user_agent=user_agent)
            kwargs = cookie_arguments(self.names, new.cookie_value)
        session = ClientSession(
            base_url=str(self.client.make_url("/")),
            cookie_jar=CookieJar(unsafe=True),
            **kwargs,
        )
        self._browsers.append(session)
        return session

    async def csrf_token(self, browser: ClientSession | TestClient) -> str:
        """The signed-in browser's CSRF token, as ``app.js`` reads it from the page."""
        response = await browser.get("/")
        match = _CSRF_META.search(await response.text())
        assert match, "the page carries no csrf-token (is the browser signed in?)"
        return match.group(1)

    async def close(self) -> None:
        for browser in self._browsers:
            await browser.close()


WebFactory = Callable[..., Awaitable[WebHarness]]


def dev_config(**overrides: Any) -> Config:
    values: dict[str, Any] = {
        "web_port": 18444,
        "web_host": ("127.0.0.1",),
        "web_origin": ORIGIN,
        "web_dev": True,
    }
    values.update(overrides)
    return Config(**values)


_FORM_TOKEN = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')


async def sign_in(
    browser: ClientSession | TestClient,
    username: str,
    password: str,
    *,
    keep: bool = False,
    next_path: str | None = None,
    origin: str | None = ORIGIN,
    headers: dict[str, str] | None = None,
    token: str | None = None,
    extra: dict[str, str] | None = None,
    fetch_form: bool = True,
):  # noqa: ANN201 - aiohttp's ClientResponse
    """The sign-in flow as a browser does it: GET the form (for its CSRF token and the
    pre-session cookie), then POST it. Not redirected: the caller looks at the first answer.
    ``fetch_form=False`` skips the GET (the caller brings the token and the cookies)."""
    query = f"?next={quote(next_path, safe='')}" if next_path else ""
    found = None
    if fetch_form:
        page = await browser.get(f"/signin{query}", headers=headers)
        found = _FORM_TOKEN.search(await page.text())
    data = {
        "csrf_token": token if token is not None else (found.group(1) if found else ""),
        "username": username,
        "password": password,
        **({"keep": "1"} if keep else {}),
        **(extra or {}),
    }
    request_headers = dict(headers or {})
    if origin is not None:
        request_headers["Origin"] = origin
    return await browser.post("/signin", data=data, headers=request_headers, allow_redirects=False)


def table_rows(harness: WebHarness, model: type[Any]) -> list[Any]:
    """Every row of a store table (expunged plain copies: ``__dict__`` values only)."""
    from sqlalchemy import select

    with session_scope(harness.factory) as session:
        rows = session.scalars(select(model)).all()
        return [
            SimpleNamespace(**{c.name: getattr(r, c.name) for c in r.__table__.columns})
            for r in rows
        ]


_CODE_FORM_TOKEN = _FORM_TOKEN


async def submit_code(
    browser: ClientSession | TestClient,
    code: str,
    *,
    origin: str | None = ORIGIN,
    headers: dict[str, str] | None = None,
):  # noqa: ANN201 - aiohttp's ClientResponse
    """The second step as a browser does it: GET the code page (for its CSRF token), POST the
    code. Not redirected."""
    page = await browser.get("/signin/code", headers=headers, allow_redirects=False)
    found = _CODE_FORM_TOKEN.search(await page.text())
    if found is None:  # no pending sign-in any more: the sign-in form carries the same token
        found = _CODE_FORM_TOKEN.search(await (await browser.get("/signin")).text())
    request_headers = dict(headers or {})
    if origin is not None:
        request_headers["Origin"] = origin
    return await browser.post(
        "/signin/code",
        data={"csrf_token": found.group(1) if found else "", "code": code},
        headers=request_headers,
        allow_redirects=False,
    )
