"""``/admin/forwarding``: every rule that forwards, redirects or replies (on, off, or waiting for
its owner's confirmation), and the per-domain "allow forwarding to outside addresses" switch
(``docs/rules-editor.md``). Lists user, kind, destinations, state and date only; never a message."""

from __future__ import annotations

from aiohttp import web
from htpy import Element, Node, div, form, h2, p, span, table, tbody, td, th, thead, tr

from ....adminops import forwarding
from ...core.dates import long_date
from ...core.render import redirect
from ...core.sessions import request_prefs
from ..context import AppContext
from .gate import admin_state, sensitive
from .pages import admin_page
from .ui import banner, csrf, notice_for, submit
from .users import actor_of
from .views import page_head

PATH = "/admin/forwarding"


_STATES = {"on": "On", "off": "Off", "awaiting": "Off, waiting for the owner's confirmation"}


def _rows(rows, zone, clock) -> Element:  # noqa: ANN001
    if not rows:
        return p(".admin-empty-note")["No rule sends mail on."]
    return table(".admin-table")[
        thead[tr[th["User"], th["Rule"], th["Kind"], th["Sends to"], th["State"], th["Since"]]],
        tbody[
            [
                tr[
                    td[row.user],
                    td[row.rule],
                    td[row.kind],
                    td[", ".join(row.destinations) or "the sender of each message"],
                    td[_STATES[row.state]],
                    td[
                        long_date(row.since, zone, clock=clock)
                        if row.since
                        else "before this was recorded"
                    ],
                ]
                for row in rows
            ]
        ],
    ]


def _switches(switches, token: str) -> Element:  # noqa: ANN001
    return div(".admin-card")[
        h2["Forwarding to outside addresses"],
        p[
            "When allowed, rules for this domain can forward or redirect mail outside the server. "
            "When blocked, each destination must be an existing user or alias on this server. "
            "Existing rules skip outside destinations at delivery."
        ],
        [
            form(
                ".admin-inline-form.admin-forwarding", method="post", action=f"{PATH}/{domain_id}"
            )[
                csrf(token),
                span[name],
                span(".admin-badge.admin-badge-ok")["Allowed"]
                if allowed
                else span(".admin-badge")["Blocked"],
                submit("Block outside forwarding" if allowed else "Allow outside forwarding"),
                _hidden(not allowed),
            ]
            for domain_id, name, allowed in switches
        ],
    ]


def _hidden(value: bool) -> Node:
    from htpy import input as html_input

    return html_input(type="hidden", name="allow", value="1" if value else "0")


class ForwardingPanel:
    def __init__(self, context: AppContext) -> None:
        self.dbwork = context.dbwork

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        prefs = request_prefs(request)
        rows, switches = await self.dbwork.read(
            lambda s: (forwarding.sending_rules(s), forwarding.domain_switches(s)),
            key="admin-forwarding",
        )
        content = div(".admin-page")[
            page_head("Forwarding", "Choose which domains can forward mail to outside addresses."),
            banner(notice_for(request.query.get("notice", ""))),
            _switches(switches, state.info.csrf_token),
            div(".admin-card")[h2["Rules that send mail"], _rows(rows, prefs.zone, prefs.clock)],
        ]
        return admin_page(request, "forwarding", content)

    async def post_switch(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        raw = request.match_info.get("domain_id", "")
        if not raw.isascii() or not raw.isdigit() or len(raw) > 12:
            raise web.HTTPNotFound
        form_data = await request.post()
        allowed = form_data.get("allow") == "1"
        who = actor_of(state)
        found = await self.dbwork.write(
            lambda s: forwarding.set_outside_forwarding(s, int(raw), allowed, actor=who),
            key="admin-forwarding",
        )
        if not found:
            raise web.HTTPNotFound
        return redirect(request, f"{PATH}?notice=forwarding-saved")

    def routes(self) -> list[web.RouteDef]:
        return [web.post(f"{PATH}/{{domain_id}}", sensitive(self.post_switch))]
