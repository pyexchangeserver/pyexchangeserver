"""Mail settings: ``/mail/settings``.

``GET  /mail/settings``                   the sheet, on Auto-Reply
``GET  /mail/settings/{section}``         ``auto-reply``, ``viewing``, ``composing`` (``?saved=1``)
``POST /mail/settings/auto-reply``        ``enabled``, ``start``, ``end``, ``internal``,
                                          ``external``, ``audience``
``POST /mail/settings/viewing``           ``mark_read``, ``threads``, ``remote_all``
``POST /mail/settings/composing``         ``include_original``, ``signature_on``, ``signature``
``POST /mail/settings/viewing/forget``    ``key``: stop always loading one sender's remote content

A saved form answers ``303`` to its own section with ``?saved=1``; a refused one ``422`` with the
sheet shown again, the reasons on it, and what was typed kept.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aiohttp import web

from ...core.render import redirect
from ...core.sessions import request_prefs, request_zone, session_of
from ...core.textinput import strip_xml_illegal
from . import model, settings_model
from .settings_model import AutoReply, ComposingForm, ViewingForm
from .settings_views import (
    SECTION_KEYS,
    auto_reply_form,
    composing_form,
    settings_content,
    viewing_form,
)

if TYPE_CHECKING:
    from .routes import MailRoutes

FORGET_PATH = "/mail/settings/viewing/forget"


def _text(form, name: str, limit: int = 20_000) -> str:  # noqa: ANN001
    """A form field as text of at most ``limit`` characters, without the characters XML cannot hold
    (a reply or signature is stored and the Mac reads the stored reply as XML)."""
    return strip_xml_illegal(str(form.get(name, ""))[:limit])


class MailSettings:
    def __init__(self, pages: MailRoutes) -> None:
        self.pages = pages
        self.dbwork = pages.dbwork

    async def _sheet(
        self,
        request: web.Request,
        section: str,
        *,
        auto_reply: AutoReply | None = None,
        errors: tuple[str, ...] = (),
        saved: bool = False,
        status: int = 200,
    ) -> web.Response:
        info = session_of(request)
        zone, clock = request_zone(request), request_prefs(request).clock
        if section == "auto-reply":
            values = auto_reply or await self.dbwork.read(
                settings_model.load_auto_reply, info.user_id, zone, clock, key=info.id_hash
            )
            form = auto_reply_form(
                values, info.csrf_token, zone=zone.key or "UTC", errors=errors, saved=saved
            )
        else:
            prefs = await self.dbwork.read(model.mail_prefs, info.user_id, key=info.id_hash)
            build = viewing_form if section == "viewing" else composing_form
            form = build(prefs, info.csrf_token, errors=errors, saved=saved)
        return await self.pages.overlay_response(
            request, settings_content(section, form), None, status=status
        )

    async def get_default(self, request: web.Request) -> web.Response:
        return await self._sheet(request, "auto-reply")

    async def get_section(self, request: web.Request) -> web.Response:
        section = request.match_info["section"]
        if section not in SECTION_KEYS:
            raise web.HTTPNotFound
        return await self._sheet(request, section, saved=request.query.get("saved") == "1")

    async def post_section(self, request: web.Request) -> web.Response:
        section = request.match_info["section"]
        if section not in SECTION_KEYS:
            raise web.HTTPNotFound
        info = session_of(request)
        form = await request.post()
        zone = request_zone(request)
        auto_reply: AutoReply | None = None
        if section == "auto-reply":
            auto_reply = AutoReply(
                enabled=form.get("enabled") == "1",
                start=_text(form, "start", 40),
                end=_text(form, "end", 40),
                internal=_text(form, "internal"),
                external=_text(form, "external"),
                audience=_text(form, "audience", 20),
            )
            errors = await self.dbwork.write(
                settings_model.save_auto_reply, info.user_id, auto_reply, zone, key=info.id_hash
            )
        elif section == "viewing":
            errors = await self.dbwork.write(
                settings_model.save_viewing,
                info.user_id,
                ViewingForm(
                    mark_read=_text(form, "mark_read", 10),
                    threads=form.get("threads") == "1",
                    remote_all=form.get("remote_all") == "1",
                ),
                key=info.id_hash,
            )
        else:
            errors = await self.dbwork.write(
                settings_model.save_composing,
                info.user_id,
                ComposingForm(
                    include_original=form.get("include_original") == "1",
                    signature_on=form.get("signature_on") == "1",
                    signature=_text(form, "signature", 4000),
                ),
                key=info.id_hash,
            )
        if errors:
            return await self._sheet(
                request, section, auto_reply=auto_reply, errors=tuple(errors), status=422
            )
        return redirect(request, f"/mail/settings/{section}?saved=1")

    async def post_forget(self, request: web.Request) -> web.Response:
        info = session_of(request)
        key = _text(await request.post(), "key", 100)
        await self.dbwork.write(settings_model.forget_sender, info.user_id, key, key=info.id_hash)
        return redirect(request, "/mail/settings/viewing?saved=1")

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get("/mail/settings", self.get_default),
            web.get("/mail/settings/{section}", self.get_section),
            web.post(FORGET_PATH, self.post_forget),
            web.post("/mail/settings/{section}", self.post_section),
        ]
