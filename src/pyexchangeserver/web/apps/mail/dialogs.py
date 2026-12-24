"""Mail: the dialogs over the page (Move to..., folder name, confirmations).

Each is a centred card in a dimmed backdrop (``.dialog-*`` of ``shell.css``). htmx appends one to
``<body>`` (``hx-target="body" hx-swap="beforeend"``), a plain link shows the page with the dialog
on it; Cancel is a link that also closes the card in place (``components.js``). A dialog that asks
for text posts through htmx and, when the server refuses the answer (``422``), the card is replaced
by itself with the reason on it.
"""

from __future__ import annotations

from htpy import Element, Node, a, button, div, form, h2, input, label, li, option, p, select, ul

from ...core.components.dialog import confirm_dialog
from ...core.components.icons import icon
from ...core.security import CSRF_FIELD
from .model import FolderNode, Sidebar
from .views import ActionContext

#: Where the page goes after a folder was made, renamed, moved or deleted.
_STAY = "/mail"
#: How many subjects a delete card names, and how much of each.
_SUBJECTS_SHOWN = 3
_SUBJECT_SHOWN = 40


def _card(title: str, body: Node, *, form_attrs: dict[str, str] | None = None) -> Element:
    return div(".dialog-backdrop", data_dismissable=True)[
        form(
            ".dialog-card.dialog-card-wide",
            form_attrs or {},
            role="dialog",
            aria_modal="true",
            aria_labelledby="dialog-title",
        )[h2("#dialog-title")[title], body]
    ]


def _flat(nodes: tuple[FolderNode, ...], depth: int = 0) -> list[tuple[FolderNode, int]]:
    flat: list[tuple[FolderNode, int]] = []
    for node in nodes:
        flat.append((node, depth))
        flat += _flat(node.children, depth + 1)
    return flat


def move_dialog(
    sidebar: Sidebar, ctx: ActionContext, mids: str, *, exclude_fid: int | None = None
) -> Element:
    """ "Move to...": every folder a message may be filed in, as a button that posts the move."""
    destinations = [
        (node, 0)
        for node in sidebar.specials
        if node.role in (None, "inbox", "junk", "deleted") and node.fid != exclude_fid
    ] + [(node, depth + 1) for node, depth in _flat(sidebar.tree) if node.fid != exclude_fid]

    def row(node: FolderNode, depth: int) -> Element:
        return li[
            form(
                ".dialog-move-form.mail-action",
                method="post",
                action="/mail/actions/move",
                data_explicit_mids=True,
            )[
                input(type="hidden", name=CSRF_FIELD, value=ctx.csrf_token),
                input(type="hidden", name="mids", value=mids),
                input(type="hidden", name="folder", value=ctx.ref),
                input(type="hidden", name="conversation", value="1" if ctx.threaded else "0"),
                input(type="hidden", name="to", value=str(node.fid)),
                button(
                    f".dialog-move-button.depth-{min(depth, 4)}",
                    type="submit",
                    hx_post="/mail/actions/move",
                    hx_swap="none",
                    data_mail_action="move",
                    data_close_dialog=True,
                )[icon(node.icon, class_="icon-small"), node.name],
            ]
        ]

    return div(".dialog-backdrop", data_dismissable=True)[
        div(
            ".dialog-card.dialog-card-wide",
            role="dialog",
            aria_modal="true",
            aria_labelledby="dialog-title",
        )[
            h2("#dialog-title")["Move to..."],
            ul(".dialog-move-list")[[row(node, depth) for node, depth in destinations]],
            div(".dialog-actions")[a(".dialog-button", href=_STAY, data_dismiss=True)["Cancel"]],
        ]
    ]


def _subjects_line(subjects: tuple[str, ...]) -> str:
    """The first few subjects of what a delete would take, for the card to name (each once: the
    messages of a conversation share theirs)."""
    named = dict.fromkeys(subject.strip() or "(no subject)" for subject in subjects)
    shown = [f"\u201c{subject[:_SUBJECT_SHOWN]}\u201d" for subject in list(named)[:_SUBJECTS_SHOWN]]
    more = len(subjects) - len(shown)
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def confirm_delete(ctx: ActionContext, mids: str, subjects: tuple[str, ...] = ()) -> Element:
    count = len([m for m in mids.split(",") if m])
    noun = "message" if count == 1 else "messages"
    return confirm_dialog(
        title=f"Delete {'this' if count == 1 else 'these'} {noun} for good?",
        text="Deleting from Trash cannot be undone."
        + (f" {_subjects_line(subjects)}." if subjects else ""),
        confirm_label="Delete",
        action="/mail/actions/trash",
        csrf_token=ctx.csrf_token,
        cancel_href=f"/mail/folder/{ctx.ref}" if ctx.ref else _STAY,
        icon_name="trash",
        danger=True,
        fields={
            "mids": mids,
            "folder": ctx.ref,
            "conversation": "1" if ctx.threaded else "0",
            "confirm": "1",
        },
    )


