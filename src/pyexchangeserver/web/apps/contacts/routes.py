"""Contacts: the aiohttp handlers.

Every gesture is a plain request: a page (``GET /contacts``, ``/contacts/c/{mid}``), a fragment for
htmx (the same URL with ``HX-Request``), a POST that changes one thing (save, delete, a group's
members). Ids in URLs are looked up in the session's own mailbox, so another mailbox's id is the
same 404 as an id nobody has. ``contacts.js`` only turns clicks and the photo file into these.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from aiohttp import web
from htpy import Element, Node, div

from ...core.dbwork import DbWork
from ...core.errors import error_response
from ...core.panes import unchanged_response
from ...core.render import html_response, redirect, render_page, wants_fragment
from ...core.sessions import SessionInfo, session_of
from ...core.textinput import parse_uint
from ..context import AppContext
from . import model
from .forms import FormState, apply_op, parse_form, state_of
from .vcard import vcard_of, vcards_of_group
from .views import (
    Scope,
    card,
    contacts_page,
    delete_contact_dialog,
    delete_group_dialog,
    delete_many_dialog,
    detail_page,
    edit_form,
    list_pane,
    no_contact,
    prompt_dialog,
    settings_page,
    sidebar,
)

MISSING_CONTACT = "That contact does not exist (it may have been deleted somewhere else)."
MISSING_GROUP = "That list does not exist (it may have been deleted somewhere else)."
CHANGED = "This contact changed somewhere else. Reload to see the newer version."
CHANGED_TRIGGER = "contacts-changed"
#: The most contacts one delete takes, and the most ids a request may name (Select All on a big
#: address book posts them all; the dialog says how many are deleted now).
MOST_AT_ONCE = 500
MOST_NAMED = 5000

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _mailbox(info: SessionInfo) -> int:
    if info.mailbox_id is None:
        raise web.HTTPNotFound
    return info.mailbox_id


def _mid(request: web.Request, name: str = "mid") -> int:
    found = parse_uint(request.match_info[name])
    if found is None:
        raise web.HTTPNotFound
    return found


def _scope_of(data: Any) -> Scope:
    """The list and search of a request (query string or form field); junk reads as none."""
    group = str(data.get("list", ""))
    query = str(data.get("q", "")).strip()[:100]
    return Scope(parse_uint(group), query)


class ContactsRoutes:
    def __init__(self, context: AppContext) -> None:
        self.dbwork: DbWork = context.dbwork
        self._contacts_fid: dict[int, int] = {}

    # ---- helpers ---------------------------------------------------------------------------

    async def _read(self, info: SessionInfo, fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
        return await self.dbwork.read(fn, _mailbox(info), *args, key=info.id_hash, **kw)

    async def _write(self, info: SessionInfo, fn: Callable[..., Any], *args: Any) -> Any:
        return await self.dbwork.write(fn, _mailbox(info), *args, key=info.id_hash)

    async def _folder_fid(self, info: SessionInfo) -> int:
        """The Contacts folder's ``fid`` (a mailbox's default folder never changes)."""
        mailbox_id = _mailbox(info)
        if mailbox_id not in self._contacts_fid:
            fid = await self._read(info, _contacts_fid)
            if fid is None:
                raise web.HTTPNotFound
            self._contacts_fid[mailbox_id] = fid
        return self._contacts_fid[mailbox_id]

    def _respond(
        self,
        request: web.Request,
        content: Node,
        *,
        status: int = 200,
        push: str | None = None,
        trigger: bool = False,
    ) -> web.Response:
        """A detail-pane fragment for htmx, else the whole page is the caller's business."""
        response = render_page(request, detail_page(content), status=status)
        if push:
            response.headers["HX-Push-Url"] = push
        if trigger:
            response.headers["HX-Trigger"] = CHANGED_TRIGGER
        return response

    async def _full_page(
        self,
        request: web.Request,
        info: SessionInfo,
        scope: Scope,
        detail: Node,
        *,
        selected: int | None = None,
        status: int = 200,
    ) -> web.Response:
        page = await self._read(info, model.contacts_page, query=scope.query, user_id=info.user_id)
        return render_page(
            request, contacts_page(page, scope, selected, detail, info.csrf_token), status=status
        )

    # ---- pages -----------------------------------------------------------------------------

    async def get_contacts(self, request: web.Request) -> web.Response:
        info = session_of(request)
        scope = _scope_of(request.query)
        page = await self._read(info, model.contacts_page, query=scope.query, user_id=info.user_id)
        if scope.group is not None and not any(g.mid == scope.group for g in page.groups):
            scope = Scope(None, scope.query)
        response = render_page(
            request, contacts_page(page, scope, None, no_contact(), info.csrf_token)
        )
        return response

    async def get_settings(self, request: web.Request) -> web.Response:
        """The settings sheet (Sort Order, Display Order) over the Contacts page."""
        info = session_of(request)
        page = await self._read(info, model.contacts_page, user_id=info.user_id)
        return render_page(
            request, settings_page(page, info.csrf_token, saved=request.query.get("saved") == "1")
        )

    async def post_settings(self, request: web.Request) -> web.Response:
        info = session_of(request)
        post = await request.post()
        stored = await self.dbwork.write(
            model.save_contacts_prefs,
            info.user_id,
            str(post.get("sort", "")),
            str(post.get("display", "")),
            key=info.id_hash,
        )
        if not stored:
            return error_response(request, 422, "Choose one of the options offered.")
        return redirect(request, "/contacts/settings?saved=1")

    async def get_list(self, request: web.Request) -> web.Response:
        """The live list: a ``204`` when nothing in the Contacts folder changed since ``?since=``,
        else the pane again (plus the Lists sidebar, out of band)."""
        info = session_of(request)
        fid = await self._folder_fid(info)
        unchanged = await unchanged_response(
            request, self.dbwork, _mailbox(info), folder_fids=[fid], key=info.id_hash
        )
        if unchanged is not None:
            return unchanged
        scope = _scope_of(request.query)
        page = await self._read(info, model.contacts_page, query=scope.query, user_id=info.user_id)
        pane = list_pane(page, scope, None, info.csrf_token, with_toolbar=False)
        side = div({"hx-swap-oob": "innerHTML:#pane-sidebar"})[
            sidebar(page, scope, info.csrf_token)
        ]
        return html_response([pane, side])

    async def get_card(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mid, scope = _mid(request), _scope_of(request.query)
        data = await self._read(info, _card_data, mid, info.user_id)
        if data is None:
            return error_response(request, 404, MISSING_CONTACT)
        contact, groups, prefs = data
        shown = card(contact, groups, scope, info.csrf_token, display=prefs.display)
        if wants_fragment(request):
            return self._respond(request, shown)
        return await self._full_page(request, info, scope, shown, selected=mid)

    async def get_edit(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mid, scope = _mid(request), _scope_of(request.query)
        contact = await self._read(info, model.get_contact, mid)
        if contact is None:
            return error_response(request, 404, MISSING_CONTACT)
        shown = edit_form(state_of(contact), {}, info.csrf_token, scope, contact=contact)
        if wants_fragment(request):
            return self._respond(request, shown)
        return await self._full_page(request, info, scope, shown, selected=mid)

    async def get_new(self, request: web.Request) -> web.Response:
        info = session_of(request)
        scope = _scope_of(request.query)
        shown = edit_form(state_of(None), {}, info.csrf_token, scope, contact=None)
        if wants_fragment(request):
            return self._respond(request, shown)
        return await self._full_page(request, info, scope, shown)

    async def post_form_op(self, request: web.Request) -> web.Response:
        """⊕ / ⊖ in the edit form: the form as posted, changed by ``op``, drawn again."""
        info = session_of(request)
        post = await request.post()
        state = apply_op(parse_form(post))
        scope = _scope_of(post)
        contact = None
        mid = parse_uint(post.get("mid", ""))
        if mid:
            contact = await self._read(info, model.get_contact, mid)
            if contact is None:
                return error_response(request, 404, MISSING_CONTACT)
        return html_response(edit_form(state, {}, info.csrf_token, scope, contact=contact))

    # ---- saving ----------------------------------------------------------------------------

    async def _saved(
        self,
        request: web.Request,
        info: SessionInfo,
        saved: model.Saved,
        state: FormState,
        scope: Scope,
        contact: model.Contact | None,
    ) -> web.Response:
        """The answer to a save: the card, or the form again with what is wrong."""
        if saved.contact is not None:
            groups = await self._read(info, model.list_groups)
            prefs = await self.dbwork.read(model.contacts_prefs, info.user_id, key=info.id_hash)
            shown = card(saved.contact, groups, scope, info.csrf_token, display=prefs.display)
            url = scope.card_url(saved.contact.mid)
            if wants_fragment(request):
                return self._respond(request, shown, push=url, trigger=True)
            return redirect(request, url)
        if saved.problem == "missing":
            return error_response(request, 404, MISSING_CONTACT)
        status = 409 if saved.problem == "conflict" else 422
        form_view = edit_form(
            state,
            saved.errors,
            info.csrf_token,
            scope,
            contact=contact,
            banner=CHANGED if saved.problem == "conflict" else "",
        )
        if wants_fragment(request):
            return self._respond(request, form_view, status=status)
        return await self._full_page(
            request,
            info,
            scope,
            form_view,
            selected=contact.mid if contact else None,
            status=status,
        )

    async def post_save(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mid = _mid(request)
        post = await request.post()
        state, scope = parse_form(post), _scope_of(post)
        saved = await self._write(info, model.update_contact, mid, state.change_number, state.data)
        contact = await self._read(info, model.get_contact, mid) if saved.problem else None
        return await self._saved(request, info, saved, state, scope, contact)

    async def post_create(self, request: web.Request) -> web.Response:
        info = session_of(request)
        post = await request.post()
        state, scope = parse_form(post), _scope_of(post)
        saved = await self._write(info, model.create_contact, state.data)
        return await self._saved(request, info, saved, state, scope, None)

    # ---- photo, delete, export ------------------------------------------------------------

    async def get_photo(self, request: web.Request) -> web.Response:
        info = session_of(request)
        photo = await self._read(info, model.contact_photo, _mid(request))
        if photo is None:
            raise web.HTTPNotFound
        data, kind = photo
        return web.Response(body=data, content_type=kind)

    async def get_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mid, scope = _mid(request), _scope_of(request.query)
        contact = await self._read(info, model.get_contact, mid)
        if contact is None:
            return error_response(request, 404, MISSING_CONTACT)
        if not wants_fragment(request):
            return redirect(request, scope.card_url(mid))
        return html_response(delete_contact_dialog(contact, scope, info.csrf_token))

    async def post_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mid = _mid(request)
        scope = _scope_of(await request.post())
        if not await self._write(info, model.delete_contact, mid):
            return error_response(request, 404, MISSING_CONTACT)
        return redirect(request, scope.page_url())

    async def post_delete_confirm(self, request: web.Request) -> web.Response:
        """The question before deleting the selection: a dialog that names how many contacts go.
        Nothing is changed here; the dialog's button posts them to ``/contacts/delete``."""
        info = session_of(request)
        named = _selected(await request.post(), MOST_NAMED)
        found = await self._read(info, model.existing_contact_mids, named)
        if not found:
            return web.Response(status=204)  # nothing selected (or nothing left): no dialog
        now = found[:MOST_AT_ONCE]
        return html_response(
            delete_many_dialog(len(now), len(found) - len(now), now, info.csrf_token)
        )

    async def post_delete_many(self, request: web.Request) -> web.Response:
        info = session_of(request)
        mids = _selected(await request.post(), MOST_AT_ONCE)
        await self._write(info, _delete_contacts, mids)
        return redirect(request, "/contacts")

    def _vcf(self, body: str, name: str) -> web.Response:
        filename = _SAFE_NAME.sub("-", name).strip("-.") or "contacts"
        return web.Response(
            body=body.encode("utf-8"),
            content_type="text/vcard",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}.vcf"'},
        )

    async def get_vcard(self, request: web.Request) -> web.Response:
        """One contact."""
        info = session_of(request)
        exported = await self._read(info, model.contacts_for_export, (_mid(request),))
        if not exported:
            return error_response(request, 404, MISSING_CONTACT)
        return self._vcf(vcard_of(exported[0]), exported[0].contact.names.display)

    async def get_vcards(self, request: web.Request) -> web.Response:
        """All contacts, or the ones named by ``?mid=`` (the selection)."""
        info = session_of(request)
        mids = _mids(request.query.getall("mid", []))
        exported = await self._read(info, model.contacts_for_export, tuple(mids) if mids else None)
        return self._vcf("".join(vcard_of(e) for e in exported), "contacts")

    async def get_group_vcard(self, request: web.Request) -> web.Response:
        info = session_of(request)
        data = await self._read(info, _group_export, _mid(request, "gid"))
        if data is None:
            return error_response(request, 404, MISSING_GROUP)
        group, exported = data
        return self._vcf(vcards_of_group(group, exported), group.name)

    # ---- groups ---------------------------------------------------------------------------

    def _dialog(self, request: web.Request, dialog: Element) -> web.Response:
        if not wants_fragment(request):
            return redirect(request, "/contacts")
        return html_response(dialog)

    async def get_group_new(self, request: web.Request) -> web.Response:
        info = session_of(request)
        return self._dialog(
            request,
            prompt_dialog(
                title="New List", action="/contacts/groups", csrf=info.csrf_token, confirm="Create"
            ),
        )

    async def post_group_create(self, request: web.Request) -> web.Response:
        info = session_of(request)
        name = str((await request.post()).get("name", ""))
        group = await self._write(info, model.create_group, name)
        if group is None:
            return self._name_problem(request, info, "New List", "/contacts/groups", name, "Create")
        return redirect(request, Scope(group=group.mid).page_url())

    def _name_problem(
        self,
        request: web.Request,
        info: SessionInfo,
        title: str,
        action: str,
        name: str,
        confirm: str,
    ) -> web.Response:
        if not wants_fragment(request):
            return redirect(request, "/contacts")
        problem = "Enter a name that none of your lists has."
        dialog = prompt_dialog(
            title=title,
            action=action,
            csrf=info.csrf_token,
            value=name,
            confirm=confirm,
            error=problem,
        )
        return html_response(dialog, status=422)

    async def get_group_rename(self, request: web.Request) -> web.Response:
        info = session_of(request)
        gid = _mid(request, "gid")
        group = await self._read(info, model.get_group, gid)
        if group is None:
            return error_response(request, 404, MISSING_GROUP)
        return self._dialog(
            request,
            prompt_dialog(
                title="Rename List",
                action=f"/contacts/groups/{gid}/rename",
                csrf=info.csrf_token,
                value=group.name,
                confirm="Rename",
            ),
        )

    async def post_group_rename(self, request: web.Request) -> web.Response:
        info = session_of(request)
        gid = _mid(request, "gid")
        if await self._read(info, model.get_group, gid) is None:
            return error_response(request, 404, MISSING_GROUP)
        name = str((await request.post()).get("name", ""))
        if await self._write(info, model.rename_group, gid, name) is None:
            return self._name_problem(
                request, info, "Rename List", f"/contacts/groups/{gid}/rename", name, "Rename"
            )
        return redirect(request, Scope(group=gid).page_url())

    async def get_group_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        group = await self._read(info, model.get_group, _mid(request, "gid"))
        if group is None:
            return error_response(request, 404, MISSING_GROUP)
        return self._dialog(request, delete_group_dialog(group, info.csrf_token))

    async def post_group_delete(self, request: web.Request) -> web.Response:
        info = session_of(request)
        if not await self._write(info, model.delete_group, _mid(request, "gid")):
            return error_response(request, 404, MISSING_GROUP)
        return redirect(request, "/contacts")

    async def _after_membership(
        self, request: web.Request, info: SessionInfo, mid: int, scope: Scope, note: str = ""
    ) -> web.Response:
        data = await self._read(info, _card_data, mid, info.user_id)
        if data is None:
            return error_response(request, 404, MISSING_CONTACT)
        contact, groups, prefs = data
        shown = card(contact, groups, scope, info.csrf_token, notice=note, display=prefs.display)
        if wants_fragment(request):
            return self._respond(request, shown, trigger=True)
        return redirect(request, scope.card_url(mid))

    async def post_group_add(self, request: web.Request) -> web.Response:
        info = session_of(request)
        gid = _mid(request, "gid")
        post = await request.post()
        mid = _mids([post.get("mid", "")])
        if not mid:
            raise web.HTTPNotFound
        outcome = await self._write(info, model.add_to_group, gid, mid[0])
        if outcome == "missing":
            return error_response(request, 404, MISSING_GROUP)
        note = "Add an e-mail address first: a list keeps names and addresses." if outcome else ""
        return await self._after_membership(request, info, mid[0], _scope_of(post), note)

    async def post_group_remove_contact(self, request: web.Request) -> web.Response:
        info = session_of(request)
        gid = _mid(request, "gid")
        post = await request.post()
        mid = _mids([post.get("mid", "")])
        if not mid:
            raise web.HTTPNotFound
        if not await self._write(info, model.remove_contact_from_group, gid, mid[0]):
            return error_response(request, 404, MISSING_GROUP)
        return await self._after_membership(request, info, mid[0], _scope_of(post))

    async def post_group_remove(self, request: web.Request) -> web.Response:
        """Remove a member by address (one that is no contact of the user's has no card)."""
        info = session_of(request)
        gid = _mid(request, "gid")
        address = str((await request.post()).get("address", ""))
        if not await self._write(info, model.remove_from_group, gid, address):
            return error_response(request, 404, MISSING_GROUP)
        return redirect(request, Scope(group=gid).page_url())

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get("/contacts", self.get_contacts),
            web.get("/contacts/list", self.get_list),
            web.get("/contacts/new", self.get_new),
            web.post("/contacts/new", self.post_create),
            web.post("/contacts/edit/form", self.post_form_op),
            web.post("/contacts/delete", self.post_delete_many),
            web.post("/contacts/delete/confirm", self.post_delete_confirm),
            web.get("/contacts/settings", self.get_settings),
            web.post("/contacts/settings", self.post_settings),
            web.get("/contacts/vcard", self.get_vcards),
            web.get("/contacts/c/{mid}", self.get_card),
            web.post("/contacts/c/{mid}", self.post_save),
            web.get("/contacts/c/{mid}/edit", self.get_edit),
            web.get("/contacts/c/{mid}/photo", self.get_photo),
            web.get("/contacts/c/{mid}/vcard", self.get_vcard),
            web.get("/contacts/c/{mid}/delete", self.get_delete),
            web.post("/contacts/c/{mid}/delete", self.post_delete),
            web.get("/contacts/groups/new", self.get_group_new),
            web.post("/contacts/groups", self.post_group_create),
            web.get("/contacts/groups/{gid}/rename", self.get_group_rename),
            web.post("/contacts/groups/{gid}/rename", self.post_group_rename),
            web.get("/contacts/groups/{gid}/delete", self.get_group_delete),
            web.post("/contacts/groups/{gid}/delete", self.post_group_delete),
            web.get("/contacts/groups/{gid}/vcard", self.get_group_vcard),
            web.post("/contacts/groups/{gid}/add", self.post_group_add),
            web.post("/contacts/groups/{gid}/remove", self.post_group_remove),
            web.post("/contacts/groups/{gid}/remove-contact", self.post_group_remove_contact),
        ]


# ---- store functions run through dbwork (plain values in and out) -------------------------------


def _contacts_fid(session: Any, mailbox_id: int) -> int | None:
    folder = model.contacts_folder(session, mailbox_id)
    return None if folder is None else folder.fid


def _card_data(
    session: Any, mailbox_id: int, mid: int, user_id: int
) -> tuple[model.Contact, tuple[model.Group, ...], model.ContactsPrefs] | None:
    contact = model.get_contact(session, mailbox_id, mid)
    if contact is None:
        return None
    return contact, model.list_groups(session, mailbox_id), model.contacts_prefs(session, user_id)


def _group_export(
    session: Any, mailbox_id: int, gid: int
) -> tuple[model.Group, list[model.ExportedContact]] | None:
    group = model.get_group(session, mailbox_id, gid)
    if group is None:
        return None
    return group, model.contacts_for_export(session, mailbox_id)


def _delete_contacts(session: Any, mailbox_id: int, mids: list[int]) -> int:
    return sum(model.delete_contact(session, mailbox_id, mid) for mid in mids)


def _mids(values: list[Any], limit: int = MOST_AT_ONCE) -> list[int]:
    """The ids among form/query values (anything else is dropped), at most ``limit``."""
    found = (parse_uint(v) for v in values)
    return [mid for mid in found if mid][:limit]


def _selected(post: Any, limit: int) -> list[int]:
    """The contacts a selection form names: repeated ``mid`` fields, and ``mids``, the
    comma-separated list a confirmation dialog carries. Each once, in order."""
    values: list[Any] = list(post.getall("mid", []))
    for chunk in post.getall("mids", []):
        if isinstance(chunk, str):
            values.extend(chunk.split(","))
    return list(dict.fromkeys(_mids(values, limit)))


def routes(context: AppContext) -> list[web.RouteDef]:
    return ContactsRoutes(context).routes()
