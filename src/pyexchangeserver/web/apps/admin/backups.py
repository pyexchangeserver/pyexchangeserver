"""``/admin/backups``: S3 backup setup, the encryption key shown once, alerts and the monitor,
all through the helper.

* A box that is already set up shows that and offers a replace only against a typed confirmation
  (the helper itself also refuses to overwrite unless told to).
* The encryption key the helper makes is shown ONCE, on the answer to the save; backups are turned
  on by a second step that the server refuses without the "I have saved the key" box. The key is
  never stored here, logged, audited or put in a redirect.
* The audit rows name what was done and which endpoint and bucket, never a key, a secret or an
  alert topic (a topic is a password on ntfy).
* The monitor is enabled with this box's own host names (``helper.monitor_enable``)."""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from aiohttp import web
from sqlalchemy.orm import Session

from ....adminops import audit, pushhook
from ....adminops.helperclient import (
    ComponentResult,
    HelperRefused,
    HelperUnavailable,
)
from ....config import Config
from ...core.render import redirect
from ..context import AppContext
from . import backups_views as views
from . import helper_access
from .gate import admin_state, sensitive
from .pages import admin_page
from .ui import notice_for
from .users import actor_of, text

log = logging.getLogger(__name__)
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$")


def _is_name(value: str) -> bool:
    """A dotted host name, not an IP address (an address is not something to probe by name)."""
    if not _HOST.match(value):
        return False
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return True
    return False


def own_hosts(config: Config) -> tuple[str, str]:
    """The mail host and the web host of THIS box, for the monitor to probe (``""`` when not
    known): the web host from the public origin, the mail host from the HELO name (or ``mail.``
    plus the mail domain)."""
    web_host = (urlsplit(config.web_origin).hostname or "") if config.web_origin else ""
    mail = (config.helo_name or "").strip().lower()
    if not mail and config.dkim_domain:
        mail = f"mail.{config.dkim_domain.strip().lower()}"
    return mail if _is_name(mail) else "", web_host.lower() if _is_name(web_host.lower()) else ""


