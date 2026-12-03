"""Mail settings, Rules: ``/mail/settings/rules``.

``GET  /mail/settings/rules``                  the list (``?saved=1``)
``GET  /mail/settings/rules/new``              the form for a new rule
``POST /mail/settings/rules/new``              create it
``GET  /mail/settings/rules/{id}``             the form for a rule
``POST /mail/settings/rules/{id}``             save it
``POST /mail/settings/rules/{id}/enable``      turn on (refused for a rule that sends mail)
``POST /mail/settings/rules/{id}/confirm``     confirm a rule waiting for you (password + code)
``POST /mail/settings/rules/{id}/disable``     turn off
``POST /mail/settings/rules/{id}/up|down``     reorder
``POST /mail/settings/rules/{id}/delete``      delete

Every POST wears the global Origin + CSRF check. A save of a rule that sends mail (forward,
redirect, reply) and is on needs the password -- and the two-step code when two-step is on -- typed
in the same request (:meth:`MailRules._confirm`); nothing is remembered from an earlier
confirmation. ``docs/rules-editor.md`` has the threat list.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

from aiohttp import web

from ....accesslog import access_record
from ....httpguard import SignInBlockedError, SignInRefusedError
from ....rules.editor import RuleSpec
from ...core.auth import MAX_PASSWORD, SignInBusyError
from ...core.render import redirect
from ...core.sessions import session_of
from ...core.textinput import strip_xml_illegal
from ...core.twostep import CodeVerdict, check_second_factor
from . import rules_model
from .rules_views import list_content, rule_form
from .settings_views import settings_content

if TYPE_CHECKING:
    from .routes import MailRoutes

logger = logging.getLogger(__name__)

BASE = "/mail/settings/rules"
CONFIRM_FAILED = "The password or the code was not right. Nothing was saved."
CONFIRM_MISSING = "Enter your password to save or turn on a rule that sends mail."
_SPLIT = re.compile(r"[\r\n,;]+")
#: Lines one box may carry before the rest is ignored; the validator then bounds each value.
MAX_LINES = 40
MOVE_QUESTION = "Moving this rule lets more mail reach a rule that sends mail."


def _text(form, name: str, limit: int = 2000) -> str:  # noqa: ANN001
    value = form.get(name, "")
    return strip_xml_illegal(value[:limit]) if isinstance(value, str) else ""


def _lines(form, name: str) -> tuple[str, ...]:  # noqa: ANN001
    parts = [part.strip() for part in _SPLIT.split(_text(form, name))]
    return tuple(part for part in parts if part)[:MAX_LINES]


def _int_or_none(raw: str) -> int | None:
    return int(raw) if raw.isascii() and raw.isdigit() and len(raw) <= 18 else None


def spec_of_form(form, categories: tuple[str, ...] = ()) -> RuleSpec:  # noqa: ANN001
    """The spec the form describes. The form has no category field: ``categories`` are the stored
    rule's own (Outlook labels), kept unless the form asks to remove them."""
    return RuleSpec(
        name=_text(form, "name", 400),
        enabled=form.get("enabled") == "1",
        match_all=form.get("match") == "all",
        from_=_lines(form, "from_"),
        subject=_lines(form, "subject"),
        body=_lines(form, "body"),
        sent_to=_lines(form, "sent_to"),
        mark_read=form.get("mark_read") == "1",
        categories=() if form.get("drop_categories") == "1" else categories,
        move_fid=_int_or_none(_text(form, "move", 20)),
        copy_fid=_int_or_none(_text(form, "copy", 20)),
        delete=form.get("delete") == "1",
        forward=_lines(form, "forward"),
        forward_attachment=_lines(form, "forward_attachment"),
        redirect=_lines(form, "redirect"),
        reply_template=_text(form, "reply_template", 200),
        stop=form.get("stop") == "1",
    )


def client_of(request: web.Request) -> str:
    """Where the request came from, for the notice mail: the address and the browser (bounded)."""
    ip = access_record(request).ip or request.remote or "an unknown address"
    agent = request.headers.get("User-Agent", "")
    return f"{ip} ({agent[:150]})" if agent else ip


