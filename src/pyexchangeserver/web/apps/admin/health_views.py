"""The Health panel's page (htpy). For now the integrity checks only; the in-process checks and
the monitor's results come in a later bundle and go in beside this card."""

from __future__ import annotations

from collections.abc import Sequence
from zoneinfo import ZoneInfo

from htpy import Element, a, div, form, h2, label, li, p, span, ul
from htpy import input as html_input

from ....adminops.jobs import JobView
from ...core.dates import long_date
from .health_report import MonitorView, Report
from .jobs_views import job_card, job_path
from .ui import banner, csrf, submit
from .views import page_head

HEALTH_PATH = "/admin/health"

STATUS_WORDS = {"ok": "OK", "warn": "Look at this", "bad": "Needs attention", "info": "Info"}


def status_badge(status: str) -> Element:
    classes = {
        "ok": ".admin-badge.admin-badge-ok",
        "warn": ".admin-badge.admin-badge-warn",
        "bad": ".admin-badge.admin-badge-off",
        "info": ".admin-badge",
    }
    return span(classes.get(status, ".admin-badge"))[STATUS_WORDS.get(status, status)]


def checks_card(report: Report) -> Element:
    return div(".admin-card")[
        h2["Right now"],
        ul(".admin-facts")[
            [
                li[
                    status_badge(c.status),
                    " ",
                    span(".admin-status-title")[c.title],
                    ": ",
                    c.summary,
                ]
                for c in report.checks
            ]
        ],
    ]


def monitor_card(monitor: MonitorView, *, zone: ZoneInfo, clock: str) -> Element:
    body: list[Element | None] = []
    if not monitor.present:
        body.append(
            p[
                "The monitor's results come from the helper, which is not running here. "
                + (monitor.problem or "")
            ]
        )
    else:
        if monitor.active != "active":
            body.append(p["The monitor is not turned on. Turn it on from the Backups page."])
        elif monitor.last_run is None:
            body.append(p["The monitor is on but has not reported yet."])
        else:
            body.append(
                p[
                    status_badge(monitor.status),
                    " Last run ",
                    long_date(monitor.last_run, zone, clock=clock),
                    ".",
                ]
            )
        if monitor.failing:
            body.append(p["Failing checks:"])
            body.append(ul(".admin-facts")[[li[name] for name in monitor.failing]])
        elif monitor.active == "active" and monitor.last_run is not None:
            body.append(p(".admin-note")["No check is failing."])
        if monitor.services:
            body.append(
                ul(".admin-facts")[[li[f"{unit}: {state}"] for unit, state in monitor.services]]
            )
    return div(".admin-card")[h2["The monitor"], *body]


def health_content(
    *,
    csrf_token: str,
    jobs: Sequence[JobView],
    zone: ZoneInfo,
    clock: str,
    report: Report,
    error: str | None = None,
) -> Element:
    return div(".admin-page")[
        page_head(
            "Health",
            "How the server is doing now, what the monitor last found, and checks of the data "
            "it keeps.",
        ),
        banner(error, error=True),
        checks_card(report),
        monitor_card(report.monitor, zone=zone, clock=clock),
        div(".admin-card")[
            h2["Integrity checks"],
            p(".admin-note")[
                "Each check reads the database and changes nothing. One runs at a time, in the "
                "background, and the result stays here until the server restarts."
            ],
            form(".admin-form", method="post", action=f"{HEALTH_PATH}/check-folders")[
                csrf(csrf_token),
                p[
                    "Every mailbox has the folders a phone or Mac needs (Inbox, Calendar, "
                    "Contacts and the rest), once each."
                ],
                submit("Check the folders"),
            ],
            form(".admin-form", method="post", action=f"{HEALTH_PATH}/check-blobs")[
                csrf(csrf_token),
                p[
                    "Every stored message is counted, referred to and the right size. A deep "
                    "check reads every one again to prove its bytes: slower, and heavy on a "
                    "big server."
                ],
                label(".admin-deep", for_="f-deep")[
                    html_input("#f-deep", type="checkbox", name="deep"), "Deep"
                ],
                submit("Check the stored messages"),
            ],
        ],
        *[
            div[
                job_card(j, csrf_token=csrf_token, zone=zone, clock=clock),
                a(href=job_path(j.id))["Open"],
            ]
            for j in jobs
        ],
    ]
