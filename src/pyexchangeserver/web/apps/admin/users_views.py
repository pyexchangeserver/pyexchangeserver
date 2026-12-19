"""The Users panel's pages (htpy). Names, addresses and every other text from outside go in as
children or attribute values, so htpy escapes them; nothing here builds markup from text."""

from __future__ import annotations

from collections.abc import Sequence
from urllib.parse import urlencode

from htpy import (
    Element,
    Node,
    a,
    div,
    form,
    h1,
    h2,
    li,
    nav,
    p,
    span,
    strong,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
    ul,
)
from htpy import input as html_input

from ....adminops import passwords
from ....adminops.accounts import KIND_NO_LOGIN, KIND_ROOM, KIND_USER, UserDetail, UserRow
from ...core.components.icons import icon
from .ui import address_field, banner, choice, csrf, size_text, submit, text_field
from .views import page_head

USERS_PATH = "/admin/users"
STATES = [
    ("all", "Everyone"),
    ("active", "Can sign in"),
    ("disabled", "Disabled"),
    ("admin", "Admins"),
]
KIND_FILTER = [("all", "Any mailbox"), (KIND_USER, "People"), (KIND_ROOM, "Rooms")]


def user_path(user_id: int, tail: str = "") -> str:
    return f"{USERS_PATH}/{user_id}{tail}"


#: The tabs of one account's pages: (slug, path tail, title).
TABS = (
    ("overview", "", "Overview"),
    ("access", "/access", "Access"),
    ("sharing", "/sharing", "Sharing"),
    ("maintenance", "/maintenance", "Maintenance"),
)


def tab_strip(user_id: int, active: str) -> Element:
    return nav(".admin-tabs", aria_label="This account")[
        [
            a(
                ".admin-tab.admin-tab-active" if slug == active else ".admin-tab",
                href=user_path(user_id, tail),
                aria_current="page" if slug == active else None,
            )[title]
            for slug, tail, title in TABS
        ]
    ]


def tab_head(row: UserRow, active: str) -> Element:
    """The top of every page of one account: back link, address, badges, the tabs."""
    return div(".admin-head")[
        a(".admin-back", href=USERS_PATH)["All users"],
        h1[strong[row.address], _badges(row)],
        p(".admin-lead")[row.display_name],
        tab_strip(row.id, active),
    ]


def _badges(row: UserRow) -> Node:
    return span(".admin-badges")[
        span(".admin-badge.admin-badge-admin")["Admin"] if row.is_admin else None,
        span(".admin-badge.admin-badge-off")["Disabled"] if not row.is_active else None,
        span(".admin-badge")["Room"] if row.mailbox_type == "Room" else None,
    ]


def list_query(q: str, state: str, kind: str, page: int) -> str:
    wanted = {"q": q, "state": state, "kind": kind, "page": str(page)}
    return urlencode({k: v for k, v in wanted.items() if v and v not in ("all", "1")})