def confirm_empty(ctx: ActionContext, *, name: str, fid: int, count: int) -> Element:
    noun = "message" if count == 1 else "messages"
    return confirm_dialog(
        title=f"Empty {name}?",
        text=(
            f"The {count} {noun} in {name} will be deleted for good."
            if count
            else f"{name} is already empty."
        ),
        confirm_label=f"Empty {name}",
        action="/mail/actions/empty",
        csrf_token=ctx.csrf_token,
        cancel_href=_STAY,
        icon_name="trash",
        danger=True,
        fields={"folder": str(fid), "confirm": "1"},
    )


def _error(text: str) -> Node:
    return p(".dialog-error", role="alert")[text] if text else None


def folder_name_dialog(
    title: str,
    action: str,
    csrf_token: str,
    *,
    name: str = "",
    parent: int | None = None,
    sidebar: Sidebar | None = None,
    error: str = "",
) -> Element:
    """New Folder (a name and, from ``sidebar``, where it goes) or Rename (just the name)."""
    fields: list[Node] = [
        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
        div(".field")[
            label(for_="folder-name")["Name"],
            input(
                "#folder-name",
                type="text",
                name="name",
                value=name,
                maxlength="255",
                required=True,
                autofocus=True,
                autocomplete="off",
            ),
        ],
    ]
    if sidebar is not None:
        fields.append(_parent_field(sidebar, parent, exclude_fid=None))
    return _card(
        title,
        [
            *fields,
            _error(error),
            div(".dialog-actions")[
                button(".dialog-button.dialog-button-primary", type="submit")["Save"],
                a(".dialog-button", href=_STAY, data_dismiss=True)["Cancel"],
            ],
        ],
        form_attrs={
            "method": "post",
            "action": action,
            "hx-post": action,
            "hx-target": "closest .dialog-backdrop",
            "hx-swap": "outerHTML",
        },
    )


def _parent_field(sidebar: Sidebar, selected: int | None, *, exclude_fid: int | None) -> Element:
    choices = [(None, "Top level", 0)] + [
        (node.fid, node.name, depth + 1)
        for node, depth in _flat(sidebar.tree)
        if node.fid != exclude_fid
    ]
    return div(".field")[
        label(for_="folder-parent")["Put it in"],
        select("#folder-parent", name="parent")[
            [
                option(value=str(fid) if fid is not None else "", selected=fid == selected)[
                    "\u00a0\u00a0" * depth + text
                ]
                for fid, text, depth in choices
            ]
        ],
    ]


def folder_move_dialog(
    csrf_token: str,
    fid: int,
    sidebar: Sidebar,
    *,
    current_parent: int | None,
    exclude: set[int],
    error: str = "",
) -> Element:
    # A folder cannot go inside itself or its own subfolders: they are left out of the choices.
    choices = [
        (None, "Top level", 0),
        *[
            (node.fid, node.name, depth + 1)
            for node, depth in _flat(sidebar.tree)
            if node.fid not in exclude
        ],
    ]
    return _card(
        "Move Folder",
        [
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            div(".field")[
                label(for_="folder-parent")["Put it in"],
                select("#folder-parent", name="parent")[
                    [
                        option(
                            value=str(f) if f is not None else "",
                            selected=f == current_parent,
                        )["\u00a0\u00a0" * depth + text]
                        for f, text, depth in choices
                    ]
                ],
            ],
            _error(error),
            div(".dialog-actions")[
                button(".dialog-button.dialog-button-primary", type="submit")["Move"],
                a(".dialog-button", href=_STAY, data_dismiss=True)["Cancel"],
            ],
        ],
        form_attrs={
            "method": "post",
            "action": f"/mail/folders/{fid}/move",
            "hx-post": f"/mail/folders/{fid}/move",
            "hx-target": "closest .dialog-backdrop",
            "hx-swap": "outerHTML",
        },
    )


def folder_delete_dialog(csrf_token: str, fid: int, name: str, count: int) -> Element:
    noun = "message" if count == 1 else "messages"
    return confirm_dialog(
        title=f"Delete {name}?",
        text=(
            f"The folder and its {count} {noun} will be deleted for good."
            if count
            else "The folder will be deleted."
        ),
        confirm_label="Delete Folder",
        action=f"/mail/folders/{fid}/delete",
        csrf_token=csrf_token,
        cancel_href=_STAY,
        icon_name="trash",
        danger=True,
    )
