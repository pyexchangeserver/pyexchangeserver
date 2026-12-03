"""``/settings/password``: change your own password.

The current password is checked through :meth:`SignIn.guarded_check` and ``check_credentials`` (the
shared limiter and the one-at-a-time turns apply), the new one by the password policy
(:mod:`adminops.passwords`). One write transaction then sets the hash and:

* keeps THIS session (its ``pw_fp`` moves to the new hash) and ends the account's every other web
  session and pending sign-in;
* ends this session's admin elevation, if it had one: a password change ends the elevation;
* leaves the phone and the Mac to find out at their next request (the verified-credential caches
  hold an entry only for the stored hash it was made against).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from aiohttp import web
from sqlalchemy import delete, update
from sqlalchemy.orm import Session

from ....accesslog import access_record
from ....adminops import passwords
from ....httpguard import SignInBlockedError, SignInRefusedError
from ....security import hash_password
from ....store.models import User, WebPending, WebSession
from ...core.auth import MAX_PASSWORD, SignIn, SignInBusyError
from ...core.dbwork import DbWork
from ...core.render import Page, render_page
from ...core.sessions import password_fingerprint, session_of
from .password_views import (
    CURRENT_WRONG_MESSAGE,
    MISMATCH_MESSAGE,
    changed_content,
    password_content,
)

logger = logging.getLogger(__name__)

PASSWORD_PATH = "/settings/password"
TITLE = "Change password - Webmail"


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def change_password(
    session: Session, *, user_id: int, id_hash: str, expected_hash: str, new_hash: str
) -> bool:
    """Set the new hash if the account still has the password that was checked; False if not.

    The account's other web sessions and its pending sign-ins end; this session continues with the
    new fingerprint and without its admin elevation.
    """
    user = session.get(User, user_id)
    if user is None or not user.is_active or user.password_hash != expected_hash:
        return False
    row = session.get(WebSession, id_hash)
    if row is None or row.user_id != user_id:
        return False
    user.password_hash = new_hash
    session.flush()
    session.execute(
        delete(WebSession).where(WebSession.user_id == user_id, WebSession.id_hash != id_hash)
    )
    session.execute(delete(WebPending).where(WebPending.user_id == user_id))
    session.execute(
        update(WebSession)
        .where(WebSession.id_hash == id_hash)
        .values(
            pw_fp=password_fingerprint(new_hash),
            admin_until=None,
            admin_absolute_until=None,
            sudo_until=None,
        )
    )
    return True


class PasswordSettings:
    def __init__(self, dbwork: DbWork, signin: SignIn) -> None:
        self.dbwork = dbwork
        self.signin = signin

    def _page(
        self, request: web.Request, error: str | None = None, status: int = 200
    ) -> web.Response:
        info = session_of(request)
        content = password_content(csrf_token=info.csrf_token, error=error)
        return render_page(request, Page(title=TITLE, content=content), status=status)

    async def get_page(self, request: web.Request) -> web.Response:
        return self._page(request)

    async def post_change(self, request: web.Request) -> web.Response:
        info = session_of(request)
        form = await request.post()
        current = _text(form.get("current_password"))[: MAX_PASSWORD + 1]
        new = _text(form.get("new_password"))
        again = _text(form.get("confirm_password"))
        record = access_record(request)
        # The policy and the typing come first: they cost nothing and spend nothing in the limiter.
        found = passwords.problems(new, info.address, current=current)
        if new != again:
            found = [MISMATCH_MESSAGE, *found]
        if found:
            return self._page(request, " ".join(found), status=422)
        try:
            async with self.signin.guarded_check(request, record, info.address, current):
                candidate = await self.signin.check_credentials(info.address, current)
                if candidate.user_id != info.user_id:
                    raise SignInRefusedError("not this session's account")
        except SignInBlockedError:
            logger.warning("web password change refused: the client address is blocked")
            return self._page(request, CURRENT_WRONG_MESSAGE, status=422)
        except SignInBusyError:
            logger.warning("web password change refused: too many sign-ins from this address")
            return self._page(request, CURRENT_WRONG_MESSAGE, status=422)
        except SignInRefusedError:
            return self._page(request, CURRENT_WRONG_MESSAGE, status=422)
        new_hash = await self.dbwork.compute(hash_password, new, key=info.id_hash)
        changed = await self.dbwork.write(
            change_password,
            user_id=info.user_id,
            id_hash=info.id_hash,
            expected_hash=candidate.password_hash,
            new_hash=new_hash,
            key=info.id_hash,
        )
        if not changed:
            return self._page(request, CURRENT_WRONG_MESSAGE, status=422)
        self.signin.guard.record_credentials_success(request, record, info.address)
        logger.info(
            "web password changed for %s at %s",
            info.address,
            datetime.now(UTC).isoformat(timespec="seconds"),
        )
        return render_page(request, Page(title=TITLE, content=changed_content()))

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get(PASSWORD_PATH, self.get_page),
            web.post(PASSWORD_PATH, self.post_change),
        ]
