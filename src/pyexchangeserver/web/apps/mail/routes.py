"""Mail: the aiohttp handlers.

``routes(context)`` is called once, by ``web/apps/__init__.py``'s fixed list; add the app's routes
here and nowhere else.

========================================  =====================================================
``GET  /mail``                            the Inbox
``GET  /mail/folder/{ref}``               the page: ``ref`` is a folder id or ``flagged``;
                                          ``?q=&field=&scope=`` is a search in it
``GET  /mail/folder/{ref}/message/{mid}`` the same page with a message open
``GET  /mail/pane/sidebar``               the live sidebar pane
``GET  /mail/pane/list``                  the live list pane (``?limit=`` rows a refresh keeps)
``GET  /mail/pane/more``                  the next page of rows (``?after=<cursor>``)
``GET  /mail/message/{mid}``              the reader (an htmx fragment); ``row=message``: opened
                                          from a list of single messages, not of conversations
``GET  /mail/message/{mid}/body``         the cleaned body, its own CSP, for the sandboxed frame
``GET  /mail/message/{mid}/attachment/{n}``  a download, or ``?inline=1`` an image preview
``GET  /mail/part/{token}``               a ``cid:`` image, authorised by its signed token only
``POST /mail/message/{mid}/read``         mark read / unread (``read=1|0``, ``conversation=1``)
``POST /mail/message/{mid}/remote``       always show remote images from this sender
``POST /mail/prefs/threads``              the "Organize by conversation" switch
========================================  =====================================================

A GET never changes anything: marking a message read is its own POST, fired by
``mail.js`` after the message is shown.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from aiohttp import web
from htpy import Node
from sqlalchemy import select
from sqlalchemy.orm import Session

from ....smtp.submission import resolve_authserv_id
from ....store import Item, Recipient, RecipientType, current_watermark
from ...core.dbwork import DbWork
from ...core.panes import folder_changed_since, mailbox_changed_since, since_of
from ...core.render import (
    html_response,
    is_htmx,
    is_relative_location,
    redirect,
    render_page,
    wants_fragment,
)
from ...core.sessions import request_prefs, request_zone, session_of
from ..context import AppContext
from . import model
from .actions_routes import MailActions
from .compose_routes import ComposeRoutes
from .model import (
    INLINE_IMAGE_TYPES,
    MAX_LIST_ROWS,
    PAGE_SIZE,
    SEARCH_FIELDS,
    BodyData,
    ListScope,
    MailPrefs,
    MessageDetail,
    SearchSpec,
    Sidebar,
    base_type,
    clean_name,
)
from .parts import PartSigner
from .rules_routes import MailRules
from .sanitize import body_document, clean_html, plain_to_html
from .scheduled import ScheduledRoutes
from .sender_auth import authenticated_for
from .settings_routes import MailSettings
from .views import (
    ActionContext,
    ListView,
    action_context,
    folder_url,
    list_pane,
    mail_page,
    more_rows,
    reader_content,
    sidebar_pane,
)

MAX_ID_DIGITS = 18

#: A stored type with one of these words in it is markup, script, SVG or XSLT: a download is never
#: sent under it (see also :data:`_SCRIPT_AND_STYLE_TYPES`).
_UNSAFE_TYPE_WORDS = ("html", "xml", "javascript", "ecmascript", "svg", "xsl")

BODY_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src {images}; font-src 'none'; "
    "form-action 'none'; frame-ancestors 'self'; "
    "sandbox allow-popups allow-popups-to-escape-sandbox"
)
PART_CSP = "default-src 'none'"
ATTACHMENT_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


def _id(text: str) -> int | None:
    if not text.isascii() or not text.isdigit() or len(text) > MAX_ID_DIGITS:
        return None
    return int(text)


def parse_search(request: web.Request) -> SearchSpec | None:
    term = request.query.get("q", "").strip()[:200]
    if not term:
        return None
    field = request.query.get("field", "all")
    return SearchSpec(
        term,
        field if field in SEARCH_FIELDS else "all",
        request.query.get("scope") == "all",
    )


# --------------------------------------------------------------------------------------------
# Store reads (each runs in ONE read-only snapshot, watermark included)
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReaderData:
    messages: tuple[MessageDetail, ...]
    opened_mid: int
    prefs: MailPrefs


@dataclass(frozen=True, slots=True)
class FolderData:
    scope: ListScope
    prefs: MailPrefs
    watermark: int
    sidebar: Sidebar | None = None
    page: model.MessagePage | None = None
    reader: ReaderData | None = None
    #: A live refresh that has nothing new for this pane.
    unchanged: bool = False


#: How much of a folded message's HTML is read to see whether it has remote images (the opened
#: message is cleaned whole; the others only need their bar, and a conversation can be 50 of them).
REMOTE_SCAN_CHARS = 200_000
_REMOTE_IMAGE = re.compile(r"<img\b[^<>]{0,2000}?\bsrc\s*=\s*[\"']?\s*(?:https?:|&)", re.IGNORECASE)


def remote_allowed(
    session: Session,
    mailbox_id: int,
    prefs: MailPrefs,
    senders: dict[int, str],
    authserv_id: str | None,
) -> set[int]:
    """Which of the messages ``{mid: sender address}`` the user has allowed remote content for, for
    good: all of them with "load remote content in every message"; otherwise those from a sender
    they said "always" for AND that our own stamped ``Authentication-Results`` shows really came
    from that sender's domain. A From line is anyone's to write; the allowance is not for them."""
    if prefs.remote_all:
        return set(senders)
    candidates = [mid for mid, address in senders.items() if prefs.allows_sender(address)]
    if not candidates or authserv_id is None:
        return set()
    heads = model.mime_heads(session, mailbox_id, candidates)
    return {
        mid
        for mid in candidates
        if authenticated_for(heads.get(mid, b""), senders[mid], authserv_id)
    }


def _with_body_facts(
    session: Session,
    mailbox_id: int,
    details: list[MessageDetail],
    opened_mid: int,
    prefs: MailPrefs,
    authserv_id: str | None,
) -> list[MessageDetail]:
    """What the reader needs to know about the HTML bodies without showing them: whether remote
    images were left out (the bar), and which ``cid:`` images the body shows (so the others are
    listed as files). The opened message is cleaned once, whole; a folded one of a conversation is
    only scanned for a remote image in its first :data:`REMOTE_SCAN_CHARS` characters, and its
    inline images are all taken as shown: opening a message must not clean 50 bodies."""
    html = [d for d in details if d.body_type == model.BODY_HTML]
    allowed = remote_allowed(
        session,
        mailbox_id,
        prefs,
        {d.mid: d.sender.address if d.sender else "" for d in html},
        authserv_id,
    )
    opened = [
        d.mid
        for d in html
        if d.mid == opened_mid and (d.mid not in allowed or d.has_inline_candidates)
    ]
    folded = [d.mid for d in html if d.mid != opened_mid and d.mid not in allowed]
    bodies = {
        mid: body
        for mid, (body, _type) in {
            **model.bodies_of(session, mailbox_id, opened),
            **model.bodies_of(session, mailbox_id, folded, chars=REMOTE_SCAN_CHARS),
        }.items()
    }
    result = []
    for detail in details:
        body = bodies.get(detail.mid)
        if body:
            if detail.mid == opened_mid:
                cleaned = clean_html(body, allow_remote=False, simplify=False)
                blocked = 0 if detail.mid in allowed else cleaned.blocked_remote
                detail = replace(detail, remote_blocked=blocked, referenced_cids=cleaned.cids)
            else:
                detail = replace(detail, remote_blocked=1 if _REMOTE_IMAGE.search(body) else 0)
        result.append(detail)
    return result


def load_reader(
    session: Session,
    mailbox_id: int,
    user_id: int,
    mid: int,
    prefs: MailPrefs,
    authserv_id: str | None = None,
) -> ReaderData | None:
    if prefs.threads:
        messages = model.conversation_details(session, mailbox_id, user_id, mid)
    else:
        single = model.message_detail(session, mailbox_id, user_id, mid)
        messages = None if single is None else [single]
    if messages is None:
        return None
    facts = _with_body_facts(session, mailbox_id, messages, mid, prefs, authserv_id)
    return ReaderData(tuple(facts), mid, prefs)


def load_reader_page(
    session: Session, mailbox_id: int, user_id: int, mid: int, authserv_id: str | None = None
) -> tuple[ReaderData, int] | None:
    prefs = model.mail_prefs(session, user_id)
    reader = load_reader(session, mailbox_id, user_id, mid, prefs, authserv_id)
    if reader is None:
        return None
    opened = next(m for m in reader.messages if m.mid == mid)
    return reader, opened.folder_fid


def _unchanged(
    session: Session,
    mailbox_id: int,
    scope: ListScope,
    prefs: MailPrefs,
    search: SearchSpec | None,
    since: int,
) -> bool:
    """Whether a pane rendered at watermark ``since`` has nothing new. A flat folder list depends
    on its folder alone; threads (counts from other folders), Flagged and a search across all mail
    depend on the whole mailbox."""
    if scope.kind == "folder" and not prefs.threads and not (search and search.everywhere):
        assert scope.fid is not None
        return not folder_changed_since(session, mailbox_id, [scope.fid], since)
    return not mailbox_changed_since(session, mailbox_id, since)


def list_view_of(
    data: FolderData,
    search: SearchSpec | None,
    open_mid: int | None,
    *,
    zone: ZoneInfo,
    clock: str,
    csrf_token: str,
) -> ListView:
    """What the list pane and the page draw from ``data`` (also the keep-warm task's)."""
    assert data.page is not None
    return ListView(
        scope=data.scope,
        search=search,
        page=data.page,
        watermark=data.watermark,
        threaded=data.prefs.threads,
        grouped=model.is_grouped(data.scope, search, data.prefs.threads),
        zone=zone,
        clock=clock,
        now=datetime.now(UTC),
        csrf_token=csrf_token,
        open_mid=open_mid,
    )


def load_folder(
    session: Session,
    mailbox_id: int,
    user_id: int,
    ref: str,
    search: SearchSpec | None,
    *,
    want: str,
    open_mid: int | None = None,
    after: str | None = None,
    limit: int = PAGE_SIZE,
    since: int | None = None,
    authserv_id: str | None = None,
) -> FolderData | None:
    """``want`` is ``page`` (sidebar + list + reader), ``list`` (the live list pane), ``more`` (a
    later page) or ``sidebar``. ``None`` means 404."""
    scope = model.folder_scope(session, mailbox_id, ref)
    if scope is None:
        return None
    watermark = current_watermark(session, mailbox_id)
    prefs = model.mail_prefs(session, user_id)
    if since is not None:
        if want == "sidebar":
            changed = mailbox_changed_since(session, mailbox_id, since)
        else:
            changed = not _unchanged(session, mailbox_id, scope, prefs, search, since)
        if not changed:
            return FolderData(scope, prefs, watermark, unchanged=True)
    sidebar = model.sidebar(session, mailbox_id, watermark) if want in ("page", "sidebar") else None
    page = None
    if want in ("page", "list", "more"):
        page = model.list_messages(
            session,
            mailbox_id,
            scope,
            after=model.parse_cursor(after),
            limit=limit,
            threaded=prefs.threads,
            search=search,
        )
    reader = None
    if open_mid is not None and want == "page":
        reader = load_reader(session, mailbox_id, user_id, open_mid, prefs, authserv_id)
        if reader is None:
            return None
    return FolderData(scope, prefs, watermark, sidebar, page, reader)


def load_body(
    session: Session, mailbox_id: int, user_id: int, mid: int, authserv_id: str | None = None
) -> tuple[BodyData, bool] | None:
    data = model.message_body(session, mailbox_id, user_id, mid)
    if data is None:
        return None
    prefs = model.mail_prefs(session, user_id)
    allowed = remote_allowed(session, mailbox_id, prefs, {mid: data.sender_address}, authserv_id)
    return data, mid in allowed


def remember_sender(
    session: Session, mailbox_id: int, user_id: int, mid: int, authserv_id: str | None = None
) -> tuple[str, bool] | None:
    """Store "always show remote images from this sender"; ``(the address, whether this very
    message is shown to be from them)``, or ``None`` (404). The allowance is kept either way (it is
    for the sender's genuine mail), but a message that is not vouched for stays blocked."""
    address = session.scalar(
        select(Recipient.email_address)
        .join(Item, Item.id == Recipient.item_id)
        .where(
            Item.mailbox_id == mailbox_id,
            Item.mid == mid,
            Recipient.recipient_type == RecipientType.ORIG,
        )
    )
    if not address:
        return None
    model.allow_remote_for(session, user_id, address)
    head = model.mime_heads(session, mailbox_id, [mid]).get(mid, b"")
    return address, authenticated_for(head, address, authserv_id)


# --------------------------------------------------------------------------------------------
# Body rendering
# --------------------------------------------------------------------------------------------


def _content_id_map(data: BodyData) -> dict[str, int]:
    """Lower-case Content-ID -> attachment number, for the parts an image may come from."""
    return {
        (att.content_id or "").strip().strip("<>").lower(): att.number
        for att in data.attachments
        if att.content_id and att.content_type.lower() in INLINE_IMAGE_TYPES
    }


def render_body(data: BodyData, *, allow_remote: bool, mailbox_id: int, signer: PartSigner) -> str:
    """The whole document for the body URL."""
    text = data.body or ""
    if data.body_type == 2:
        parts = _content_id_map(data)

        def cid_url(cid: str) -> str | None:
            number = parts.get(cid)
            if number is None:
                return None
            return f"/mail/part/{signer.sign(mailbox_id, data.mid, number)}"

        fragment = clean_html(text, allow_remote=allow_remote, cid_url=cid_url).html
    else:
        fragment = plain_to_html(text)
    return body_document(fragment)


#: A ``type/subtype`` of RFC 6838's restricted names: nothing a header line or a proxy would
#: choke on (a DEL or other control character in a stored type made aiohttp drop the connection).
_MEDIA_TYPE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,126}/[a-z0-9][a-z0-9!#$&^_.+-]{0,126}")

#: The "JavaScript MIME type" essences of the WHATWG MIME Sniffing Standard (MIME type groups) and
#: ``text/css``: with ``nosniff`` the only types a browser loads as a script, a worker or a
#: stylesheet. The words in :data:`_UNSAFE_TYPE_WORDS` miss ``text/jscript``, ``text/livescript``
#: and ``text/css``.
_SCRIPT_AND_STYLE_TYPES = frozenset(
    {
        "application/ecmascript",
        "application/javascript",
        "application/x-ecmascript",
        "application/x-javascript",
        "text/css",
        "text/ecmascript",
        "text/javascript",
        "text/javascript1.0",
        "text/javascript1.1",
        "text/javascript1.2",
        "text/javascript1.3",
        "text/javascript1.4",
        "text/javascript1.5",
        "text/jscript",
        "text/livescript",
        "text/x-ecmascript",
        "text/x-javascript",
    }
)


#: The types a download is served as when it was stored as one (an ALLOWLIST: a type a browser API
#: keys on -- ``application/wasm``, ``text/event-stream``, ``application/json`` -- or one nobody
#: thought of goes out as ``application/octet-stream``; the saved file name comes from
#: ``Content-Disposition`` either way). Documents, archives, calendars and contacts by name, and the
#: media families by prefix, the words of :data:`_UNSAFE_TYPE_WORDS` excepted.
_DOWNLOAD_TYPES = frozenset(
    {
        "application/pdf",
        "application/rtf",
        "application/zip",
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/x-7z-compressed",
        "application/x-rar-compressed",
        "application/vnd.rar",
        "application/msword",
        "application/epub+zip",
        "application/postscript",
        "application/pkcs7-signature",
        "application/pkcs7-mime",
        "application/x-pkcs7-signature",
        "application/pgp-signature",
        "application/pgp-encrypted",
        "application/ics",
        "application/vcard",
        "text/plain",
        "text/csv",
        "text/rtf",
        "text/calendar",
        "text/vcard",
        "text/x-vcard",
        "text/markdown",
        "message/rfc822",
    }
)
_DOWNLOAD_PREFIXES = (
    "image/",
    "audio/",
    "video/",
    "application/vnd.ms-",
    "application/vnd.openxmlformats-officedocument.",
    "application/vnd.oasis.opendocument.",
    "application/vnd.apple.",
    "application/x-iwork-",
)


def _safe_download_type(stored: str) -> str:
    base = base_type(stored)
    if (
        not _MEDIA_TYPE.fullmatch(base)
        or base in _SCRIPT_AND_STYLE_TYPES
        or any(word in base for word in _UNSAFE_TYPE_WORDS)
    ):
        return "application/octet-stream"
    if base in _DOWNLOAD_TYPES or base.startswith(_DOWNLOAD_PREFIXES):
        return base
    return "application/octet-stream"


#: The longest file name sent in a Content-Disposition (characters), and the most its
#: percent-encoded form may take (nginx reads response headers into 4 KB by default).
MAX_NAME_CHARS = 255
MAX_ENCODED_NAME = 1200


def content_disposition(kind: str, name: str) -> str:
    """RFC 6266: an ASCII fallback and the UTF-8 name, control characters and quotes removed, the
    characters that reorder text removed, the name cut to a length a header can carry (its
    extension kept)."""
    clean = "".join(
        ch for ch in clean_name(name) if ch >= " " and ch != "\x7f" and ch not in '"\\/'
    )
    clean = _shortened(clean.strip()) or "attachment"
    fallback = clean.encode("ascii", "replace").decode("ascii").replace("?", "_")
    return f"{kind}; filename=\"{fallback}\"; filename*=UTF-8''{quote(clean, safe='')}"


def _shortened(name: str) -> str:
    """``name`` cut until it is at most :data:`MAX_NAME_CHARS` characters and its percent-encoded
    form at most :data:`MAX_ENCODED_NAME`, keeping the extension (the part a person and the
    operating system read the kind of file from)."""
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem or len(extension) > 16:
        stem, extension = name, ""
    else:
        extension = "." + extension
    stem = stem[: MAX_NAME_CHARS - len(extension)]
    while stem and len(quote(stem + extension, safe="")) > MAX_ENCODED_NAME:
        stem = stem[: len(stem) * 3 // 4]
    return stem + extension


# --------------------------------------------------------------------------------------------
# Handlers
# --------------------------------------------------------------------------------------------


class MailRoutes:
    def __init__(self, context: AppContext, signer: PartSigner | None = None) -> None:
        self.context = context
        self.dbwork: DbWork = context.dbwork
        self.signer = signer or PartSigner()
        #: Our name in the ``Authentication-Results`` header the inbound pipeline stamps; ``None``
        #: when it stamps nothing, so no sender is ever shown to be who they say (sender_auth).
        self.authserv_id: str | None = (
            resolve_authserv_id(context.config) if context.config.inbound_auth_enabled else None
        )

    # -- helpers ---------------------------------------------------------------------------

    def _not_found(self) -> web.HTTPNotFound:
        return web.HTTPNotFound()

    def _list_view(
        self,
        request: web.Request,
        data: FolderData,
        search: SearchSpec | None,
        open_mid: int | None,
    ) -> ListView:
        info = session_of(request)
        return list_view_of(
            data,
            search,
            open_mid,
            zone=request_zone(request),
            clock=request_prefs(request).clock,
            csrf_token=info.csrf_token,
        )

    async def _page(
        self,
        request: web.Request,
        ref: str,
        open_mid: int | None,
        *,
        title: str | None = None,
        overlay: Node = None,
        beside: Node = None,
        status: int = 200,
    ) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        search = parse_search(request)
        limit = _limit(request)
        data = await self.dbwork.read(
            load_folder,
            info.mailbox_id,
            info.user_id,
            ref,
            search,
            want="page",
            open_mid=open_mid,
            limit=limit,
            authserv_id=self.authserv_id,
            key=info.id_hash,
        )
        if data is None or data.sidebar is None:
            raise self._not_found()
        view = self._list_view(request, data, search, open_mid)
        reader = None
        if data.reader is not None:
            reader = self._reader_node(request, data.reader, view)
            opened = next(m for m in data.reader.messages if m.mid == open_mid)
            title = opened.subject or "(No Subject)"
        page = mail_page(view, data.sidebar, reader, title, overlay, beside)
        return render_page(request, page, status=status)

    async def overlay_response(
        self,
        request: web.Request,
        node: Node,
        ref: str | None,
        *,
        stays: bool = False,
        status: int = 200,
    ) -> web.Response:
        """A dialog or panel over the page: htmx gets just the node (appended to ``<body>``); a
        plain request, and the browser's Back, get the page of folder ``ref`` (default the Inbox)
        with the node on it. One that ``stays`` when another folder is opened, or when the browser
        goes Back, is beside ``<main>``, not in it."""
        if wants_fragment(request):
            return html_response(node, status=status)
        info = session_of(request)
        assert info.mailbox_id is not None
        if not ref:
            fid = await self.dbwork.read(model.inbox_fid, info.mailbox_id, key=info.id_hash)
            if fid is None:
                raise self._not_found()
            ref = str(fid)
        overlay, beside = (None, node) if stays else (node, None)
        return await self._page(request, ref, None, overlay=overlay, beside=beside, status=status)

    def _reader_node(self, request: web.Request, reader: ReaderData, view: ListView):  # noqa: ANN202
        return reader_content(
            list(reader.messages),
            reader.opened_mid,
            prefs=reader.prefs,
            zone=view.zone,
            clock=view.clock,
            close_url=folder_url(view.scope, view.search),
            ctx=action_context(view),
        )

    # -- pages -----------------------------------------------------------------------------

    async def get_mail(self, request: web.Request) -> web.Response:
        """``/mail`` is the Inbox (the same page as its folder URL, no redirect)."""
        info = session_of(request)
        assert info.mailbox_id is not None
        fid = await self.dbwork.read(model.inbox_fid, info.mailbox_id, key=info.id_hash)
        if fid is None:
            raise self._not_found()
        return await self._page(request, str(fid), None, title="Mail")

    async def get_folder(self, request: web.Request) -> web.Response:
        return await self._page(request, request.match_info["ref"], None)

    async def get_folder_message(self, request: web.Request) -> web.Response:
        mid = _id(request.match_info["mid"])
        if mid is None:
            raise self._not_found()
        return await self._page(request, request.match_info["ref"], mid)

    # -- panes -----------------------------------------------------------------------------

    async def _pane(self, request: web.Request, want: str) -> FolderData | web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        search = parse_search(request)
        data = await self.dbwork.read(
            load_folder,
            info.mailbox_id,
            info.user_id,
            request.query.get("folder", ""),
            search,
            want=want,
            after=request.query.get("after"),
            limit=_limit(request),
            since=since_of(request),
            key=info.id_hash,
        )
        if data is None:
            raise self._not_found()
        if data.unchanged:
            return web.Response(status=204)
        return data

    async def get_sidebar(self, request: web.Request) -> web.Response:
        data = await self._pane(request, "sidebar")
        if isinstance(data, web.Response):
            return data
        assert data.sidebar is not None
        return html_response(sidebar_pane(data.sidebar, data.scope, parse_search(request)))

    async def get_list(self, request: web.Request) -> web.Response:
        data = await self._pane(request, "list")
        if isinstance(data, web.Response):
            return data
        open_mid = _id(request.query.get("open", ""))
        search = parse_search(request)
        return html_response(list_pane(self._list_view(request, data, search, open_mid)))

    async def get_more(self, request: web.Request) -> web.Response:
        data = await self._pane(request, "more")
        if isinstance(data, web.Response):
            return data
        search = parse_search(request)
        return html_response(more_rows(self._list_view(request, data, search, None)))

    # -- the reader ------------------------------------------------------------------------

    async def get_message(self, request: web.Request) -> web.Response:
        mid = _id(request.match_info["mid"])
        info = session_of(request)
        assert info.mailbox_id is not None
        if mid is None:
            raise self._not_found()
        found = await self.dbwork.read(
            load_reader_page,
            info.mailbox_id,
            info.user_id,
            mid,
            self.authserv_id,
            key=info.id_hash,
        )
        if found is None:
            raise self._not_found()
        reader, folder_fid = found
        if not is_htmx(request):  # someone opened the fragment URL itself: show the page
            return redirect(request, f"/mail/folder/{folder_fid}/message/{mid}")
        scope = ListScope("folder", fid=folder_fid)
        node = reader_content(
            list(reader.messages),
            mid,
            prefs=reader.prefs,
            zone=request_zone(request),
            clock=request_prefs(request).clock,
            close_url=folder_url(scope),
            ctx=ActionContext(
                session_of(request).csrf_token,
                str(folder_fid),
                # the buttons act on what the row stands for: opened from a list of single messages
                # it is that message, though the reader shows its conversation around it
                reader.prefs.threads and request.query.get("row") != "message",
            ),
        )
        return html_response(node)

    async def get_body(self, request: web.Request) -> web.Response:
        mid = _id(request.match_info["mid"])
        info = session_of(request)
        assert info.mailbox_id is not None
        if mid is None or not _framed_by_us(request):
            raise self._not_found()
        found = await self.dbwork.read(
            load_body, info.mailbox_id, info.user_id, mid, self.authserv_id, key=info.id_hash
        )
        if found is None:
            raise self._not_found()
        data, sender_allowed = found
        allow = sender_allowed or request.query.get("remote") == "1"
        document = await self.dbwork.compute(
            lambda: render_body(
                data, allow_remote=allow, mailbox_id=info.mailbox_id or 0, signer=self.signer
            ),
            key=info.id_hash,
        )
        response = web.Response(text=document, content_type="text/html")
        response.headers["Content-Security-Policy"] = BODY_CSP.format(
            images="'self' https:" if allow else "'self'"
        )
        response.headers["X-Frame-Options"] = "SAMEORIGIN"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "private, no-store"
        return response

    async def get_attachment(self, request: web.Request) -> web.Response:
        mid = _id(request.match_info["mid"])
        number = _id(request.match_info["number"])
        info = session_of(request)
        assert info.mailbox_id is not None
        if mid is None or number is None or _fetched_as_code(request):
            raise self._not_found()
        found = await self.dbwork.read(
            model.attachment_content, info.mailbox_id, mid, number, key=info.id_hash
        )
        if found is None:
            raise self._not_found()
        stored = base_type(found.content_type)
        inline = request.query.get("inline") == "1" and stored in INLINE_IMAGE_TYPES
        response = web.Response(
            body=found.content,
            content_type=stored if inline else _safe_download_type(found.content_type),
        )
        response.headers["Content-Disposition"] = content_disposition(
            "inline" if inline else "attachment", found.name
        )
        response.headers["Content-Security-Policy"] = ATTACHMENT_CSP
        response.headers["Cache-Control"] = "private, no-store"
        return response

    async def get_part(self, request: web.Request) -> web.Response:
        """A ``cid:`` image for the sandboxed body frame. No session: the token is the credential;
        anything wrong with it, or with the part, is the same empty ``404``."""
        gone = web.Response(status=404, headers={"Cache-Control": "private, no-store"})
        part = self.signer.verify(request.match_info["token"])
        if part is None:
            return gone
        found = await self.dbwork.read(
            model.attachment_content, part.mailbox_id, part.mid, part.number, key=("part", part.mid)
        )
        stored = base_type(found.content_type) if found else ""
        if found is None or stored not in INLINE_IMAGE_TYPES:
            return gone
        response = web.Response(body=found.content, content_type=stored)
        response.headers["Content-Disposition"] = "inline"
        response.headers["Content-Security-Policy"] = PART_CSP
        response.headers["Cache-Control"] = "private, no-store"
        return response

    # -- writes ----------------------------------------------------------------------------

    async def post_read(self, request: web.Request) -> web.Response:
        mid = _id(request.match_info["mid"])
        info = session_of(request)
        assert info.mailbox_id is not None
        if mid is None:
            raise self._not_found()
        form = await request.post()
        changed = await self.dbwork.write(
            model.set_read,
            info.mailbox_id,
            mid,
            form.get("read", "1") != "0",
            conversation=form.get("conversation") == "1",
            key=info.id_hash,
        )
        if changed is None:
            raise self._not_found()
        return web.Response(status=204)

    async def post_remote(self, request: web.Request) -> web.Response:
        mid = _id(request.match_info["mid"])
        info = session_of(request)
        assert info.mailbox_id is not None
        if mid is None:
            raise self._not_found()
        remembered = await self.dbwork.write(
            remember_sender,
            info.mailbox_id,
            info.user_id,
            mid,
            self.authserv_id,
            key=info.id_hash,
        )
        if remembered is None:
            raise self._not_found()
        _address, vouched_for = remembered
        if not vouched_for:
            return web.Response(status=204)  # saved, but this message is not shown to be theirs
        return web.Response(
            status=204, headers={"HX-Trigger": json.dumps({"mail-remote-allowed": {"mid": mid}})}
        )

    async def post_threads(self, request: web.Request) -> web.Response:
        info = session_of(request)
        form = await request.post()
        await self.dbwork.write(
            model.set_threads, info.user_id, form.get("on", "1") != "0", key=info.id_hash
        )
        target = form.get("back")
        if not isinstance(target, str) or not (
            is_relative_location(target) and target.startswith("/mail")
        ):
            target = "/mail"
        return redirect(request, target)

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get("/mail", self.get_mail),
            web.get("/mail/folder/{ref}", self.get_folder),
            web.get("/mail/folder/{ref}/message/{mid}", self.get_folder_message),
            web.get("/mail/pane/sidebar", self.get_sidebar),
            web.get("/mail/pane/list", self.get_list),
            web.get("/mail/pane/more", self.get_more),
            web.get("/mail/message/{mid}", self.get_message),
            web.get("/mail/message/{mid}/body", self.get_body),
            web.get("/mail/message/{mid}/attachment/{number}", self.get_attachment),
            web.get("/mail/part/{token}", self.get_part),
            web.post("/mail/message/{mid}/read", self.post_read),
            web.post("/mail/message/{mid}/remote", self.post_remote),
            web.post("/mail/prefs/threads", self.post_threads),
            *MailActions(self).routes(),
            *ComposeRoutes(self).routes(),
            *ScheduledRoutes(self).routes(),
            *MailRules(self).routes(),  # (before the generic /mail/settings/{section})
            *MailSettings(self).routes(),
        ]


def _framed_by_us(request: web.Request) -> bool:
    """Whether the body URL is being loaded as the reader's own frame. A browser that sends the
    fetch metadata says where a request comes from and what it is for: a top-level navigation
    from another site (``?remote=1`` linked from a hostile page, the session cookie being
    ``SameSite=Lax``) would load the message's remote images and tell their server the user is
    signed in and has this message. Browsers that send nothing are not refused."""
    site = request.headers.get("Sec-Fetch-Site")
    destination = request.headers.get("Sec-Fetch-Dest")
    return (site is None or site == "same-origin") and (
        destination is None or destination == "iframe"
    )


#: The ``Sec-Fetch-Dest`` values of a request that loads the response as code or as a stylesheet:
#: the Fetch Standard's script-like destinations (script, the three kinds of worker, the audio and
#: paint worklets) and style.
_CODE_DESTINATIONS = frozenset(
    {"script", "style", "worker", "sharedworker", "serviceworker", "audioworklet", "paintworklet"}
)


def _fetched_as_code(request: web.Request) -> bool:
    """Whether the browser says this request loads the file as a script, a worker or a stylesheet
    (``<script src>``, ``new Worker(url)``, ``<link rel=stylesheet>``). A download, a preview image
    and a followed link are none of these. It is the second layer behind
    :func:`_safe_download_type`, which keeps the served type from being one a browser would load
    that way. Browsers that send nothing are not refused."""
    return request.headers.get("Sec-Fetch-Dest", "").lower() in _CODE_DESTINATIONS


def _limit(request: web.Request) -> int:
    raw = request.query.get("limit", "")
    if raw.isascii() and raw.isdigit() and len(raw) <= 4:
        return max(PAGE_SIZE, min(int(raw), MAX_LIST_ROWS))
    return PAGE_SIZE


def routes(context: AppContext) -> list[web.RouteDef]:
    return MailRoutes(context).routes()
