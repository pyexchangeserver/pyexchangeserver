"""The Anti-spam panel's page (htpy). The rspamd answer is another process's text: it reaches this
module only as numbers and short strings (:func:`rspamd.parse_stats`) and is a child here, so htpy
escapes it."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from htpy import Element, a, code, div, form, h2, li, p, pre, span, ul

from ....adminops import deployment
from ....adminops.settings import Pending
from ....rspamd import RspamdStats
from . import settings_views as sv
from .ui import banner, csrf, submit
from .views import page_head

ANTISPAM_PATH = "/admin/antispam"

DOCKER_MISSING = (
    "Docker is not installed on this machine, and rspamd runs in Docker. Mail works without "
    "spam filtering. To add it, install Docker (https://docs.docker.com/engine/install/), "
    "then come back and turn it on here."
)


def _duration(seconds: int) -> str:
    days, rest = divmod(seconds, 86400)
    hours = rest // 3600
    return f"{days} d {hours} h" if days else f"{hours} h {rest % 3600 // 60} min"


def stats_card(stats: RspamdStats | None, *, reachable_tried: bool) -> Element | None:
    if not reachable_tried:
        return None
    if stats is None:
        return div(".admin-card")[
            h2["Statistics"],
            p(".admin-note")[
                "rspamd did not answer the statistics request. Mail is still delivered "
                "(the filter fails open); look at the Health and Logs pages."
            ],
        ]
    return div(".admin-card")[
        h2["Statistics"],
        div(".admin-counts")[
            [
                p[span(".admin-count-value")[f"{value:,}"], " ", span(".admin-note")[label]]
                for label, value in (
                    ("messages checked", stats.scanned),
                    ("spam", stats.spam),
                    ("not spam", stats.ham),
                    ("learned from Junk moves", stats.learned),
                )
            ]
        ],
        ul(".admin-facts")[
            [
                li[span(".admin-alias")[name], " ", span(".admin-note")[f"{n:,}"]]
                for name, n in stats.actions
            ]
        ]
        if stats.actions
        else None,
        p(".admin-note")[
            f"rspamd {stats.version}" if stats.version else "rspamd",
            f", running for {_duration(stats.uptime_seconds)}" if stats.uptime_seconds else "",
            ".",
        ],
    ]


def operation_card(state: str, message: str, *, poll: bool) -> Element | None:
    if state == "idle":
        return None
    attrs: dict[str, str] = (
        {"hx_get": f"{ANTISPAM_PATH}/progress", "hx_trigger": "every 3s", "hx_swap": "outerHTML"}
        if poll and state == "running"
        else {}
    )
    heading = {"running": "Working on it", "done": "Done", "failed": "It did not work"}[state]
    return div(".admin-card.admin-outcome", {"data-state": state}, id="antispam-op", **attrs)[
        h2[heading],
        p[message],
        p(".admin-note")["This can take a few minutes the first time."]
        if state == "running"
        else None,
    ]


def status_card(
    *,
    csrf_token: str,
    running_url: str | None,
    env_set: bool,
    managed: bool,
    container: str,
    helper_present: bool,
    helper_problem: str,
    docker: bool | None,
    busy: bool,
) -> Element:
    on = running_url is not None
    return div(".admin-card")[
        h2["Spam filtering"],
        p[
            span(".admin-badge.admin-badge-admin")["On"] if on else span(".admin-badge")["Off"],
            " ",
            f"Incoming mail is scored by rspamd at {running_url}."
            if on and running_url
            else "Incoming mail is not filtered for spam.",
        ],
        p(".admin-note")[f"The container says: {container}."] if container else None,
        p(".admin-note")[
            "rspamd is set up in the env file, so it is shown here read-only. Change it there."
        ]
        if env_set
        else None,
        None
        if env_set
        else (
            _controls(csrf_token, on or managed, busy)
            if helper_present and docker is not False
            else div[
                p[DOCKER_MISSING if docker is False else helper_problem],
                p["To start rspamd by hand, run on the server:"] if docker is not False else None,
                pre(".admin-command")[code[deployment.rspamd_command()]]
                if docker is not False
                else None,
                p(".admin-note")[
                    "Then tell the server where it is: put "
                    "PYEXCHANGE_RSPAMD_URL=http://rspamd:11333 and "
                    "PYEXCHANGE_RSPAMD_PASSWORD=<the password in .env> in pyexchange.env next to "
                    "compose.yaml, and run docker compose up -d (docs/install-docker.md)."
                ]
                if deployment.in_docker() and docker is not False
                else None,
            ]
        ),
    ]


def _controls(csrf_token: str, on: bool, busy: bool) -> Element:
    if busy:
        return p(".admin-note")["A change is being made. Wait for it to finish."]
    if on:
        return form(".admin-inline-form", method="post", action=f"{ANTISPAM_PATH}/disable")[
            csrf(csrf_token),
            submit("Turn spam filtering off", danger=True),
            span(".admin-hint")["Stops rspamd and restarts the server without it."],
        ]
    return form(".admin-inline-form", method="post", action=f"{ANTISPAM_PATH}/enable")[
        csrf(csrf_token),
        submit("Turn spam filtering on", primary=True),
        span(".admin-hint")[
            "Starts rspamd (in Docker, on this machine only), then restarts the server to use it."
        ],
    ]


def antispam_content(
    *,
    csrf_token: str,
    status: Element,
    operation: Element | None,
    stats: Element | None,
    pending: Sequence[Pending],
    helper_present: bool,
    helper_problem: str,
    restart_busy: bool,
    stored: Mapping[str, str],
    running: Mapping[str, str],
    locked: Mapping[str, str],
    typed: Mapping[str, str] | None = None,
    errors: Mapping[str, str] | None = None,
    notice: str | None = None,
    error: str | None = None,
) -> Element:
    return div(".admin-page")[
        page_head(
            "Anti-spam",
            "Spam filtering with rspamd, and the two front-door rules that go with it.",
        ),
        banner(notice),
        banner(error, error=True),
        operation,
        status,
        sv.pending_card(
            pending, csrf_token=csrf_token, helper_present=helper_present, restart_busy=restart_busy
        )
        if pending
        else None,
        sv.no_helper_card(helper_problem) if pending and not helper_present else None,
        stats,
        form(".admin-card.admin-form", method="post", action=f"{ANTISPAM_PATH}/settings")[
            csrf(csrf_token),
            h2["Greylisting and HELO"],
            p(".admin-note")[
                "Greylisting asks a sender we have not met to try again later, which most spam "
                "software never does. It only works while rspamd is on. The HELO rule refuses "
                "a stranger who claims to be this server. Changes wait for an apply."
            ],
            *sv.fields_for(
                sv.ANTISPAM_KEYS,
                stored=stored,
                running=running,
                locked=locked,
                typed=typed,
                errors=errors,
            ),
            submit("Save", primary=True),
            a(href="/admin/settings")["All settings"],
        ],
    ]
