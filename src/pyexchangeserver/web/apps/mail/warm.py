"""The mail app's part of the keep-warm task (``core/warm.py``): what ``GET /mail`` reads.

The same functions the handler calls, so the code, the SQLite pages and the page cache they use stay
resident: the Inbox lookup, ``load_folder`` for the page (sidebar and first list page, one read) and
the page's markup. The result is thrown away. Nothing here writes or notifies.
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from ....smtp.submission import resolve_authserv_id
from ...core.dbwork import DbWork
from ...core.render import full_document, render_to_string
from ...core.sessions import SessionInfo
from ...core.warm import KEY, Warmer
from ..context import AppContext
from . import model
from .model import PAGE_SIZE
from .routes import FolderData, list_view_of, load_folder
from .views import mail_page


def read_inbox_page(
    session: Session, mailbox_id: int, user_id: int, authserv_id: str | None
) -> FolderData | None:
    """``/mail``'s reads: the Inbox folder, then its page, in one read."""
    fid = model.inbox_fid(session, mailbox_id)
    if fid is None:
        return None
    return load_folder(
        session,
        mailbox_id,
        user_id,
        str(fid),
        None,
        want="page",
        limit=PAGE_SIZE,
        authserv_id=authserv_id,
    )


def render_inbox_page(info: SessionInfo, data: FolderData) -> str:
    """``/mail``'s markup for the session's user, as a string."""
    assert data.sidebar is not None
    view = list_view_of(
        data,
        None,
        None,
        zone=info.prefs.zone,
        clock=info.prefs.clock,
        csrf_token=info.csrf_token,
    )
    page = mail_page(view, data.sidebar, None, "Mail")
    return render_to_string(
        full_document(
            page,
            csrf_token=info.csrf_token,
            username=info.address,
            is_admin=info.is_admin,
            timezone=info.prefs.timezone,
        )
    )


def inbox_warmer(dbwork: DbWork, authserv_id: str | None) -> Warmer:
    async def warm(info: SessionInfo) -> None:
        assert info.mailbox_id is not None
        data = await dbwork.read(
            read_inbox_page, info.mailbox_id, info.user_id, authserv_id, key=KEY
        )
        if data is not None:
            await dbwork.compute(render_inbox_page, info, data, key=KEY)

    return warm


def warmers(context: AppContext) -> list[Warmer]:
    """The mail app's warmers (``apps.WARMER_BUILDERS``)."""
    authserv_id = (
        resolve_authserv_id(context.config) if context.config.inbound_auth_enabled else None
    )
    return [inbox_warmer(context.dbwork, authserv_id)]
