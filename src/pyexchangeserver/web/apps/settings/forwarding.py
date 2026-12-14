"""``/settings/forwarding``: the external accounts a user forwards their own mail from.

Mail whose envelope sender is one of them, which that provider says passed DMARC, goes to this
user's Inbox instead of Junk (:mod:`pyexchangeserver.smtp.forwarders`; ``docs/decisions.md`` says
why no proof of ownership is asked: the list only ever changes this user's own mailbox).
"""

from __future__ import annotations

from aiohttp import web

from ....config import Config
from ....mailaddr import domain_a_label, split_address
from ....smtp.forwarders import (
    MAX_FORWARDERS,
    SUPPORTED_TEXT,
    provider_of,
    provider_table,
)
from ....store.forwarders import add_forwarder, list_forwarders, remove_forwarder
from ....store.provisioning import normalize_alias_address
from ...core.dbwork import DbWork
from ...core.render import Page, redirect, render_page
from ...core.sessions import session_of
from .forwarding_views import FORWARDING_PATH, NOT_AN_ADDRESS_MESSAGE, forwarding_content

TITLE = "Forwarded mail - Webmail"


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


class ForwardingSettings:
    def __init__(self, dbwork: DbWork, config: Config | None = None) -> None:
        self.dbwork = dbwork
        self.providers = provider_table(config.forwarder_providers if config else ())

    def _supported(self) -> str:
        extra = sorted(d for d in self.providers if d not in provider_table())
        return SUPPORTED_TEXT + (f", and {', '.join(extra)}" if extra else "")

    def _page(
        self,
        request: web.Request,
        addresses: list[str],
        error: str | None = None,
        status: int = 200,
    ) -> web.Response:
        info = session_of(request)
        content = forwarding_content(
            addresses,
            csrf_token=info.csrf_token,
            supported=self._supported(),
            limit=MAX_FORWARDERS,
            error=error,
        )
        return render_page(request, Page(title=TITLE, content=content), status=status)

    async def get_page(self, request: web.Request) -> web.Response:
        info = session_of(request)
        addresses = await self.dbwork.read(list_forwarders, info.user_id, key=info.id_hash)
        return self._page(request, addresses)

    async def post_add(self, request: web.Request) -> web.Response:
        info = session_of(request)
        form = await request.post()
        try:
            address = normalize_alias_address(_text(form.get("address")))
            domain = domain_a_label(split_address(address)[1])
        except ValueError:
            address = domain = ""
        error = None
        if not address:
            error = NOT_AN_ADDRESS_MESSAGE
        elif provider_of(domain, self.providers) is None:
            error = f"That domain is not supported. Supported: {self._supported()}."
        elif not await self.dbwork.write(
            add_forwarder, info.user_id, address, limit=MAX_FORWARDERS, key=info.id_hash
        ):
            error = f"You can list up to {MAX_FORWARDERS} addresses."
        if error is not None:
            addresses = await self.dbwork.read(list_forwarders, info.user_id, key=info.id_hash)
            return self._page(request, addresses, error, status=422)
        return redirect(request, FORWARDING_PATH)

    async def post_remove(self, request: web.Request) -> web.Response:
        info = session_of(request)
        form = await request.post()
        await self.dbwork.write(
            remove_forwarder, info.user_id, _text(form.get("address")), key=info.id_hash
        )
        return redirect(request, FORWARDING_PATH)

    def routes(self) -> list[web.RouteDef]:
        return [
            web.get(FORWARDING_PATH, self.get_page),
            web.post(FORWARDING_PATH, self.post_add),
            web.post(f"{FORWARDING_PATH}/remove", self.post_remove),
        ]
