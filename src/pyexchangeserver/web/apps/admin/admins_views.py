"""The Admins panel's page (htpy). Names and addresses are children, so htpy escapes them."""

from __future__ import annotations

from htpy import Element, div, form, h2, label, li, option, p, select, span, ul
from htpy import input as html_input

from .admins_model import AdminRow, Candidate
from .ui import banner, csrf, submit
from .views import page_head

ADMINS_PATH = "/admin/admins"


def _picker(name: str, candidates: tuple[Candidate, ...]) -> Element:
    return div(".field")[
        label(for_=f"pick-{name}")["Pick an account"],
        select(f"#pick-{name}", name="user_id", required=True)[
            option(value="")["Choose..."],
            [
                option(value=str(c.id))[
                    f"{c.address}"
                    + (
                        f" ({c.display_name})"
                        if c.display_name and c.display_name != c.address
                        else ""
                    )
                ]
                for c in candidates
            ],
        ],
    ]


def admins_content(
    *,
    admins: tuple[AdminRow, ...],
    candidates: tuple[Candidate, ...],
    csrf_token: str,
    viewer_id: int,
    notice: str | None = None,
    error: str | None = None,
) -> Element:
    return div(".admin-page")[
        page_head(
            "Admins",
            "Admins can change anything here. Each needs two-step sign-in, so a stolen "
            "password alone is not enough.",
        ),
        banner(notice),
        banner(error, error=True),
        div(".admin-card")[
            h2["Who is an admin"],
            ul(".admin-facts")[
                [
                    li[
                        span(".admin-alias")[row.address],
                        span(".admin-badges")[
                            span(".admin-badge.admin-badge-admin")["You"]
                            if row.id == viewer_id
                            else None,
                            span(".admin-badge.admin-badge-off")["Disabled"]
                            if not row.is_active
                            else None,
                            span(".admin-badge")["Two-step on" if row.two_step else "No two-step"],
                        ],
                        form(".admin-inline", method="post", action=f"{ADMINS_PATH}/revoke")[
                            csrf(csrf_token),
                            html_input(type="hidden", name="user_id", value=str(row.id)),
                            submit("Take the role away", danger=True),
                        ],
                    ]
                    for row in admins
                ]
            ],
            p(".admin-note")[
                "Taking the role away signs that person out of the admin at once. The last "
                "active admin cannot be removed: make someone else admin first."
            ],
        ],
        div(".admin-grid")[
            form(".admin-card.admin-form", method="post", action=f"{ADMINS_PATH}/grant")[
                h2["Make someone an admin"],
                csrf(csrf_token),
                _picker("grant", candidates),
                p(".admin-note")[
                    "Only real accounts that can sign in and have two-step turned on are listed. "
                    "Everyone who is already an admin is told by a message in their Inbox."
                ]
                if candidates
                else p(".admin-note")[
                    "No account can be made admin yet: it must be a person's mailbox, enabled, "
                    "with two-step sign-in turned on (in webmail Settings)."
                ],
                submit("Make admin", primary=True) if candidates else None,
            ],
            form(".admin-card.admin-form", method="post", action=f"{ADMINS_PATH}/transfer")[
                h2["Hand your role over"],
                csrf(csrf_token),
                _picker("transfer", candidates),
                p(".admin-note")[
                    "They become admin and you stop being one, in one step. You are taken out of "
                    "the admin right away."
                ],
                submit("Hand over my role", danger=True) if candidates else None,
            ],
        ],
    ]