class MailRules:
    def __init__(self, pages: MailRoutes) -> None:
        self.pages = pages
        self.dbwork = pages.dbwork
        self.signin = pages.context.signin
        self.srs = bool(pages.context.config.srs_secret and pages.context.config.srs_domain)

    # -- pages --------------------------------------------------------------------------------

    async def _list(
        self,
        request: web.Request,
        *,
        errors: tuple[str, ...] = (),
        saved: bool = False,
        status: int = 200,
        ask: tuple[str, str] | None = None,
    ) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        rows = await self.dbwork.read(rules_model.load_list, info.mailbox_id, key=info.id_hash)
        content = list_content(
            rows, info.csrf_token, errors=errors, saved=saved, two_step=info.two_step, ask=ask
        )
        return await self.pages.overlay_response(
            request, settings_content("rules", content), None, status=status
        )

    async def _form(
        self,
        request: web.Request,
        data: rules_model.FormData,
        *,
        errors: tuple[str, ...] = (),
        status: int = 200,
    ) -> web.Response:
        info = session_of(request)
        content = rule_form(
            data, info.csrf_token, two_step=info.two_step, srs=self.srs, errors=errors
        )
        return await self.pages.overlay_response(
            request, settings_content("rules", content), None, status=status
        )

    async def get_list(self, request: web.Request) -> web.Response:
        return await self._list(request, saved=request.query.get("saved") == "1")

    async def get_new(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        data = await self.dbwork.read(
            rules_model.load_form, info.mailbox_id, None, key=info.id_hash
        )
        assert data is not None
        return await self._form(request, data)

    async def get_edit(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        data = await self.dbwork.read(
            rules_model.load_form, info.mailbox_id, request.match_info["rule_id"], key=info.id_hash
        )
        if data is None:
            raise web.HTTPNotFound
        return await self._form(request, data)

    # -- the password and code, in this request --------------------------------------------------

    async def _confirm(self, request: web.Request, form) -> str | None:  # noqa: ANN001
        """``None`` when the password (and the two-step code, if the account has two-step) typed in
        this request are right, else the sentence to show. Goes through the sign-in limiter."""
        info = session_of(request)
        signin = self.signin
        if signin is None:
            return CONFIRM_FAILED
        password = _text(form, "password", MAX_PASSWORD + 1)
        if not password:
            return CONFIRM_MISSING
        record = access_record(request)
        try:
            async with signin.guarded_check(request, record, info.address, password):
                candidate = await signin.check_credentials(info.address, password)
                if candidate.user_id != info.user_id:
                    raise SignInRefusedError("not this session's account")
        except (SignInBlockedError, SignInBusyError, SignInRefusedError):
            logger.warning("web rule confirmation refused for a wrong password or a busy limiter")
            return CONFIRM_FAILED
        who = f"{info.address} from {record.ip or request.remote or 'an unknown address'}"
        verdict = await self.dbwork.write(
            check_second_factor, info.user_id, _text(form, "code", 64), who, key=info.id_hash
        )
        if verdict is not CodeVerdict.ACCEPTED:
            return CONFIRM_FAILED
        signin.guard.record_credentials_success(request, record, info.address)
        return None

    # -- writes -------------------------------------------------------------------------------

    async def _save(self, request: web.Request, rule_id: str | None) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        stored: tuple[str, ...] = ()
        if rule_id is not None:
            exists = await self.dbwork.read(
                rules_model.load_form, info.mailbox_id, rule_id, key=info.id_hash
            )
            if exists is None:
                raise web.HTTPNotFound  # not this mailbox's, or not editable here
            stored = exists.categories
        form = await request.post()
        drop = form.get("drop_categories") == "1"
        spec = spec_of_form(form, stored)

        async def again(reasons: list[str], status: int = 422) -> web.Response:
            folders, drafts = await self.dbwork.read(self._lists, info.mailbox_id, key=info.id_hash)
            data = rules_model.FormData(
                spec, folders, drafts, rule_id, categories=stored, drop_categories=drop
            )
            return await self._form(request, data, errors=tuple(reasons), status=status)

        async def write(*, authed: bool) -> rules_model.SaveResult:
            return await self.dbwork.write(
                rules_model.save_rule,
                info.mailbox_id,
                rule_id,
                spec,
                authed=authed,
                redirect_ok=self.srs,
                client=client_of(request),
                key=info.id_hash,
            )

        result = await write(authed=False)
        if result.reauth:  # the change adds or widens a rule that sends: password (+ code) now
            refusal = await self._confirm(request, form)
            if refusal is not None:
                return await again([refusal])
            result = await write(authed=True)
        if result.missing:
            raise web.HTTPNotFound
        if result.errors:
            return await again(result.errors)
        return redirect(request, f"{BASE}?saved=1")

    @staticmethod
    def _lists(session, mailbox_id: int):  # noqa: ANN001, ANN205
        from ....rules import editor

        mailbox = rules_model._mailbox(session, mailbox_id)
        return (
            tuple(editor.own_mail_folders(session, mailbox)),
            tuple(editor.own_drafts(session, mailbox)),
        )

    async def post_new(self, request: web.Request) -> web.Response:
        return await self._save(request, None)

    async def post_edit(self, request: web.Request) -> web.Response:
        return await self._save(request, request.match_info["rule_id"])

    async def _guarded(
        self, request: web.Request, writer, *args, question: str, **kwargs
    ) -> web.Response:  # noqa: ANN001
        """Run a rule write that may need the password (:func:`rules_model._guarded`): without it
        the list asks for it, with it the write is made again and stands."""
        info = session_of(request)
        assert info.mailbox_id is not None
        rule_id = request.match_info["rule_id"]
        client = client_of(request)

        async def write(*, authed: bool) -> str:
            return await self.dbwork.write(
                writer,
                info.mailbox_id,
                rule_id,
                *args,
                client=client,
                authed=authed,
                key=info.id_hash,
                **kwargs,
            )

        outcome = await write(authed=False)
        if outcome == "reauth":
            form = await request.post()
            refusal = await self._confirm(request, form)
            if refusal is not None:
                return await self._list(
                    request,
                    errors=(refusal,),
                    status=422,
                    ask=(request.path, question),
                )
            outcome = await write(authed=True)
        if outcome == "missing":
            raise web.HTTPNotFound
        return redirect(request, f"{BASE}?saved=1")

    async def post_enable(self, request: web.Request) -> web.Response:
        info = session_of(request)
        assert info.mailbox_id is not None
        outcome = await self.dbwork.write(
            rules_model.set_enabled,
            info.mailbox_id,
            request.match_info["rule_id"],
            True,
            client=client_of(request),
            key=info.id_hash,
        )
        if outcome == "missing":
            raise web.HTTPNotFound
        if outcome == "reauth":
            return await self._list(
                request,
                errors=(
                    "To turn on a rule that sends mail, edit it and confirm with your password.",
                ),
                status=422,
            )
        return redirect(request, f"{BASE}?saved=1")

    async def post_confirm(self, request: web.Request) -> web.Response:
        """Turn on a rule that an email program wrote and that waits for the owner: the password
        and, with two-step, the code, typed in this request."""
        info = session_of(request)
        assert info.mailbox_id is not None
        form = await request.post()
        refusal = await self._confirm(request, form)
        if refusal is not None:
            return await self._list(request, errors=(refusal,), status=422)
        outcome = await self.dbwork.write(
            rules_model.confirm_rule,
            info.mailbox_id,
            request.match_info["rule_id"],
            client=client_of(request),
            key=info.id_hash,
        )
        if outcome == "missing":
            raise web.HTTPNotFound
        return redirect(request, f"{BASE}?saved=1")

    async def post_disable(self, request: web.Request) -> web.Response:
        return await self._guarded(
            request,
            rules_model.set_enabled,
            False,
            question="Turning this rule off lets more mail reach a rule that sends mail.",
        )

    async def post_up(self, request: web.Request) -> web.Response:
        return await self._guarded(request, rules_model.move_rule, -1, question=MOVE_QUESTION)

    async def post_down(self, request: web.Request) -> web.Response:
        return await self._guarded(request, rules_model.move_rule, 1, question=MOVE_QUESTION)

    async def post_delete(self, request: web.Request) -> web.Response:
        return await self._guarded(
            request,
            rules_model.delete_rule,
            question="Deleting this rule lets more mail reach a rule that sends mail.",
        )

    def routes(self) -> list[web.RouteDef]:
        item = f"{BASE}/{{rule_id}}"
        return [
            web.get(BASE, self.get_list),
            web.get(f"{BASE}/new", self.get_new),
            web.post(f"{BASE}/new", self.post_new),
            web.get(item, self.get_edit),
            web.post(item, self.post_edit),
            web.post(f"{item}/enable", self.post_enable),
            web.post(f"{item}/confirm", self.post_confirm),
            web.post(f"{item}/disable", self.post_disable),
            web.post(f"{item}/up", self.post_up),
            web.post(f"{item}/down", self.post_down),
            web.post(f"{item}/delete", self.post_delete),
        ]
