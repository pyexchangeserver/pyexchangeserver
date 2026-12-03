"""The Audit log panel's page (htpy). Every field of a row is outside text: it is a child, so it
is escaped, and the detail is capped."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from htpy import Element, a, div, form, h2, p, span, table, tbody, td, th, thead, tr

from ....adminops.audit import Verification
from ...core.dates import long_date
from .model import AuditRecord
from .ui import banner, choice, submit, text_field
from .views import page_head

AUDIT_PATH = "/admin/audit"
EXPORT_PATH = "/admin/audit/export.csv"
DETAIL_SHOWN = 300


def query_string(values: dict[str, str], page: int = 1) -> str:
    wanted = {**values, "page": str(page)}
    return urlencode({k: v for k, v in wanted.items() if v and v != "1"})


def audit_content(
    *,
    rows: Sequence[AuditRecord],
    total: int,
    actions: Sequence[str],
    values: dict[str, str],
    page: int,
    per_page: int,
    zone: ZoneInfo,
    clock: str,
    verification: Verification | None = None,
    anchors_read: bool = False,
    error: str | None = None,
) -> Element:
    pages = max(1, -(-total // per_page))
    return div(".admin-page")[
        page_head(
            "Audit log",
            "Everything done in the admin, newest first. Each row is chained to the one "
            "before it, so a change or a removed row shows when you check the chain.",
        ),
        banner(error, error=True),
        _verdict(verification, anchors_read),
        div(".admin-card")[
            form(".admin-filter", method="get", action=AUDIT_PATH)[
                choice(
                    "action",
                    "What was done",
                    [("", "Anything"), *[(name, name) for name in actions]],
                    values.get("action", ""),
                ),
                text_field("actor", "Who", values.get("actor", ""), maxlength=100),
                text_field("since", "From (YYYY-MM-DD)", values.get("since", ""), maxlength=10),
                text_field("until", "Until (YYYY-MM-DD)", values.get("until", ""), maxlength=10),
                submit("Filter"),
                a(".button", href=f"{EXPORT_PATH}?{query_string(values)}")["Download as CSV"],
                a(".button", href=f"{AUDIT_PATH}?{query_string({**values, 'verify': '1'})}")[
                    "Check the chain"
                ],
            ],
            p(".admin-note")[f"{total} row(s) match."],
            div(".admin-table-scroll")[
                table(".admin-table")[
                    thead[
                        tr[
                            [
                                th(scope="col")[h]
                                for h in ("When", "Who", "From", "What", "About", "Details")
                            ]
                        ]
                    ],
                    tbody[[_row(r, zone, clock) for r in rows]],
                ]
            ]
            if rows
            else None,
            div(".admin-pager")[
                a(href=f"{AUDIT_PATH}?{query_string(values, page - 1)}")["Newer"]
                if page > 1
                else None,
                span[f"Page {page} of {pages}"] if pages > 1 else None,
                a(href=f"{AUDIT_PATH}?{query_string(values, page + 1)}")["Older"]
                if page < pages
                else None,
            ],
        ],
    ]


def _verdict(verification: Verification | None, anchors_read: bool) -> Element | None:
    if verification is None:
        return None
    if not verification.ok:
        anchored = "anchored" in verification.reason
        return div(".admin-card.admin-danger")[
            h2["The log does not match its copies" if anchored else "The chain is broken"],
            p[
                f"Row {verification.bad_id} does not fit: {verification.reason}. "
                f"{verification.checked} row(s) before it are fine. Someone may have edited the "
                "database; the journal keeps a separate copy of every row "
                "(logger pyexchangeserver.admin.audit)."
            ],
            _limits(verification, anchors_read),
        ]
    return div(".admin-card")[
        h2["The chain holds"],
        p[
            f"All {verification.checked} row(s) were checked from the first one: none was "
            "changed, removed or reordered."
        ],
        _anchor_line(verification, anchors_read),
        _limits(verification, anchors_read),
    ]


def _anchor_line(verification: Verification, anchors_read: bool) -> Element:
    if not anchors_read:
        return p(".admin-note")[
            "The copies kept outside the database could not be read (the helper is not "
            "running), so only the chain was checked."
        ]
    if verification.anchors_checked == 0:
        return p(".admin-note")["The helper holds no copies yet, so only the chain was checked."]
    return p[
        f"{verification.anchors_checked} row(s) were also compared with the copies the root "
        f"helper keeps outside the database; the newest is row {verification.last_anchored_id}. "
        "All of them match."
    ]


def _limits(verification: Verification, anchors_read: bool) -> Element:
    proves = (
        "What this proves: every row fits the one before it, and every row the helper has a copy "
        "of is still there with the same content."
        if anchors_read and verification.anchors_checked
        else "What this proves: every row fits the one before it. That finds accidents, not a "
        "careful rewrite: whoever can write the database can recompute the chain."
    )
    return p(".admin-note")[
        proves,
        " What it does not prove: rows after the newest copy are covered by the chain only, "
        "so the last few rows could have been cut off; and it cannot say a row was true "
        "when written, only that it was not changed afterwards.",
    ]


def _row(record: AuditRecord, zone: ZoneInfo, clock: str) -> Element:
    detail = (
        record.detail if len(record.detail) <= DETAIL_SHOWN else record.detail[:DETAIL_SHOWN] + "…"
    )
    return tr[
        td[long_date(record.at, zone, clock=clock)],
        td[record.actor],
        td[record.ip],
        td[record.action],
        td[record.target],
        td(".admin-detail")[detail if detail != "{}" else ""],
    ]
