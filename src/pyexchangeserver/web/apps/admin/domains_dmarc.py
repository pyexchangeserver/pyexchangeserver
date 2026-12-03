"""The DMARC reports of the domain page: the same data as ``pyexchange-admin
dmarc-report``, read through :mod:`pyexchangeserver.dmarc_reports`, for one domain.

The mailbox is ``dmarc-reports@<this domain>`` when it exists, else the one the command line would
use (``PYEXCHANGE_DMARC_REPORT_ADDRESS``, or the only ``dmarc-reports@`` user). When there is none
the card says how to make it and a button does. Reading goes through the read-only engine and
stores nothing; the report mailbox's mail is only ever parsed as XML by ``dmarc_reports``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from aiohttp import web

from ....adminops import dmarcpanel
from ...core.render import redirect
from . import domains_dmarc_views as views
from . import domains_views
from .gate import admin_state, harden, sensitive
from .pages import admin_fragment
from .users import actor_of

if TYPE_CHECKING:
    from .domains import DomainsPanel

log = logging.getLogger(__name__)

#: Report reads one session may start a minute (each reads a mailbox).
READ_LIMIT = 10


def days_of(raw: str) -> int:
    return int(raw) if raw in {str(n) for n in views.DAYS_CHOICES} else views.DAYS_CHOICES[0]


class DmarcReports:
    def __init__(self, panel: DomainsPanel) -> None:
        self.panel = panel
        self.dbwork = panel.dbwork
        #: The name lookup of a source address (replaced by a test: it asks DNS).
        self.lookup: Callable[[str], str | None] = dmarcpanel.reverse_name

    async def _read(self, domain: str, days: int) -> dmarcpanel.Read:
        return await self.dbwork.settle(
            lambda _write, read_factory, *args: dmarcpanel.read_reports(read_factory, *args),
            self.panel.config,
            domain,
            days,
            self.lookup,
            key=self.panel.key,
        )

    async def get_card(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        if not self.panel.allow_poll(f"dmarc:{state.info.id_hash}", limit=READ_LIMIT):
            return self.panel.too_many()
        inputs = await self.panel.inputs(request)
        days = days_of(request.query.get("days", ""))
        try:
            found = await self._read(inputs.name, days)
        except Exception:  # noqa: BLE001 - a report that breaks the reader is shown, not raised
            log.exception("the DMARC reports of %s could not be read", inputs.name)
            return admin_fragment(
                views.no_mailbox_card(
                    inputs=inputs,
                    csrf_token=state.info.csrf_token,
                    error="The reports could not be read just now. The server log has why.",
                )
            )
        if found.summary is None or found.mailbox is None:
            return admin_fragment(
                views.no_mailbox_card(inputs=inputs, csrf_token=state.info.csrf_token)
            )
        return admin_fragment(
            views.report_card(
                inputs=inputs,
                summary=found.summary,
                mailbox=found.mailbox,
                days=days,
                unusable=found.unusable,
            )
        )

    async def get_text(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        if not self.panel.allow_poll(f"dmarc:{state.info.id_hash}", limit=READ_LIMIT):
            return self.panel.too_many()
        inputs = await self.panel.inputs(request)
        found = await self._read(inputs.name, days_of(request.query.get("days", "")))
        if found.summary is None:
            raise web.HTTPNotFound
        response = web.Response(
            text=found.text,
            content_type="text/plain",
            charset="utf-8",
            headers={"Content-Disposition": f'attachment; filename="{inputs.name}.dmarc.txt"'},
        )
        harden(response)
        return response

    async def post_create(self, request: web.Request) -> web.StreamResponse:
        state = admin_state(request)
        inputs = await self.panel.inputs(request)
        await request.post()
        problem = await self.dbwork.write(
            lambda s: dmarcpanel.create_mailbox(s, inputs.name, actor_of(state)),
            key=self.panel.key,
        )
        if problem is not None:
            return await self.panel.detail_page(request, status=422, dmarc_error=problem)
        return redirect(request, f"{domains_views.domain_path(inputs.id)}?notice=dmarc-created")

    def routes(self) -> list[web.RouteDef]:
        one = f"{domains_views.DOMAINS_PATH}/{{domain_id}}"
        return [
            web.get(f"{one}/dmarc", self.get_card),
            web.get(f"{one}/dmarc.txt", self.get_text),
            web.post(f"{one}/dmarc/create", sensitive(self.post_create)),
        ]
