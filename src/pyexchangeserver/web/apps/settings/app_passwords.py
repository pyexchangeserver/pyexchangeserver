"""Create and revoke app passwords after checking both factors again."""

from __future__ import annotations

from aiohttp import web
from sqlalchemy.orm import Session

from ....accesslog import access_record
from ....httpguard import SignInBlockedError, SignInRefusedError
from ....store import User, WebSession, WebTotp, app_passwords
from ...core.auth import MAX_PASSWORD, TWO_STEP_STYLES, SignIn, SignInBusyError
from ...core.dbwork import DbWork
from ...core.render import Page, redirect, render_page
from ...core.sessions import SessionInfo, session_of
from ...core.twostep import CodeVerdict, check_second_factor
from .app_password_views import (
    APP_PASSWORDS_PATH,
    PasswordInfo,
    issued_content,
    passwords_content,
)

TITLE = "App passwords - Webmail"
FAILED = "The password or the code is not right."


class InvalidChangeError(ValueError):
    """Displayable error. Roll back the use of the code if the requested change was invalid."""


def _list(session: Session, user_id: int) -> list[PasswordInfo]:
    return [(r.id, r.label, r.created_at) for r in app_passwords.list_passwords(session, user_id)]


def _change(
    session: Session,
    info: SessionInfo,
    expected_hash: str,
    code: str,
    who: str,
    *,
    label: str,
    revoke_id: str | None,
) -> CodeVerdict | str:
    """Check the current account and spend the code in the same transaction as the change."""
    user = session.get(User, info.user_id)
    browser = session.get(WebSession, info.id_hash)
    if (
        user is None
        or not user.is_active
        or user.password_hash != expected_hash
        or browser is None
        or browser.user_id != info.user_id
        # check_second_factor by itself accepts users who have turned two-step off.
        or session.get(WebTotp, info.user_id) is None
    ):
        return CodeVerdict.WRONG
    verdict = check_second_factor(session, info.user_id, code, who)
    if verdict is not CodeVerdict.ACCEPTED:
        return verdict  # commit the failed attempt
    if revoke_id is not None:
        if not app_passwords.revoke(session, info.user_id, revoke_id):
            raise InvalidChangeError("Choose one of your app passwords to revoke.")
        return verdict
    try:
        return app_passwords.issue(session, user, label)
    except ValueError as error:
        raise InvalidChangeError(str(error)) from error


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


class AppPasswordSettings:
    def __init__(self, dbwork: DbWork, signin: SignIn) -> None:
        self.dbwork = dbwork
        self.signin = signin

    async def get_page(self, request: web.Request, *, error: str | None = None) -> web.Response:
        info = session_of(request)
        if not info.two_step:
            raise web.HTTPForbidden
        rows = await self.dbwork.read(_list, info.user_id, key=info.id_hash)
        content = passwords_content(rows, csrf_token=info.csrf_token, error=error)
        page = Page(title=TITLE, content=content, styles=TWO_STEP_STYLES)
        return render_page(request, page, status=422 if error else 200)

    async def post_revoke(self, request: web.Request) -> web.Response:
        return await self.post_change(request, revoke=True)

    async def post_change(self, request: web.Request, *, revoke: bool = False) -> web.Response:
        info = session_of(request)
        if not info.two_step:
            raise web.HTTPForbidden
        form = await request.post()
        password = _text(form.get("password"))[: MAX_PASSWORD + 1]
        record = access_record(request)
        try:
            async with self.signin.guarded_check(request, record, info.address, password):
                candidate = await self.signin.check_credentials(info.address, password)
                if candidate.user_id != info.user_id:
                    raise SignInRefusedError("not this session's account")
        except (SignInBlockedError, SignInBusyError, SignInRefusedError):
            return await self.get_page(request, error=FAILED)
        who = f"{info.address} from {record.ip or request.remote or 'an unknown address'}"
        try:
            result = await self.dbwork.write(
                _change,
                info,
                candidate.password_hash,
                _text(form.get("code")),
                who,
                label=_text(form.get("label")),
                revoke_id=_text(form.get("password_id")) if revoke else None,
                key=info.id_hash,
            )
        except InvalidChangeError as error:
            return await self.get_page(request, error=str(error))
        if result is CodeVerdict.LOCKED:
            return await self.get_page(request, error="Too many wrong codes. Try again later.")
        if result is CodeVerdict.WRONG:
            return await self.get_page(request, error=FAILED)
        self.signin.guard.record_credentials_success(request, record, info.address)
        if result is CodeVerdict.ACCEPTED:
            return redirect(request, APP_PASSWORDS_PATH)
        page = Page(title=TITLE, content=issued_content(result), styles=TWO_STEP_STYLES)
        return render_page(request, page)

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get(APP_PASSWORDS_PATH, self.get_page),
            web.post(APP_PASSWORDS_PATH, self.post_change),
            web.post(f"{APP_PASSWORDS_PATH}/revoke", self.post_revoke),
        ]
