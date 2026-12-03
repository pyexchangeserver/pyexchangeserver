"""``/admin/users/{id}/sharing``: delegates and folder permissions.

The logic is :mod:`adminops.sharing`, which the CLI uses too. The form takes a picker of real
accounts (the id of one), never a free address; every change is ``@sensitive``."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aiohttp import web
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ....adminops import accounts, notices, sharing
from ....adminops.audit import Actor
from ....store import DelegateGrant, Mailbox, User
from ...core.render import redirect
from ..context import AppContext
from . import user_sharing_views as views
from .gate import admin_state, sensitive
from .pages import admin_page
from .ui import notice_for
from .users import actor_of, text, user_id_of
from .users_model import REFUSALS, Outcome
from .users_views import USERS_PATH, user_path

MISSING = "That account does not exist."
#: An admin cannot give itself a way into another account's mailbox from the panel.
SELF_GRANT = "You cannot give yourself access to another account's mailbox here."


def _flags(form: Mapping[str, Any]) -> dict[str, bool]:
    return {name: name in form for name, _ in views.FLAGS}


def _grantee(session: Session, raw: str) -> User | None:
    if not (raw.isascii() and raw.isdigit() and len(raw) < 12):
        return None
    return session.get(User, int(raw))


def save_delegate(
    session: Session, user_id: int, raw: str, flags: dict[str, bool], *, actor: Actor
) -> Outcome:
    grantor = session.get(User, user_id)
    grantee = _grantee(session, raw)
    if grantor is None:
        return Outcome(False, MISSING)
    if grantee is None:
        return Outcome(False, "Choose an account from the list.")
    if grantee.id == actor.id:
        return Outcome(False, SELF_GRANT)
    # The panel never offers "impersonate" (the command line does): a grant that has it keeps it.
    kept = session.scalar(
        select(DelegateGrant.can_impersonate)
        .join(Mailbox, Mailbox.id == DelegateGrant.grantor_mailbox_id)
        .where(Mailbox.owner_user_id == grantor.id, DelegateGrant.grantee_user_id == grantee.id)
    )
    try:
        sharing.add_delegate(
            session,
            grantor,
            grantee,
            view_private_items=flags["view_private"],
            receive_copies=flags["receive_copies"],
            can_send_on_behalf=flags["send_on_behalf"],
            can_impersonate=bool(kept),
            strict=True,
            actor=actor,
        )
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    notices.access_granted(
        session,
        grantor,
        f"{grantee.primary_address} is a delegate" + _flag_words(flags) + ".",
        actor_address=actor.address,
        ip=actor.ip,
    )
    return Outcome(True, user_id=user_id)


def _flag_words(flags: dict[str, bool]) -> str:
    names = {
        "send_on_behalf": "can send as you",
        "view_private": "can see your private items",
        "receive_copies": "gets copies of your meeting messages",
    }
    on = [words for key, words in names.items() if flags.get(key)]
    return " (" + ", ".join(on) + ")" if on else ""


def remove_delegate(session: Session, user_id: int, raw: str, *, actor: Actor) -> Outcome:
    grantor = session.get(User, user_id)
    grantee = _grantee(session, raw)
    if grantor is None:
        return Outcome(False, MISSING)
    if grantee is None or not sharing.drop_delegate(session, grantor, grantee, actor=actor):
        return Outcome(False, "That account is not a delegate (it may already be removed).")
    return Outcome(True, user_id=user_id)


def set_permission(
    session: Session, user_id: int, folder: str, grantee: str, role: str, *, actor: Actor
) -> Outcome:
    user = session.get(User, user_id)
    if user is None:
        return Outcome(False, MISSING)
    named = session.scalar(select(User).where(func.lower(User.primary_address) == grantee.lower()))
    if named is not None and named.id == actor.id:
        return Outcome(False, SELF_GRANT)
    try:
        rights = sharing.set_permission(
            session, user, folder, grantee, role, strict=True, actor=actor
        )
    except REFUSALS as error:
        session.rollback()
        return Outcome(False, str(error))
    notices.access_granted(
        session,
        user,
        f"{grantee} now has the role {rights} on the folder {folder}.",
        actor_address=actor.address,
        ip=actor.ip,
    )
    return Outcome(True, user_id=user_id)


class SharingPanel:
    def __init__(self, context: AppContext) -> None:
        self.dbwork = context.dbwork

    async def _page(
        self, request: web.Request, user_id: int, *, error: str | None = None, status: int = 200
    ) -> web.StreamResponse:
        state = admin_state(request)

        def read(session: Session):  # noqa: ANN202
            user = session.get(User, user_id)
            detail = accounts.user_detail(session, user_id)
            if user is None or detail is None or user.mailbox is None:
                return None
            return (
                detail,
                sharing.delegates_of(session, user),
                sharing.candidates(session, user_id),
                sharing.permission_rows(session, user),
                [role.value for role, _ in sharing.folders_of(session, user)],
                sharing.candidates(session, user_id, skip_delegates=False),
            )

        found = await self.dbwork.read(read, key="admin-users")
        if found is None:
            raise web.HTTPNotFound
        detail, delegates, candidates, permissions, folders, people = found
        content = views.sharing_content(
            detail=detail,
            delegates=delegates,
            candidates=candidates,
            permissions=permissions,
            folders=folders,
            people=people,
            roles=sharing.ROLES,
            csrf_token=state.info.csrf_token,
            notice=notice_for(request.query.get("notice", "")),
            error=error,
        )
        return admin_page(request, "users", content, title="Sharing", status=status)

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        return await self._page(request, user_id_of(request))

    async def _finish(
        self, request: web.Request, user_id: int, outcome: Outcome, notice: str
    ) -> web.StreamResponse:
        if not outcome.ok:
            return await self._page(request, user_id, error=outcome.message, status=422)
        return redirect(request, f"{user_path(user_id, '/sharing')}?notice={notice}")

    async def post_delegate(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        form = await request.post()
        raw, flags = text(form, "grantee", 16), _flags(form)
        outcome = await self.dbwork.write(
            lambda s: save_delegate(s, user_id, raw, flags, actor=actor_of(state)),
            key="admin-users",
        )
        return await self._finish(request, user_id, outcome, "delegate-saved")

    async def post_delegate_remove(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        form = await request.post()
        raw = text(form, "grantee", 16)
        outcome = await self.dbwork.write(
            lambda s: remove_delegate(s, user_id, raw, actor=actor_of(state)), key="admin-users"
        )
        return await self._finish(request, user_id, outcome, "delegate-removed")

    async def post_permission(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        user_id = user_id_of(request)
        form = await request.post()
        folder, grantee, role = (text(form, n, 400) for n in ("folder", "grantee", "role"))
        outcome = await self.dbwork.write(
            lambda s: set_permission(s, user_id, folder, grantee, role, actor=actor_of(state)),
            key="admin-users",
        )
        return await self._finish(request, user_id, outcome, "permission-set")

    def routes(self) -> list[web.RouteDef]:
        base = f"{USERS_PATH}/{{user_id}}/sharing"
        return [
            web.get(base, self.get_page),
            web.post(f"{base}/delegates", sensitive(self.post_delegate)),
            web.post(f"{base}/delegates/remove", sensitive(self.post_delegate_remove)),
            web.post(f"{base}/permissions", sensitive(self.post_permission)),
        ]
