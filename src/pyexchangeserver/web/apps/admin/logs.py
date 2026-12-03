"""``/admin/logs``: the helper's journal by unit and level.

A read, so no step-up; the elevation gate applies as everywhere. The unit and the level are
choices from fixed lists (the helper has the same lists and refuses anything else), never typed.
Every line is the journal's text and goes onto the page as text, escaped."""

from __future__ import annotations

from aiohttp import web
from htpy import Element, code, div, form, p, pre

from ....adminops import deployment
from ....adminops import helperclient as hc
from ....adminops.helperclient import HelperRefused, HelperUnavailable
from ..context import AppContext
from . import helper_access
from .gate import admin_state
from .pages import admin_page
from .ui import banner, choice, submit
from .views import page_head

LOGS_PATH = "/admin/logs"
DEFAULT_UNIT = "pyexchangeserver"
DEFAULT_LEVEL = "info"
DEFAULT_LINES = 100
LINE_CHOICES = (50, 100, 200, 500)
UNIT_TITLES = {
    "pyexchangeserver": "The mail server",
    "litestream": "Database backup (Litestream)",
    "pyx-monitor": "The monitor",
    "pyx-config-backup": "Nightly settings backup",
    "pyx-restore-drill": "Restore drill",
    "pyx-dmarc-digest": "DMARC digest",
    "pyx-admin-helper": "The admin helper",
}
LEVEL_TITLES = {
    "emerg": "Emergencies only",
    "alert": "Alerts and worse",
    "crit": "Critical and worse",
    "err": "Errors and worse",
    "warning": "Warnings and worse",
    "notice": "Notices and worse",
    "info": "Everything normal and worse",
    "debug": "Everything, including debugging",
}


def logs_content(
    *,
    unit: str,
    level: str,
    lines: int,
    entries: tuple[str, ...] | None,
    problem: str = "",
    error: str | None = None,
) -> Element:
    return div(".admin-page")[
        page_head("Logs", "The server's recent log lines, newest last. They can hold anything."),
        banner(error, error=True),
        form(".admin-card.admin-filter", method="get", action=LOGS_PATH)[
            choice("unit", "What", [(u, UNIT_TITLES.get(u, u)) for u in hc.JOURNAL_UNITS], unit),
            choice(
                "level", "How much", [(v, LEVEL_TITLES.get(v, v)) for v in hc.JOURNAL_LEVELS], level
            ),
            choice("lines", "How many lines", [(str(n), str(n)) for n in LINE_CHOICES], str(lines)),
            submit("Show", primary=True),
        ],
        div(".admin-card")[
            p[problem],
            p(".admin-note")["To read them by hand, run on the server:"],
            pre(".admin-command")[code[deployment.logs_command(unit, level, lines)]],
        ]
        if entries is None
        else div(".admin-card")[
            p(".admin-note")[f"{len(entries)} line(s)."] if entries else p["Nothing to show."],
            pre(".admin-log")["\n".join(entries)] if entries else None,
        ],
    ]


class LogsPanel:
    def __init__(self, context: AppContext) -> None:
        del context

    async def get_page(self, request: web.Request) -> web.StreamResponse:
        admin_state(request)
        unit = request.query.get("unit", DEFAULT_UNIT)
        level = request.query.get("level", DEFAULT_LEVEL)
        raw = request.query.get("lines", str(DEFAULT_LINES))
        error = None
        if unit not in hc.JOURNAL_UNITS:
            unit, error = DEFAULT_UNIT, "That is not a log you can read here."
        if level not in hc.JOURNAL_LEVELS:
            level, error = DEFAULT_LEVEL, "That is not a level."
        lines = int(raw) if raw.isascii() and raw.isdigit() and len(raw) < 10 else DEFAULT_LINES
        lines = min(max(lines, 1), hc.JOURNAL_MAX_LINES)
        entries: tuple[str, ...] | None = None
        problem = ""
        try:
            if deployment.in_docker():
                raise HelperUnavailable("no helper in a container")  # its socket is not tried
            entries = (
                await helper_access.helper_client().journal(unit, level=level, lines=lines)
            ).lines[-hc.JOURNAL_MAX_LINES :]
        except HelperUnavailable:
            problem = helper_access.absent_words()
        except HelperRefused as refused:
            problem = f"The helper could not read the log ({refused.code})."
        content = logs_content(
            unit=unit, level=level, lines=lines, entries=entries, problem=problem, error=error
        )
        return admin_page(request, "logs", content, status=422 if error else 200)

    def routes(self) -> list[web.RouteDef]:
        return []
