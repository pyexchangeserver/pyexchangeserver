"""The Sharing tab of one account (htpy): delegates and folder permissions. Addresses and names
are escaped like any text; nothing from an item is shown."""

from __future__ import annotations

from collections.abc import Sequence

from htpy import (
    Element,
    div,
    form,
    h2,
    label,
    option,
    p,
    select,
    span,
    table,
    tbody,
    td,
    th,
    thead,
    tr,
)
from htpy import input as html_input

from ....adminops.accounts import UserDetail
from ....adminops.sharing import Candidate, DelegateRow, PermissionRow
from ....store.permissions import DEFAULT_GRANTEE
from .ui import banner, csrf, submit
from .users_views import tab_head, user_path

FLAGS = (
    ("send_on_behalf", "Can send mail as them (From is them, shown as sent by the delegate)"),
    ("view_private", "Can see items they marked private"),
    ("receive_copies", "Gets copies of their meeting messages"),
)


def _flag_boxes(values: dict[str, bool], prefix: str) -> Element:
    return div(".admin-flags")[
        [
            label(for_=f"{prefix}-{name}")[
                html_input(
                    f"#{prefix}-{name}", type="checkbox", name=name, checked=values.get(name, False)
                ),
                " ",
                text,
            ]
            for name, text in FLAGS
        ]
    ]


def _flags_of(row: DelegateRow) -> dict[str, bool]:
    return {
        "send_on_behalf": row.can_send_on_behalf,
        "view_private": row.view_private_items,
        "receive_copies": row.receive_copies,
        "impersonate": row.can_impersonate,
    }


def _pick(name: str, ident: str, title: str, choices: Sequence[tuple[str, str]]) -> Element:
    return div(".field")[
        label(for_=ident)[title],
        select(f"#{ident}", name=name, required=True)[
            [option(value=value)[text] for value, text in choices]
        ],
    ]


def sharing_content(
    *,
    detail: UserDetail,
    delegates: Sequence[DelegateRow],
    candidates: Sequence[Candidate],
    permissions: Sequence[PermissionRow],
    folders: Sequence[str],
    people: Sequence[Candidate],
    roles: Sequence[str],
    csrf_token: str,
    notice: str | None = None,
    error: str | None = None,
) -> Element:
    row = detail.row

    def post(tail: str) -> str:
        return user_path(row.id, f"/sharing/{tail}")

    delegate_cards = [
        div(".admin-card")[
            h2["Delegates"],
            p(".admin-note")[
                "A delegate is another account that may work in this mailbox. What they can do "
                "in each folder is set below, under Folder permissions. Removing a delegate "
                "takes effect at once; their folder permissions stay until you change them."
            ],
            table(".admin-table")[
                thead[tr[[th(scope="col")[h] for h in ("Delegate", "Can do", "")]]],
                tbody[
                    [
                        tr[
                            td[d.address, span(".admin-hint")[f" {d.display_name}"]],
                            td[
                                form(".admin-form", method="post", action=post("delegates"))[
                                    csrf(csrf_token),
                                    html_input(type="hidden", name="grantee", value=str(d.user_id)),
                                    _flag_boxes(_flags_of(d), f"d{d.user_id}"),
                                    submit("Save"),
                                ]
                            ],
                            td[
                                form(
                                    ".admin-inline", method="post", action=post("delegates/remove")
                                )[
                                    csrf(csrf_token),
                                    html_input(type="hidden", name="grantee", value=str(d.user_id)),
                                    submit("Remove", danger=True),
                                ]
                            ],
                        ]
                        for d in delegates
                    ]
                ],
            ]
            if delegates
            else p(".admin-note")["No delegates."],
        ],
        form(".admin-card.admin-form", method="post", action=post("delegates"))[
            h2["Add a delegate"],
            csrf(csrf_token),
            _pick(
                "grantee",
                "f-grantee",
                "Account",
                [(str(c.user_id), f"{c.address} {c.display_name}".strip()) for c in candidates],
            )
            if candidates
            else p(".admin-note")["There is no other active account to add."],
            _flag_boxes({"send_on_behalf": True}, "new"),
            submit("Add the delegate", primary=True) if candidates else None,
        ],
    ]
    permission_card = div(".admin-card")[
        h2["Folder permissions"],
        p(".admin-note")[
            "What each person may do in a folder: None, Reviewer (read), Author, Editor, Owner "
            "and the roles between. Default is everyone else on this server. A change applies "
            "at once and is not sent to anyone."
        ],
        table(".admin-table")[
            thead[tr[[th(scope="col")[h] for h in ("Folder", "Who", "May")]]],
            tbody[
                [
                    tr[
                        td[r.folder],
                        td["Default (everyone)" if r.grantee == DEFAULT_GRANTEE else r.grantee],
                        td[r.role],
                    ]
                    for r in permissions
                ]
            ],
        ]
        if permissions
        else p(".admin-note")["This mailbox has no shareable folders."],
        form(".admin-form", method="post", action=post("permissions"))[
            csrf(csrf_token),
            _pick("folder", "f-folder", "Folder", [(f, f) for f in folders]),
            _pick(
                "grantee",
                "f-pgrantee",
                "For",
                [
                    (DEFAULT_GRANTEE, "Default (everyone)"),
                    *[(c.address, c.address) for c in people],
                ],
            ),
            _pick("role", "f-role", "May", [(r, r) for r in roles]),
            submit("Set the permission", primary=True),
        ]
        if folders
        else None,
    ]
    return div(".admin-page")[
        tab_head(row, "sharing"),
        banner(notice),
        banner(error, error=True),
        *delegate_cards,
        permission_card,
    ]