def users_content(
    *,
    rows: Sequence[UserRow],
    total: int,
    q: str,
    state: str,
    kind: str,
    page: int,
    per_page: int,
    notice: str | None = None,
) -> Element:
    pages = max(1, -(-total // per_page))
    return div(".admin-page")[
        div(".admin-page-title")[
            page_head(
                "Users",
                "Manage mailboxes and access. Only counts and sizes are shown, never mail.",
            ),
            a(".button.button-primary", href=f"{USERS_PATH}/new")[icon("plus"), "New account"],
        ],
        banner(notice),
        div(".admin-card")[
            form(".admin-filter", method="get", action=USERS_PATH)[
                text_field("q", "Name, address or alias", q, kind="search"),
                choice("state", "Show", STATES, state),
                choice("kind", "Mailbox", KIND_FILTER, kind),
                submit("Search"),
                a(".button", href=USERS_PATH)["Clear"]
                if q or state != "all" or kind != "all"
                else None,
            ],
            p(".admin-note")[f"{total} accounts" if total != 1 else "1 account"]
            if total
            else p(".admin-note")["No account matches."],
            table(".admin-table.admin-directory")[
                thead[
                    tr[
                        [
                            th(scope="col")[h]
                            for h in ("Account", "Name", "Items", "Size", "Aliases")
                        ]
                    ]
                ],
                tbody[
                    [
                        tr[
                            td(".admin-cell-main")[
                                a(href=user_path(row.id))[row.address], _badges(row)
                            ],
                            td(data_label="Name")[row.display_name],
                            td(data_label="Items")[str(row.items)],
                            td(data_label="Size")[size_text(row.size)],
                            td(data_label="Aliases")[str(row.aliases)],
                        ]
                        for row in rows
                    ]
                ],
            ]
            if rows
            else None,
            div(".admin-pager")[
                a(href=f"{USERS_PATH}?{list_query(q, state, kind, page - 1)}")["Previous"]
                if page > 1
                else None,
                span[f"Page {page} of {pages}"] if pages > 1 else None,
                a(href=f"{USERS_PATH}?{list_query(q, state, kind, page + 1)}")["Next"]
                if page < pages
                else None,
            ],
        ],
    ]


KIND_CHOICES = [
    (KIND_USER, "A person (signs in with a password)"),
    (KIND_ROOM, "A room (people book it; nobody signs in)"),
    (KIND_NO_LOGIN, "A mailbox that only receives mail (nobody signs in)"),
]


def _address_input(
    name: str, title: str, value: str, domains: Sequence[str], hint: str = ""
) -> Element:
    """The domain picker; a plain address box only on a server that has no mail domain yet."""
    if domains:
        return address_field(name, title, value, domains, hint=hint)
    return text_field(name, title, value, required=True, kind="email", maxlength=254, hint=hint)


def new_content(
    *,
    csrf_token: str,
    values: dict[str, str],
    error: str | None = None,
    policy_hint: str,
    domains: Sequence[str] = (),
) -> Element:
    return div(".admin-page")[
        page_head("New account", "The address must be in one of this server's mail domains."),
        banner(error, error=True),
        form(".admin-card.admin-form.admin-new-account", method="post", action=USERS_PATH)[
            csrf(csrf_token),
            choice("kind", "What kind of mailbox", KIND_CHOICES, values.get("kind", KIND_USER)),
            _address_input("address", "Email address", values.get("address", ""), domains),
            text_field(
                "display_name",
                "Name shown to others",
                values.get("display_name", ""),
                maxlength=256,
            ),
            text_field("given_name", "First name", values.get("given_name", ""), maxlength=128),
            text_field("surname", "Last name", values.get("surname", ""), maxlength=128),
            text_field(
                "password",
                "Password (people only)",
                values.get("password", ""),
                hint=policy_hint,
                autocomplete="new-password",
                maxlength=1024,
            ),
            div(".admin-actions")[
                submit("Create the account", primary=True),
                html_input(
                    ".button", type="submit", name="generate", value="Make a password for me"
                ),
                a(".button", href=USERS_PATH)["Cancel"],
            ],
            p(".admin-note")[
                "Rooms and receive-only mailboxes get a random password nobody sees. "
                "The very first account on a new server becomes its admin."
            ],
        ],
    ]


def _count_line(detail: UserDetail) -> str:
    kinds = ("mail", "calendar", "contacts", "tasks", "notes", "other")
    parts = [f"{detail.by_kind[k]} {k}" for k in kinds if detail.by_kind.get(k)]
    return ", ".join(parts) or "empty"


def detail_content(
    *,
    detail: UserDetail,
    csrf_token: str,
    notice: str | None = None,
    error: str | None = None,
    sections: Sequence[Node] = (),
    values: dict[str, str] | None = None,
    viewer_id: int = 0,
    warning: str | None = None,
    error_link: tuple[str, str] | None = None,
    domains: Sequence[str] = (),
) -> Element:
    row = detail.row
    values = values or {}
    return div(".admin-page")[
        tab_head(row, "overview"),
        banner(notice),
        banner(error, error=True, link=error_link),
        banner(warning),
        div(".admin-grid")[
            div(".admin-card")[
                h2["The mailbox"],
                ul(".admin-facts")[
                    li[f"{row.items} item(s), {size_text(row.size)}: {_count_line(detail)}"],
                    li[
                        f"{detail.devices} phone/computer(s) set up, "
                        f"{detail.web_sessions} web sign-in(s)"
                    ],
                    li[
                        f"{detail.delegates_of_them} delegate(s), {detail.rules} inbox rule(s), "
                        f"{detail.unsent} message(s) waiting to be sent"
                    ],
                    li["Two-step sign-in is on" if detail.two_step else "Two-step sign-in is off"],
                    li[f"Created {detail.created_at:%d %b %Y}"],
                ],
                p(".admin-note")["Mail itself is never shown here."],
            ],
            form(".admin-card.admin-form", method="post", action=user_path(row.id, "/names"))[
                h2["Names"],
                csrf(csrf_token),
                text_field(
                    "display_name",
                    "Name shown to others",
                    values.get("display_name", row.display_name),
                    maxlength=256,
                ),
                text_field(
                    "given_name",
                    "First name",
                    values.get("given_name", detail.given_name),
                    maxlength=128,
                ),
                text_field(
                    "surname", "Last name", values.get("surname", detail.surname), maxlength=128
                ),
                p(".admin-note")[
                    "The address and password do not change. Phones and Macs pick up a new name "
                    "by themselves."
                ],
                submit("Save the names", primary=True),
            ],
        ],
        alias_card(detail, csrf_token, values, domains),
        *access_sections(detail, csrf_token, values, viewer_id),
        *sections,
    ]


def alias_card(
    detail: UserDetail, csrf_token: str, values: dict[str, str], domains: Sequence[str] = ()
) -> Element:
    """The alias addresses: each can be removed, and a new one added."""
    row = detail.row
    return div(".admin-card")[
        h2["Other addresses (aliases)"],
        p(".admin-note")[
            "Mail sent to an alias arrives in this mailbox, and they can send as it. The alias "
            "must be in a domain whose mail comes to this server; we check the domain's MX record "
            "and warn if it points elsewhere."
        ],
        ul(".admin-facts")[
            [
                li[
                    span(".admin-alias")[alias],
                    form(
                        ".admin-inline",
                        method="post",
                        action=user_path(row.id, "/aliases/remove"),
                    )[
                        csrf(csrf_token),
                        html_input(type="hidden", name="alias", value=alias),
                        submit("Remove"),
                    ],
                ]
                for alias in detail.alias_addresses
            ]
        ]
        if detail.alias_addresses
        else p(".admin-note")["No aliases yet."],
        form(".admin-form", method="post", action=user_path(row.id, "/aliases"))[
            csrf(csrf_token),
            _address_input("alias", "New alias", values.get("alias", ""), domains),
            p(".admin-note")[
                "Removing an alias takes effect at once: mail to it is refused from then on."
            ],
            submit("Add the alias", primary=True),
        ],
    ]


def access_sections(
    detail: UserDetail, csrf_token: str, values: dict[str, str], viewer_id: int
) -> list[Node]:
    """The cards that change what the account can do: password, disable/enable, delete."""
    row = detail.row
    if row.id == viewer_id:
        return [
            div(".admin-card")[
                h2["This is you"],
                p[
                    "To avoid locking yourself out, you cannot reset, disable or delete "
                    "your own account here. ",
                    a(href="/settings/password")["Change your password in personal settings"],
                    " or ask another admin.",
                ],
            ]
        ]
    cards: list[Node] = [
        form(".admin-card.admin-form", method="post", action=user_path(row.id, "/password"))[
            h2["Reset the password"],
            csrf(csrf_token),
            text_field(
                "new_password",
                "New password",
                values.get("new_password", ""),
                autocomplete="new-password",
                maxlength=1024,
                hint=(
                    f"At least {passwords.MIN_LENGTH} characters, not part of the address, not a "
                    "common password."
                ),
            ),
            p(".admin-note")[
                "They are signed out of webmail at once and get a message in their Inbox "
                "saying you reset their password. This revokes all app passwords. "
                "With two-step sign-in on, they must create new app passwords in Settings. "
                "Give them the new account password yourself. It is shown only once."
            ],
            div(".admin-actions")[
                submit("Set this password", primary=True),
                html_input(
                    ".button", type="submit", name="generate", value="Make a password for me"
                ),
            ],
        ]
    ]
    if row.is_active:
        cards.append(
            form(".admin-card.admin-form", method="post", action=user_path(row.id, "/disable"))[
                h2["Disable the account"],
                csrf(csrf_token),
                p[
                    "They are signed out of webmail and cannot sign in anywhere again, on the web, "
                    "phone, Mac or by SMTP. Mail sent to them still arrives and waits in the "
                    "mailbox, nothing is lost. You can enable the account again at any time."
                ],
                submit("Disable the account", danger=True),
            ]
        )
    else:
        cards.append(
            form(".admin-card.admin-form", method="post", action=user_path(row.id, "/enable"))[
                h2["Enable the account"],
                csrf(csrf_token),
                p["They can sign in to webmail again with their current password."],
                submit("Enable the account", primary=True),
            ]
        )
        cards.append(
            form(
                ".admin-card.admin-form.admin-danger",
                method="post",
                action=user_path(row.id, "/delete"),
            )[
                h2["Delete the account for good"],
                csrf(csrf_token),
                p[
                    f"This removes the mailbox ({row.items} item(s), {size_text(row.size)}), "
                    f"{detail.devices} set-up device(s), {detail.delegates_of_them} + "
                    f"{detail.delegates_for_others} delegate grant(s), {detail.rules} inbox "
                    f"rule(s), {len(detail.alias_addresses)} alias(es) and the send queue "
                    f"({detail.unsent} message(s) never sent are dropped). It cannot be undone, "
                    "and nothing is sent to anyone. A very large mailbox can take minutes."
                ],
                text_field(
                    "confirm_address",
                    "Type the address to confirm",
                    "",
                    hint=f"Exactly: {row.address}",
                    required=True,
                    maxlength=320,
                ),
                submit("Delete for good", danger=True),
            ]
        )
    return cards
