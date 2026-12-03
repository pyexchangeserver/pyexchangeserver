"""The Mail queue panel's page (htpy). Addresses and the error text come from outside: they go in as
children, which htpy escapes. No message content is ever passed to this module."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from htpy import Element, a, div, form, p, span, table, tbody, td, th, thead, tr
from htpy import input as html_input

from ....adminops.queue import STATES, QueuePage, QueueRow
from ...core.dates import long_date
from .ui import banner, csrf, submit
from .views import page_head

QUEUE_PATH = "/admin/queue"
TITLES = {
    "queued": "Waiting",
    "sending": "Sending",
    "failed": "Failed",
    "sent": "Sent",
    "composing": "Being composed",
    "scheduled": "Scheduled",
}
STATE_WORDS = {
    "queued": "Waiting for delivery",
    "sending": "Being sent",
    "failed": "Failed",
    "sent": "Sent",
    "composing": "Being composed by a mail rule",
    "scheduled": "Held until its time (send later): goes out at the time shown",
}


def queue_query(state: str, page: int) -> str:
    wanted = {"state": state, "page": str(page)}
    return urlencode({k: v for k, v in wanted.items() if v and v not in ("queued", "1")})


def _tabs(state: str, counts: dict[str, int]) -> Element:
    return div(".admin-tabs")[
        [
            a(
                ".admin-tab.admin-tab-active" if name == state else ".admin-tab",
                href=f"{QUEUE_PATH}?{queue_query(name, 1)}".rstrip("?"),
                aria_current="page" if name == state else None,
            )[f"{TITLES.get(name, name)} ({counts.get(name, 0)})"]
            for name in STATES
        ]
    ]


def _actions(row: QueueRow, csrf_token: str, state: str) -> Element | None:
    if not row.actionable:
        return None
    hidden = [csrf(csrf_token), html_input(type="hidden", name="state", value=state)]
    return div(".admin-actions")[
        form(".admin-inline-form", method="post", action=f"{QUEUE_PATH}/{row.id}/retry")[
            *hidden, submit("Retry now")
        ],
        form(".admin-inline-form", method="post", action=f"{QUEUE_PATH}/{row.id}/remove")[
            *hidden, submit("Remove", danger=True)
        ],
    ]


def _row(row: QueueRow, csrf_token: str, state: str, zone: ZoneInfo, clock: str) -> Element:
    return tr[
        td[f"#{row.id}"],
        td[
            span(".admin-alias")[row.sender or "(empty sender)"],
            p(".admin-note")["to ", ", ".join(row.recipients)]
            if row.recipients
            else p(".admin-note")[
                "scheduled by the user: the message and its recipients are not shown"
                if row.state == "scheduled"
                else "no recipients yet"
            ],
            p(".admin-note")[f"and {row.more_recipients} more"] if row.more_recipients else None,
        ],
        td[STATE_WORDS.get(row.state, row.state)],
        td[str(row.attempts)],
        td[long_date(row.next_attempt_at, zone, clock=clock) if row.next_attempt_at else "-"],
        td(".admin-queue-error")[row.last_error or "-"],
        td[_actions(row, csrf_token, state)],
    ]


def queue_content(
    *,
    page: QueuePage,
    state: str,
    number: int,
    per_page: int,
    csrf_token: str,
    zone: ZoneInfo,
    clock: str,
    notice: str | None = None,
    error: str | None = None,
) -> Element:
    pages = max(1, -(-page.total // per_page))
    rows: Sequence[QueueRow] = page.rows
    return div(".admin-page")[
        page_head(
            "Mail queue",
            "Outgoing mail on its way. Only the envelope and the delivery error are shown, "
            "never a subject or a body.",
        ),
        banner(notice),
        banner(error, error=True),
        div(".admin-card")[
            _tabs(state, page.counts),
            p(".admin-note")[
                "A message waiting for a later attempt can be retried now or removed. One that "
                "the relay is sending, or is about to send, cannot be touched. Removing it "
                "fails it and frees its stored copy; the sender is not told."
            ],
            div(".admin-table-scroll")[
                table(".admin-table")[
                    thead[
                        tr[
                            [
                                th(scope="col")[h]
                                for h in (
                                    "No.",
                                    "From and to",
                                    "State",
                                    "Attempts",
                                    "Next attempt",
                                    "Last error",
                                    "",
                                )
                            ]
                        ]
                    ],
                    tbody[[_row(r, csrf_token, state, zone, clock) for r in rows]],
                ]
            ]
            if rows
            else p(".admin-note")["Nothing here."],
            div(".admin-pager")[
                a(href=f"{QUEUE_PATH}?{queue_query(state, number - 1)}".rstrip("?"))["Previous"]
                if number > 1
                else None,
                span[f"Page {number} of {pages}"] if pages > 1 else None,
                a(href=f"{QUEUE_PATH}?{queue_query(state, number + 1)}")["Next"]
                if number < pages
                else None,
            ],
        ],
    ]