class BackupsPanel:
    def __init__(self, context: AppContext) -> None:
        self.dbwork = context.dbwork
        self.config = context.config

    async def _page(
        self,
        request: web.Request,
        *,
        notice: str | None = None,
        error: str | None = None,
        typed: Mapping[str, str] | None = None,
        status: int = 200,
    ) -> web.StreamResponse:
        state = admin_state(request)
        helper = await helper_access.probe()
        content = views.backups_content(
            csrf_token=state.info.csrf_token,
            status=helper.status,
            problem=helper.problem,
            alerts_problem=pushhook.container_problem(self.config),
            typed=typed,
            notice=notice,
            error=error,
        )
        return admin_page(request, "backups", content, status=status)

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        return await self._page(request, notice=notice_for(request.query.get("notice", "")))

    # -- helpers -----------------------------------------------------------------------------

    async def _audited(self, request: web.Request, action: str, detail: dict[str, Any]) -> None:
        who = actor_of(admin_state(request))

        def record(session: Session) -> None:
            audit.record(
                session,
                action=action,
                actor=who.address,
                actor_id=who.id,
                ip=who.ip,
                detail=detail,
            )

        await self.dbwork.write(record, key="admin-backups")

    @staticmethod
    def _refusal(error: Exception) -> str:
        if isinstance(error, HelperRefused):
            return f"The helper said no ({error.code}): {error.message}"
        return helper_access.absent_words()

    async def _simple(
        self,
        request: web.Request,
        call: Any,
        action: str,
        notice: str,
        detail: dict[str, Any] | None = None,
    ) -> web.StreamResponse:
        admin_state(request)
        try:
            result: ComponentResult = await call()
        except (HelperRefused, HelperUnavailable) as error:
            return await self._page(request, error=self._refusal(error), status=422)
        await self._audited(request, action, detail or {})
        del result
        return redirect(request, f"{views.BACKUPS_PATH}?notice={notice}")

    # -- S3 and the key ----------------------------------------------------------------------

    async def post_configure(self, request: web.Request) -> web.StreamResponse:
        form = await request.post()
        typed = {k: text(form, k, 300) for k in ("endpoint", "bucket")}
        helper = await helper_access.probe()
        if not helper.present or helper.status is None:
            return await self._page(request, error=helper.problem, typed=typed, status=422)
        configured = bool(helper.status.configured.get("s3"))
        overwrite = configured and text(form, "replace", 20) == views.CONFIRM_WORD
        if configured and not overwrite:
            return await self._page(
                request,
                error=f"Backups are already set up here. To replace the settings, type "
                f"{views.CONFIRM_WORD} in the box.",
                typed=typed,
                status=422,
            )
        try:
            result = await helper_access.helper_client().backup_configure(
                endpoint=typed["endpoint"],
                bucket=typed["bucket"],
                access_key_id=text(form, "access_key_id", 200),
                secret_access_key=text(form, "secret_access_key", 400),
                overwrite=overwrite,
            )
        except (HelperRefused, HelperUnavailable) as error:
            return await self._page(request, error=self._refusal(error), typed=typed, status=422)
        await self._audited(
            request,
            "backup-configure",
            {
                "endpoint": typed["endpoint"],
                "bucket": typed["bucket"],
                "replaced": overwrite,
                "key_generated": result.secret is not None,
            },
        )
        if result.secret is None:
            return redirect(request, f"{views.BACKUPS_PATH}?notice=backup-saved")
        content = views.key_content(
            csrf_token=admin_state(request).info.csrf_token,
            key=result.secret,
            message=result.message,
        )
        return admin_page(request, "backups", content)

    async def post_enable(self, request: web.Request) -> web.StreamResponse:
        form = await request.post()
        if not text(form, "saved", 8):
            return await self._page(
                request, error="Confirm that you have saved the encryption key first.", status=422
            )
        return await self._simple(
            request,
            helper_access.helper_client().backup_enable,
            "backup-enable",
            "backup-enabled",
        )

    async def post_disable(self, request: web.Request) -> web.StreamResponse:
        await request.post()
        return await self._simple(
            request,
            helper_access.helper_client().backup_disable,
            "backup-disable",
            "backup-disabled",
        )

    # -- alerts and the monitor ----------------------------------------------------------------

    async def post_alerts(self, request: web.Request) -> web.StreamResponse:
        form = await request.post()
        typed = {k: text(form, k, 400) for k in ("ntfy_server", "healthcheck_url")}
        helper = await helper_access.probe()
        if not helper.present or helper.status is None:
            return await self._page(request, error=helper.problem, typed=typed, status=422)
        configured = bool(helper.status.configured.get("ntfy"))
        overwrite = configured and text(form, "replace", 20) == views.CONFIRM_WORD
        if configured and not overwrite:
            return await self._page(
                request,
                error=f"Alerts are already set up here. To replace them, type "
                f"{views.CONFIRM_WORD} in the box.",
                typed=typed,
                status=422,
            )
        client = helper_access.helper_client()
        try:
            await client.alerts_configure(
                ntfy_server=typed["ntfy_server"],
                ntfy_topic=text(form, "ntfy_topic", 100),
                healthcheck_url=typed["healthcheck_url"],
                overwrite=overwrite,
            )
        except (HelperRefused, HelperUnavailable) as error:
            return await self._page(request, error=self._refusal(error), typed=typed, status=422)
        await self._audited(
            request,
            "alerts-configure",
            {"server": typed["ntfy_server"], "replaced": overwrite},
        )
        await self._enable_monitor(request, client, helper.status.timers)
        return redirect(request, f"{views.BACKUPS_PATH}?notice=alerts-saved")

    async def _enable_monitor(
        self, request: web.Request, client: Any, timers: Mapping[str, Mapping[str, str]]
    ) -> None:
        """Turn the monitor on with this box's own names, unless it already runs."""
        if timers.get("pyx-monitor.timer", {}).get("active") == "active":
            return
        mail, web_host = own_hosts(self.config)
        try:
            await client.monitor_enable(public_host=mail, webmail_host=web_host)
        except (HelperRefused, HelperUnavailable):
            return
        await self._audited(request, "monitor-enable", {"mail_host": mail, "web_host": web_host})

    async def post_alerts_test(self, request: web.Request) -> web.StreamResponse:
        await request.post()
        return await self._simple(
            request,
            helper_access.helper_client().alerts_test,
            "alerts-test",
            "alerts-tested",
        )

    async def post_monitor(self, request: web.Request) -> web.StreamResponse:
        await request.post()
        enable = request.match_info.get("which") == "enable"
        client = helper_access.helper_client()
        mail, web_host = own_hosts(self.config)

        async def call() -> ComponentResult:
            if enable:
                return await client.monitor_enable(public_host=mail, webmail_host=web_host)
            return await client.monitor_disable()

        return await self._simple(
            request,
            call,
            "monitor-enable" if enable else "monitor-disable",
            "monitor-on" if enable else "monitor-off",
            {"mail_host": mail, "web_host": web_host} if enable else {},
        )

    def routes(self) -> list[web.RouteDef]:
        base = views.BACKUPS_PATH
        return [
            web.post(f"{base}/configure", sensitive(self.post_configure)),
            web.post(f"{base}/enable", sensitive(self.post_enable)),
            web.post(f"{base}/disable", sensitive(self.post_disable)),
            web.post(f"{base}/alerts", sensitive(self.post_alerts)),
            web.post(f"{base}/alerts/test", sensitive(self.post_alerts_test)),
            web.post(f"{base}/monitor/{{which:enable|disable}}", sensitive(self.post_monitor)),
        ]
