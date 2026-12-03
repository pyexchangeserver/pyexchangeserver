"""The Maintenance tab of one account (htpy): the three repair tools, each a dry run first."""

from __future__ import annotations

from datetime import datetime

from htpy import Element, a, div, form, h2, p

from ....adminops.accounts import UserDetail
from ....adminops.jobs import JobView
from .jobs_views import job_path
from .ui import banner, csrf, submit, text_field
from .users_views import tab_head, user_path


def _tool(
    detail: UserDetail, token: str, kind: str, title: str, words: str, *fields: Element
) -> Element:
    return form(
        ".admin-card.admin-form",
        method="post",
        action=user_path(detail.row.id, f"/maintenance/{kind}/dry-run"),
    )[
        h2[title],
        csrf(token),
        p[words],
        *fields,
        p(".admin-note")[
            "Start with a dry run: it counts what would change and writes nothing. You are "
            "shown the numbers and then asked to apply them."
        ],
        submit("Dry run"),
    ]


def maintenance_content(
    *,
    detail: UserDetail,
    csrf_token: str,
    now: datetime,
    jobs: list[JobView],
    notice: str | None = None,
    error: str | None = None,
    values: dict[str, str] | None = None,
) -> Element:
    values = values or {}
    mine = [j for j in jobs if j.target_id == detail.row.id][:5]
    return div(".admin-page")[
        tab_head(detail.row, "maintenance"),
        banner(notice),
        banner(error, error=True),
        _tool(
            detail,
            csrf_token,
            "empty-mailbox",
            "Empty the mailbox",
            "Deletes every item created before the time below, in every folder, with its "
            "attachments, and the folders the person made that are left empty. Nothing is "
            "sent to anyone. Their phones and computers start syncing again from the "
            "beginning. It cannot be undone.",
            text_field(
                "before",
                "Delete everything created before (UTC)",
                values.get("before", f"{now:%Y-%m-%d %H:%M}"),
                hint="Like 2026-10-16 12:00. Items that arrive later are never touched.",
                required=True,
                maxlength=40,
            ),
        ),
        _tool(
            detail,
            csrf_token,
            "reparse-mail",
            "Read received mail again",
            "Re-reads the stored copy of received mail and fixes attachments, previews and "
            "bodies that an older version of the server got wrong. A changed message is "
            "sent to their devices once. Up to 1000 changed messages per run.",
        ),
        _tool(
            detail,
            csrf_token,
            "repair-all-day",
            "Repair all-day events",
            "Rewrites all-day events that a Mac made before the date model as the dates "
            "they stand for. Each repaired event is sent to their devices once.",
        ),
        div(".admin-card")[
            h2["Recent jobs for this account"],
            *[p[a(href=job_path(j.id))[f"{j.title}: {j.state}"]] for j in mine],
        ]
        if mine
        else None,
    ]
