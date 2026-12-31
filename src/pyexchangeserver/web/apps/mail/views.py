"""Mail: the htpy pages and components.

The page has three panes:

* the sidebar (a live pane): Inbox, Flagged, Drafts, Sent, Junk, Trash, Archive, then the user's
  folders as a tree, each with its unread count;
* the list (a live pane): a search field above a header (folder name, message count) and the rows;
* the reader: the message (or the conversation, oldest first) with the body in a sandboxed frame.

Every control is a plain link or form that also works without JavaScript; htmx only swaps panes.
No ``style=`` and no inline script (``tests/web/helpers.assert_clean_markup``).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from htpy import (
    Element,
    Node,
    a,
    button,
    details,
    div,
    form,
    h2,
    iframe,
    img,
    input,
    kbd,
    li,
    p,
    span,
    summary,
    ul,
)

from ...core.components.icons import icon
from ...core.components.layout import empty_state, three_pane
from ...core.components.live import live_pane
from ...core.components.menu import menu_item, menu_separator, popover_menu
from ...core.components.segmented import Segment, segmented_control
from ...core.components.shell import APPS_BY_SLUG
from ...core.dates import list_date, long_date
from ...core.render import Page
from ...core.security import CSRF_FIELD
from .model import (
    FLAGGED_REF,
    INLINE_IMAGE_TYPES,
    SEARCH_CAP,
    AttachmentInfo,
    FolderNode,
    ListScope,
    MailPrefs,
    MessageDetail,
    MessagePage,
    MessageSummary,
    SearchSpec,
    Sidebar,
    base_type,
)

APP = APPS_BY_SLUG["mail"]

#: The editor and its glue, loaded on every Mail page (the panel is fetched into a page that is
#: already there, so its scripts cannot wait for it).
COMPOSE_SCRIPTS = (
    "vendor/purify-3.4.17.min.js",
    "vendor/squire-2.4.9.js",
    "js/compose.js",
)

LIST_ID = "mail-list"
SIDEBAR_ID = "mail-sidebar"

SEARCH_FIELD_LABELS = {"all": "All", "from": "From", "to": "To", "subject": "Subject"}


# --------------------------------------------------------------------------------------------
# URLs
# --------------------------------------------------------------------------------------------


def search_query(search: SearchSpec | None) -> dict[str, str]:
    if search is None:
        return {}
    query = {"q": search.term}
    if search.field != "all":
        query["field"] = search.field
    if search.everywhere:
        query["scope"] = "all"
    return query


def folder_url(scope: ListScope, search: SearchSpec | None = None, mid: int | None = None) -> str:
    """The bookmarkable page: the folder (or Flagged), a search in it, and an open message."""
    path = f"/mail/folder/{scope.ref}"
    if mid is not None:
        path += f"/message/{mid}"
    query = search_query(search)
    return f"{path}?{urlencode(query)}" if query else path


def pane_url(path: str, scope: ListScope, search: SearchSpec | None, **extra: str | int) -> str:
    query = {"folder": scope.ref, **search_query(search), **{k: str(v) for k, v in extra.items()}}
    return f"{path}?{urlencode(query)}"


# --------------------------------------------------------------------------------------------
# Small pieces
# --------------------------------------------------------------------------------------------


def initials(name: str, address: str) -> str:
    """The monogram of the avatar: the first letters of up to two words of the name, else the
    first letter of the address."""
    words = [w for w in name.replace('"', " ").split() if w[:1].isalnum()]
    if words:
        letters = words[0][0] + (words[-1][0] if len(words) > 1 else "")
        return letters.upper()
    return address[:1].upper() or "?"


def avatar(name: str, address: str) -> Element:
    # Keep a sender's colour stable between the list and reader and across page loads.
    tone = sum(map(ord, (address or name).casefold())) % 6
    return span(".mail-avatar", data_tone=str(tone), aria_hidden="true")[initials(name, address)]


def size_text(size: int) -> str:
    if size < 1024:
        return f"{size} bytes"
    if size < 1024 * 1024:
        return f"{size / 1024:.0f} KB" if size >= 10 * 1024 else f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


# --------------------------------------------------------------------------------------------
# Sidebar
# --------------------------------------------------------------------------------------------


#: Roles a message may be dropped on (the same set ``actions.move_destination`` allows).
_DROP_ROLES = frozenset({"inbox", "junk", "deleted"})


@dataclass(frozen=True, slots=True)
class ActionContext:
    """What every action form of a page needs: the CSRF token, the open folder (a ref), whether
    its messages stand for their conversations (an action then covers the conversation's messages in
    the folder) and the message ids it defaults to (the open message; ``mail.js`` swaps in a
    multi-selection, and whether the rows of the list are conversations)."""

    csrf_token: str
    ref: str
    threaded: bool
    mids: str = ""


def _dialog_query(ctx: ActionContext) -> str:
    """The address of a dialog about messages, up to their ids (``mids``, which come last)."""
    return f"folder={ctx.ref}&conversation={int(ctx.threaded)}"


def _hidden(name: str, value: str) -> Node:
    return input(type="hidden", name=name, value=value)


def _action_inputs(ctx: ActionContext, mids: str, extra: dict[str, str] | None) -> list[Node]:
    inputs: list[Node] = [
        _hidden(CSRF_FIELD, ctx.csrf_token),
        _hidden("mids", mids),
        _hidden("folder", ctx.ref),
        _hidden("conversation", "1" if ctx.threaded else "0"),
    ]
    inputs += [_hidden(name, value) for name, value in (extra or {}).items()]
    return inputs


def tool_action(
    ctx: ActionContext,
    action: str,
    icon_name: str,
    label: str,
    *,
    mids: str | None = None,
    extra: dict[str, str] | None = None,
    shortcut: str | None = None,
    show_if: str | None = None,
    hidden: bool = False,
    title: str | None = None,
) -> Element:
    """A toolbar icon that posts an action (a plain form: it works without JavaScript)."""
    url = f"/mail/actions/{action}"
    return form(
        ".mail-action.tool-form",
        method="post",
        action=url,
        hx_post=url,
        hx_swap="none",
        data_mail_action=action,
        data_show_if=show_if,
        hidden=hidden,
    )[
        _action_inputs(ctx, ctx.mids if mids is None else mids, extra),
        button(
            ".tool-button",
            type="submit",
            aria_label=label,
            title=title or label,
            data_shortcut=shortcut,
        )[icon(icon_name)],
    ]


def menu_action(
    ctx: ActionContext,
    action: str,
    icon_name: str,
    label: str,
    *,
    extra: dict[str, str] | None = None,
    danger: bool = False,
    show_if: str | None = None,
    hidden: bool = False,
    mids: str | None = None,
    confirm_href: str | None = None,
) -> Element:
    """A menu row that posts an action. ``show_if`` (``unread`` / ``read`` / ``flagged`` /
    ``unflagged``) is the row state it applies to: ``mail.js`` shows it for that state only."""
    classes = ".menu-item.menu-item-button" + (".menu-item-danger" if danger else "")
    if confirm_href is not None:  # a confirmation first: a link that opens the dialog
        return li(data_show_if=show_if, hidden=hidden)[
            a(
                classes,
                href=confirm_href,
                hx_get=confirm_href,
                hx_target="body",
                hx_swap="beforeend",
                data_mail_dialog=True,
                data_mids=ctx.mids if mids is None else mids,
            )[icon(icon_name), span[label]]
        ]
    url = f"/mail/actions/{action}"
    return li(data_show_if=show_if, hidden=hidden)[
        form(
            ".menu-form.mail-action",
            method="post",
            action=url,
            hx_post=url,
            hx_swap="none",
            data_mail_action=action,
        )[
            _action_inputs(ctx, ctx.mids if mids is None else mids, extra),
            button(classes, type="submit")[icon(icon_name), span[label]],
        ]
    ]


def dialog_link(
    path: str, label: Node, *, class_: str = "", title: str | None = None, **attrs: str | bool
) -> Element:
    """A link that opens a dialog over the page: htmx appends the dialog to ``<body>``, and the
    plain link shows the page with the dialog on it."""
    return a(
        {"class": class_} if class_ else {},
        attrs,
        href=path,
        hx_get=path,
        hx_target="body",
        hx_swap="beforeend",
        title=title,
        aria_label=title,
    )[label]


def _folder_menu(node: FolderNode) -> Element:
    base = f"/mail/folders/{node.fid}"

    def item(label: str, icon_name: str, path: str, *, danger: bool = False) -> Element:
        classes = ".menu-item" + (".menu-item-danger" if danger else "")
        return li[
            a(
                classes,
                href=path,
                hx_get=path,
                hx_target="body",
                hx_swap="beforeend",
            )[icon(icon_name), span[label]]
        ]

    return popover_menu(
        icon("ellipsis", class_="icon-small"),
        [
            item("Rename...", "pencil", f"{base}/rename"),
            item("Move...", "folder-input", f"{base}/move"),
            menu_separator(),
            item("Delete Folder", "trash", f"{base}/delete", danger=True),
        ],
        label=f"Folder options for {node.name}",
        class_="folder-menu",
        end=True,
    )


def _folder_row(node: FolderNode, current: ListScope, depth: int = 0) -> list[Node]:
    selected = current.kind == "folder" and current.fid == node.fid
    url = f"/mail/folder/{node.fid}"
    count = node.total if node.role == "drafts" else node.unread
    droppable = node.role is None or node.role in _DROP_ROLES
    owned = node.role is None  # a folder the user made: it has its own menu
    rows: list[Node] = [
        # htpy: a class_ keyword replaces the ".x" selector's classes, so both go in class_
        li(class_="mail-folder-item has-menu" if owned else "mail-folder-item")[
            a(
                f".sidebar-item.mail-folder.depth-{min(depth, 5)}",
                {"aria-current": "true"} if selected else {},
                href=url,
                hx_get=url,
                hx_target="#main",
                hx_push_url="true",
                data_fid=str(node.fid),
                data_drop=True if droppable else None,
            )[
                icon(node.icon),
                span(".sidebar-item-label")[node.name],
                span(".sidebar-item-count")[str(count)] if count else None,
            ],
            _folder_menu(node) if owned else None,
        ]
    ]
    for child in node.children:
        rows += _folder_row(child, current, depth + 1)
    return rows


def sidebar_content(data: Sidebar, current: ListScope) -> Node:
    specials: list[Node] = []
    for node in data.specials:
        specials += _folder_row(node, current)
        if node.role == "inbox":
            flagged = current.kind == "flagged"
            specials.append(
                li[
                    a(
                        ".sidebar-item.mail-folder",
                        {"aria-current": "true"} if flagged else {},
                        href=f"/mail/folder/{FLAGGED_REF}",
                        hx_get=f"/mail/folder/{FLAGGED_REF}",
                        hx_target="#main",
                        hx_push_url="true",
                    )[icon("flag"), span(".sidebar-item-label")["Flagged"]]
                ]
            )
    specials.append(
        li[
            a(
                ".sidebar-item.sidebar-scheduled",
                href="/mail/scheduled",
                hx_get="/mail/scheduled",
                hx_target="body",
                hx_swap="beforeend",
            )[icon("calendar-clock"), span(".sidebar-item-label")["Scheduled"]]
        ]
    )
    tree: list[Node] = []
    for node in data.tree:
        tree += _folder_row(node, current)
    return div(".mail-sidebar", data_inbox_unread=str(data.inbox_unread))[
        ul(".mail-folders", aria_label="Mailboxes")[specials],
        div(".sidebar-section-head")[
            h2(".sidebar-section-title")["Folders"],
            dialog_link(
                "/mail/folders/new",
                icon("plus", class_="icon-small"),
                class_="tool-button tool-small",
                title="New Folder",
            ),
        ],
        ul(".mail-folders", aria_label="Personal folders")[tree]
        if tree
        else p(".mail-folder-tip")["Use + to create your first folder."],
    ]


def _new_message(*, compact: bool = False) -> Element:
    return a(
        ".tool-button.mail-mobile" if compact else ".button.button-primary.mail-new",
        href="/mail/compose",
        hx_get="/mail/compose",
        hx_target="body",
        hx_swap="beforeend",
        aria_label="Compose",
        title="Compose (c)",
        data_shortcut=None if compact else "compose",
    )[icon("mail-pen"), None if compact else "Compose"]


def sidebar_gear(ctx: ActionContext) -> Element:
    """The gear at the top of the sidebar: Refresh, Settings, Empty Trash, Empty Junk."""
    return div(".sidebar-head")[
        h2(".sidebar-section-title")["Mailboxes"],
        popover_menu(
            icon("settings"),
            [
                li[
                    a(".menu-item", href=folder_ref_url(ctx.ref), data_mail_refresh=True)[
                        icon("refresh-cw"), span["Refresh"]
                    ]
                ],
                menu_item("Settings", icon_name="settings", href="/mail/settings"),
                menu_separator(),
                li[
                    a(
                        ".menu-item",
                        href="/mail/confirm/empty?role=deleted",
                        hx_get="/mail/confirm/empty?role=deleted",
                        hx_target="body",
                        hx_swap="beforeend",
                    )[icon("trash"), span["Empty Trash"]]
                ],
                li[
                    a(
                        ".menu-item",
                        href="/mail/confirm/empty?role=junk",
                        hx_get="/mail/confirm/empty?role=junk",
                        hx_target="body",
                        hx_swap="beforeend",
                    )[icon("shield-alert"), span["Empty Junk"]]
                ],
            ],
            label="Mailbox options",
            class_="sidebar-gear",
            end=True,  # the gear sits at the sidebar's right edge: open inward, not out of it
        ),
    ]


def folder_ref_url(ref: str) -> str:
    return f"/mail/folder/{ref}" if ref else "/mail"


def sidebar_pane(data: Sidebar, current: ListScope, search: SearchSpec | None) -> Element:
    return live_pane(
        SIDEBAR_ID,
        url=pane_url("/mail/pane/sidebar", current, search),
        watermark=data.watermark,
        content=sidebar_content(data, current),
    )


# --------------------------------------------------------------------------------------------
# List
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ListView:
    scope: ListScope
    search: SearchSpec | None
    page: MessagePage
    watermark: int
    #: The "Organize by conversation" switch.
    threaded: bool
    #: Whether a row of this very list stands for a conversation (``model.is_grouped``).
    grouped: bool
    zone: ZoneInfo
    clock: str
    now: datetime
    csrf_token: str = ""
    open_mid: int | None = None


def message_row(view: ListView, message: MessageSummary) -> Element:
    open_ = view.open_mid == message.mid
    href = folder_url(view.scope, view.search, message.mid)
    count = message.count
    return li(".mail-row-item")[
        a(
            {"aria-current": "true"} if open_ else {},
            class_="list-row mail-row is-unread" if message.unread else "list-row mail-row",
            href=href,
            hx_get=f"/mail/message/{message.mid}" + ("" if view.grouped else "?row=message"),
            hx_target="#pane-detail",
            hx_swap="innerHTML",
            hx_push_url=href,
            data_mid=str(message.mid),
            data_older=",".join(map(str, message.older)) or None,
            data_unread="1" if message.unread else "0",
            data_flagged="1" if message.flagged else "0",
            data_fid=str(message.folder_fid),
            data_junk="1" if message.folder_role == "junk" else "0",
            draggable="true",
        )[
            span(".mail-unread-dot", aria_label="Unread" if message.unread else None),
            avatar(message.sender_name or message.people, message.sender_address),
            span(".mail-row-text")[
                span(".mail-row-head")[
                    span(".mail-row-from")[message.from_line],
                    span(".mail-row-date.secondary")[
                        list_date(message.received, view.zone, clock=view.clock, now=view.now)
                    ],
                ],
                span(".mail-row-subject")[message.subject or "(No Subject)"],
                span(".mail-row-preview.secondary")[message.preview],
            ],
            span(".mail-row-marks")[
                span(".mail-count", title=f"{count} messages")[str(count)] if count > 1 else None,
                icon("flag", class_="icon-small mail-flag") if message.flagged else None,
                icon("paperclip", class_="icon-small") if message.has_attachment else None,
                icon("reply", class_="icon-small") if message.replied else None,
                icon("forward", class_="icon-small") if message.forwarded else None,
            ],
        ],
        button(
            ".mail-pick",
            type="button",
            aria_pressed="false",
            aria_label=f"Select {message.subject or '(No Subject)'}",
            title="Select message",
            data_mail_pick=True,
        )[icon("check", class_="icon-small")],
    ]


def more_sentinel(view: ListView) -> Element | None:
    cursor = view.page.next_cursor
    if cursor is None:
        return None
    url = pane_url("/mail/pane/more", view.scope, view.search, after=cursor.encode())
    return li(
        ".mail-more",
        hx_get=url,
        hx_trigger="intersect once",
        hx_swap="outerHTML",
        data_mail_more=True,
    )[span(".secondary")["Loading more..."]]


def more_rows(view: ListView) -> Node:
    """The rows of a later page and the sentinel for the next (swapped over the old sentinel)."""
    return [*(message_row(view, m) for m in view.page.messages), more_sentinel(view)]


def _count_text(view: ListView) -> str:
    total = view.page.total
    if total is None:
        return ""
    if view.search is not None:
        capped = f" (first {SEARCH_CAP})" if view.page.capped else ""
        return f"{total} Result{'s' if total != 1 else ''}{capped}"
    return f"{total} Message{'s' if total != 1 else ''}"


def search_form(scope: ListScope, search: SearchSpec | None) -> Element:
    url = folder_url(scope)
    return form(
        ".mail-search",
        method="get",
        action=url,
        role="search",
        hx_get=url,
        hx_target="#main",
        hx_push_url="true",
    )[
        icon("search", class_="icon-small"),
        input(
            ".search-field",
            type="search",
            name="q",
            value=search.term if search else "",
            placeholder="Search mail",
            aria_label="Search subject, people and preview",
            autocomplete="off",
            minlength="2",
            maxlength="200",
            data_shortcut_target="search",
        ),
        input(type="hidden", name="field", value=search.field) if search else None,
        input(type="hidden", name="scope", value="all") if search and search.everywhere else None,
        a(
            ".mail-clear",
            _swap_main(url),
            href=url,
            aria_label="Clear search",
            title="Clear search",
        )[icon("x", class_="icon-small")]
        if search
        else kbd(".mail-key", aria_hidden="true")["/"],
    ]


def _search_bar(view: ListView) -> Node:
    search = view.search
    if search is None:
        return None
    if not search.valid:
        return div(".mail-search-bar")[
            p(".secondary")["Type at least 2 characters and press Enter."]
        ]

    def variant(**changes: object) -> str:
        spec = SearchSpec(
            search.term,
            str(changes.get("field", search.field)),
            bool(changes.get("everywhere", search.everywhere)),
        )
        return folder_url(view.scope, spec)

    def segment(label: str, value: str, url: str) -> Segment:
        return Segment(label, value, href=url, attrs=_swap_main(url))

    fields = [segment(label, key, variant(field=key)) for key, label in SEARCH_FIELD_LABELS.items()]
    scopes = [
        segment("This folder", "this", variant(everywhere=False)),
        segment("All mail", "all", variant(everywhere=True)),
    ]
    if view.scope.kind == "flagged":
        scopes = []
    return div(".mail-search-bar")[
        p(".secondary")["Searching subject, people and preview"],
        segmented_control(fields, search.field, label="Search in"),
        segmented_control(scopes, "all" if search.everywhere else "this", label="Search where")
        if scopes
        else None,
    ]


def _swap_main(url: str) -> dict[str, str | bool]:
    return {"hx-get": url, "hx-target": "#main", "hx-push-url": "true"}


def action_context(view: ListView, mids: str = "") -> ActionContext:
    return ActionContext(view.csrf_token, view.scope.ref, view.grouped, mids)


def _list_menu(view: ListView) -> Element:
    here = folder_url(view.scope, view.search)
    ctx = action_context(view)
    items: list[Node] = [
        li[
            button(".menu-item.menu-item-button", type="button", data_mail_select_all=True)[
                icon("check-check"), span["Select All"]
            ]
        ],
    ]
    if view.search is not None:
        return popover_menu(
            icon("ellipsis"), items, label="List options", class_="list-menu", end=True
        )
    if view.scope.kind == "folder":
        items.append(menu_action(ctx, "mark-all-read", "mail-open", "Mark All as Read"))
    items += [
        menu_separator(),
        li[
            form(".menu-form", method="post", action="/mail/prefs/threads")[
                input(type="hidden", name=CSRF_FIELD, value=view.csrf_token),
                input(type="hidden", name="on", value="0" if view.threaded else "1"),
                input(type="hidden", name="back", value=here),
                button(
                    ".menu-item.menu-item-button",
                    type="submit",
                    aria_checked="true" if view.threaded else "false",
                    role="menuitemcheckbox",
                    hx_post="/mail/prefs/threads",
                    hx_vals=_vals({"on": "0" if view.threaded else "1", "back": here}),
                )[
                    icon("check" if view.threaded else "list"),
                    span["Organize by conversation"],
                ],
            ]
        ],
    ]
    return popover_menu(icon("ellipsis"), items, label="List options", class_="list-menu", end=True)


def _vals(values: dict[str, str]) -> str:
    import json  # noqa: PLC0415

    return json.dumps(values)


def list_content(view: ListView) -> Node:
    messages = view.page.messages
    scope = view.scope
    if view.search is not None and not view.search.valid:
        body: Node = None
    elif not messages:
        text = "No results." if view.search is not None else "No messages."
        body = empty_state(
            "search" if view.search is not None else "inbox",
            text,
            "Try a shorter phrase or search all mail." if view.search else "This folder is empty.",
        )
    else:
        body = ul(".mail-rows")[[message_row(view, m) for m in messages], more_sentinel(view)]
    title = f"Search in {scope.name}" if view.search and not view.search.everywhere else scope.name
    if view.search is not None and view.search.everywhere:
        title = "All Mail"
    return [
        div(
            ".list-header.mail-list-header",
            data_select_params=urlencode({"folder": scope.ref, **search_query(view.search)}),
            data_total=str(view.page.total if view.page.total is not None else len(messages)),
            data_threaded="1" if view.grouped else "0",
        )[
            div(".mail-list-title")[
                h2(title=title)[title],
                p[_count_text(view)] if view.page.total is not None else None,
            ],
            _list_menu(view) if view.search is None or view.search.valid else None,
        ],
        _search_bar(view),
        body,
    ]


def list_pane(view: ListView) -> Element:
    return live_pane(
        LIST_ID,
        url=pane_url("/mail/pane/list", view.scope, view.search, open=view.open_mid or ""),
        watermark=view.watermark,
        content=list_content(view),
        class_="mail-list-pane",
    )


# --------------------------------------------------------------------------------------------
# Reader
# --------------------------------------------------------------------------------------------


def _address_chip(name: str, address: str) -> Element:
    label = name or address
    return a(
        ".mail-chip",
        href=f"/mail/compose?to={quote(address)}",
        title=address,
    )[label]


def _people_line(label: str, people: tuple) -> Node:  # noqa: ANN401
    if not people:
        return None
    return div(".mail-details-line")[
        span(".secondary")[label], span[[_address_chip(p_.name, p_.address) for p_ in people]]
    ]


def _address_summary(detail: MessageDetail) -> str:
    names = [a_.label for a_ in (*detail.to, *detail.cc)]
    if not names:
        return "(no recipients)"
    shown = ", ".join(names[:3])
    return f"{shown} +{len(names) - 3}" if len(names) > 3 else shown


def _attachment_chip(detail: MessageDetail, attachment: AttachmentInfo) -> Element:
    base = f"/mail/message/{detail.mid}/attachment/{attachment.number}"
    previewable = base_type(attachment.content_type) in INLINE_IMAGE_TYPES
    return div(".mail-attachment")[
        a(
            ".mail-chip.mail-file",
            href=base,
            download=attachment.name or "attachment",
            title="Download",
        )[
            icon("paperclip", class_="icon-small"),
            span[attachment.name or "attachment"],
            span(".secondary")[size_text(attachment.size)],
        ],
        a(".mail-preview", href=f"{base}?inline=1", target="_blank", rel="noopener")[
            img(src=f"{base}?inline=1", alt=attachment.name or "image", loading="lazy")
        ]
        if previewable
        else None,
    ]


def _draft_bar(detail: MessageDetail) -> Node:
    if detail.folder_role != "drafts":
        return None
    path = f"/mail/compose?draft={detail.mid}"
    return div(".draft-bar", role="group", aria_label="Draft")[
        span(".draft-text")[icon("file-pen-line"), "This message has not been sent."],
        a(
            ".button",
            href=path,
            hx_get=path,
            hx_target="body",
            hx_swap="beforeend",
            data_shortcut="edit-draft",
        )["Edit"],
    ]


def _meeting_bar(detail: MessageDetail) -> Node:
    if not detail.meeting_request:
        return None
    url = f"/calendar/invitations/{detail.mid}/answer"

    def answer(label: str, response: str, icon_name: str) -> Element:
        return button(
            ".button.invite-button",
            type="button",
            hx_post=url,
            hx_swap="none",
            hx_vals=_vals({"response": response, "send_reply": "1"}),
        )[icon(icon_name, class_="icon-small"), label]

    return div(".invite-bar", data_invite=str(detail.mid), role="group", aria_label="Invitation")[
        span(".invite-text")[icon("calendar-clock"), "Meeting invitation"],
        answer("Accept", "accept", "check"),
        answer("Maybe", "tentative", "circle-help"),
        answer("Decline", "decline", "x"),
    ]


def _remote_bar(detail: MessageDetail, frame_name: str) -> Node:
    if detail.remote_blocked <= 0 or detail.sender is None:
        return None
    return div(".remote-bar", data_remote_bar=str(detail.mid), role="status")[
        icon("image-off", class_="icon-small"),
        span["Remote content is blocked in this message."],
        a(
            ".button",
            href=f"/mail/message/{detail.mid}/body?remote=1",
            target=frame_name,
            data_remote_load=True,
        )["Load remote content"],
        button(
            ".button",
            type="button",
            hx_post=f"/mail/message/{detail.mid}/remote",
            hx_swap="none",
            title=f"Always load remote content from {detail.sender.address}",
        )["Always for this sender"],
    ]


def _message_header(detail: MessageDetail, zone: ZoneInfo, clock: str) -> Element:
    sender = detail.sender
    name = sender.name if sender else ""
    address = sender.address if sender else ""
    return div(".mail-header")[
        avatar(name, address),
        div(".mail-header-text")[
            div(".mail-header-top")[
                span(".mail-from")[(name or address) if sender else "(no sender)"],
                span(".mail-date.secondary")[long_date(detail.received, zone, clock=clock)],
            ],
            div(".mail-to.secondary")[f"To: {_address_summary(detail)}",],
            details(".mail-details")[
                summary(".mail-details-link")["Details"],
                div(".mail-details-body")[
                    _people_line("From:", (sender,) if sender else ()),
                    _people_line("To:", detail.to),
                    _people_line("Cc:", detail.cc),
                    _people_line("Reply-To:", detail.reply_to),
                    div(".mail-details-line")[
                        span(".secondary")["Sent to:"], span[detail.sent_to_you]
                    ]
                    if detail.sent_to_you
                    else None,
                ],
            ],
        ],
    ]


def _message_body(detail: MessageDetail) -> Node:
    frame_name = f"mail-body-{detail.mid}"
    chips = [_attachment_chip(detail, att) for att in detail.files]
    return [
        _draft_bar(detail),
        _meeting_bar(detail),
        div(".mail-attachments")[chips] if chips else None,
        _remote_bar(detail, frame_name),
        iframe(
            ".mail-frame",
            name=frame_name,
            src=f"/mail/message/{detail.mid}/body",
            sandbox="allow-popups allow-popups-to-escape-sandbox",
            referrerpolicy="no-referrer",
            loading="lazy",
            title=f"Message from {detail.sender.label if detail.sender else 'unknown sender'}",
        ),
    ]


def _compose_link(href: str, icon_name: str, label: str, *, shortcut: str) -> Element:
    return a(
        ".tool-button",
        href=href,
        hx_get=href,
        hx_target="body",
        hx_swap="beforeend",
        aria_label=label,
        title=label,
        data_shortcut=shortcut,
    )[icon(icon_name)]


def context_menu(ctx: ActionContext, *, in_trash: bool) -> Element:
    """The right-click menu of a list row: the ``...`` menu without Print / Remind Me. Hidden until
    ``mail.js`` opens it on a row, fills in the message ids (``data-href-base`` links take them in
    their address; the forms in their ``mids`` field) and shows only the rows that fit the row's
    state (``data-show-if``)."""

    def link(label: str, icon_name: str, base: str, *, single: bool, danger: bool = False):  # noqa: ANN202
        return li[
            a(
                ".menu-item" + (".menu-item-danger" if danger else ""),
                href=base,
                hx_get=base,
                hx_target="body",
                hx_swap="beforeend",
                data_href_base=base,
                data_href_single=True if single else None,
                data_mail_dialog=True if "mids=" in base else None,
            )[icon(icon_name), span[label]]
        ]

    about = _dialog_query(ctx)
    return ul(
        "#mail-context-menu.menu-list.context-menu", role="menu", hidden=True, aria_label="Message"
    )[
        link("Reply", "reply", "/mail/compose?reply=", single=True),
        link("Reply All", "reply-all", "/mail/compose?replyall=", single=True),
        link("Forward", "forward", "/mail/compose?forward=", single=True),
        menu_separator(),
        menu_action(ctx, "flag", "flag", "Flag", show_if="unflagged"),
        menu_action(ctx, "unflag", "flag-off", "Unflag", show_if="flagged"),
        menu_action(ctx, "unread", "mail", "Mark as Unread", show_if="read"),
        menu_action(ctx, "read", "mail-open", "Mark as Read", show_if="unread"),
        menu_separator(),
        link("Move...", "folder-input", f"/mail/move?{about}&mids=", single=False),
        menu_action(ctx, "archive", "archive", "Archive"),
        menu_action(ctx, "junk", "shield-alert", "Move to Junk", show_if="not-junk"),
        menu_action(ctx, "notjunk", "shield-check", "Not Junk", show_if="junk"),
        menu_separator(),
        link(
            "Delete",
            "trash",
            f"/mail/confirm/delete?{about}&mids=",
            single=False,
            danger=True,
        )
        if in_trash
        else menu_action(ctx, "trash", "trash", "Trash", danger=True),
    ]


def reader_toolbar(
    ctx: ActionContext, opened: MessageDetail, close_url: str, *, in_trash: bool
) -> Element:
    """Only an open message has Reply, Reply All and Forward targets."""
    mid = opened.mid
    reply = f"/mail/compose?reply={mid}"
    reply_all = f"/mail/compose?replyall={mid}"
    forward = f"/mail/compose?forward={mid}"
    move = f"/mail/move?{_dialog_query(ctx)}&mids={mid}"
    confirm_delete = f"/mail/confirm/delete?{_dialog_query(ctx)}&mids={mid}"
    unread = opened.unread
    flagged = opened.flagged
    junk_here = ctx.ref.isdigit() and opened.folder_role == "junk"
    more = popover_menu(
        icon("ellipsis"),
        [
            menu_item("Reply", icon_name="reply", href=reply),
            menu_item("Reply All", icon_name="reply-all", href=reply_all),
            menu_item("Forward", icon_name="forward", href=forward),
            menu_separator(),
            menu_action(ctx, "flag", "flag", "Flag", show_if="unflagged", hidden=flagged),
            menu_action(ctx, "unflag", "flag-off", "Unflag", show_if="flagged", hidden=not flagged),
            menu_action(ctx, "unread", "mail", "Mark as Unread", show_if="read", hidden=unread),
            menu_action(
                ctx, "read", "mail-open", "Mark as Read", show_if="unread", hidden=not unread
            ),
            menu_separator(),
            li[
                a(
                    ".menu-item",
                    href=move,
                    hx_get=move,
                    hx_target="body",
                    hx_swap="beforeend",
                    data_mail_dialog=True,
                    data_mids=str(mid),
                )[icon("folder-input"), span["Move..."]]
            ],
            menu_action(ctx, "archive", "archive", "Archive"),
            menu_action(
                ctx,
                "notjunk" if junk_here else "junk",
                "shield-check" if junk_here else "shield-alert",
                "Not Junk" if junk_here else "Move to Junk",
            ),
            menu_separator(),
            menu_action(
                ctx,
                "trash",
                "trash",
                "Trash",
                danger=True,
                confirm_href=confirm_delete if in_trash else None,
            ),
        ],
        label="More",
        class_="reader-more",
        end=True,
    )
    return div(".pane-toolbar.reader-toolbar")[
        a(
            ".tool-button.tool-close",
            href=close_url,
            aria_label="Close message",
            data_shortcut="close",
            hx_get=close_url,
            hx_target="#main",
            hx_push_url="true",
            title="Back to messages (Esc)",
        )[icon("arrow-left")],
        div(".reader-actions")[
            _compose_link(reply, "reply", "Reply (r)", shortcut="reply"),
            _compose_link(reply_all, "reply-all", "Reply All (Shift+r)", shortcut="replyall"),
            _compose_link(forward, "forward", "Forward (f)", shortcut="forward"),
            a(
                ".tool-button",
                href=move,
                hx_get=move,
                hx_target="body",
                hx_swap="beforeend",
                aria_label="Move",
                title="Move...",
                data_mail_dialog=True,
                data_mids=ctx.mids,
            )[icon("folder-input")],
            _trash_tool(ctx, in_trash=in_trash),
            more,
        ],
        _new_message(compact=True),
    ]


def _trash_tool(ctx: ActionContext, *, in_trash: bool) -> Element:
    """Use the checked rows in the selection bar. Always confirm permanent deletion."""
    shortcut = "delete" if ctx.mids else "delete-selected"
    if in_trash:
        path = f"/mail/confirm/delete?{_dialog_query(ctx)}"
        if ctx.mids:
            path += f"&mids={ctx.mids}"
        return a(
            ".tool-button",
            href=path,
            hx_get=path,
            hx_target="body",
            hx_swap="beforeend",
            aria_label="Delete" if ctx.mids else "Delete selected",
            title="Delete permanently…",
            data_shortcut=shortcut,
            data_mail_dialog=True,
            data_mids=ctx.mids,
        )[icon("trash")]
    return tool_action(
        ctx,
        "trash",
        "trash",
        "Trash" if ctx.mids else "Trash selected",
        shortcut=shortcut,
        title="Move to Trash (Delete)",
    )


def reader_content(
    messages: list[MessageDetail],
    opened_mid: int,
    *,
    prefs: MailPrefs,
    zone: ZoneInfo,
    clock: str,
    close_url: str,
    ctx: ActionContext,
) -> Node:
    opened = next(m for m in messages if m.mid == opened_mid)
    delay = {"now": "0", "2s": "2000"}.get(prefs.mark_read)
    mark = {}
    if delay is not None and any(m.unread for m in messages if m.mid == opened_mid):
        mark = {
            "data-mark-read": f"/mail/message/{opened_mid}/read",
            "data-mark-delay": delay,
            "data-mark-conversation": "1" if ctx.threaded and len(messages) > 1 else "0",
        }
    cards: list[Node] = []
    if len(messages) == 1:
        cards.append(div(".mail-card")[_message_header(opened, zone, clock), _message_body(opened)])
    else:
        for message in messages:
            is_open = message.mid == opened_mid
            cards.append(
                details(".mail-card.mail-card-fold", open=is_open, data_mid=str(message.mid))[
                    summary(".mail-card-summary")[
                        _message_header(message, zone, clock),
                        span(".mail-card-preview.secondary")[message.preview],
                    ],
                    div(".mail-card-body")[_message_body(message)],
                ]
            )
    ctx = replace(ctx, mids=str(opened_mid))
    return div(".reader", mark, data_mid=str(opened_mid))[
        reader_toolbar(ctx, opened, close_url, in_trash=opened.folder_role == "deleted"),
        div(".reader-scroll")[
            h2(".mail-subject")[opened.subject or "(No Subject)"],
            span(".secondary.mail-thread-count")[f"{len(messages)} messages"]
            if len(messages) > 1
            else None,
            cards,
        ],
    ]


def empty_reader() -> Node:
    """With nothing open, show shortcuts. During selection the toolbar takes their place."""
    return div(".reader.reader-empty")[
        div(".reader-empty-body")[
            div(".mail-illustration")[icon("mail-open")],
            h2(".reader-empty-title", data_empty_title=True)["No Message Selected"],
            p(".mail-empty-hint")["Choose a message to read it here."],
            div(".mail-shortcuts")[
                span[kbd["↑"], kbd["↓"], "Browse"],
                span[kbd["C"], "Compose"],
                span[kbd["/"], "Search"],
            ],
        ],
    ]


# --------------------------------------------------------------------------------------------
# The page
# --------------------------------------------------------------------------------------------


def _selection_bar(ctx: ActionContext, role: str | None) -> Element:
    """A visible count and actions for the checked rows, even on a phone with no reader."""
    move = f"/mail/move?{_dialog_query(ctx)}"
    return div(".mail-selection", hidden=True)[
        button(
            ".tool-button",
            type="button",
            data_clear_selection=True,
            aria_label="Clear selection",
            title="Clear selection (Esc)",
        )[icon("x")],
        span(role="status", data_selection_count=True),
        tool_action(ctx, "archive", "archive", "Archive selected"),
        a(
            ".tool-button",
            href=move,
            hx_get=move,
            hx_target="body",
            hx_swap="beforeend",
            data_mail_dialog=True,
            aria_label="Move selected",
            title="Move selected",
        )[icon("folder-input")],
        _trash_tool(ctx, in_trash=role == "deleted"),
        popover_menu(
            icon("ellipsis"),
            [
                menu_action(ctx, "read", "mail-open", "Mark as Read"),
                menu_action(ctx, "unread", "mail", "Mark as Unread"),
                menu_action(ctx, "flag", "flag", "Flag"),
                menu_action(ctx, "unflag", "flag-off", "Unflag"),
                menu_separator(),
                menu_action(ctx, "notjunk", "shield-check", "Not Junk")
                if role == "junk"
                else menu_action(ctx, "junk", "shield-alert", "Move to Junk"),
            ],
            label="More actions for selection",
            end=True,
        ),
    ]


def mail_panes(view: ListView, data: Sidebar, reader: Node = None) -> Element:
    return three_pane(
        sidebar_label="Mailboxes",
        list_label="Messages",
        detail_label="Message",
        sidebar=[
            a(".mail-mobile.mail-back", href="#pane-list")[icon("chevron-left"), "Messages"],
            _new_message(),
            sidebar_gear(action_context(view)),
            sidebar_pane(data, view.scope, view.search),
            div(".mail-settings-links")[
                a(".sidebar-item", href="/mail/settings/rules")[icon("funnel"), "Inbox rules"],
                a(".sidebar-item", href="/mail/settings")[icon("settings"), "Mail settings"],
            ],
        ],
        list_pane=[
            div(".pane-toolbar.mail-list-toolbar")[
                a(".mail-mobile.tool-button", href="#pane-sidebar", aria_label="Show mailboxes")[
                    icon("panel-left")
                ],
                search_form(view.scope, view.search),
                _new_message(compact=True),
            ],
            _selection_bar(action_context(view), view.scope.role),
            list_pane(view),
            context_menu(action_context(view), in_trash=view.scope.role == "deleted"),
        ],
        detail=reader if reader is not None else empty_reader(),
    )


def mail_page(
    view: ListView,
    data: Sidebar,
    reader: Node = None,
    title: str | None = None,
    overlay: Node = None,
    beside: Node = None,
) -> Page:
    unread = data.inbox_unread
    prefix = f"({unread}) " if unread else ""
    heading = title or view.scope.name or "Mail"
    return Page(
        title=f"{prefix}{heading} - Webmail",
        content=[mail_panes(view, data, reader), overlay],
        beside=beside,
        app=APP,
        scripts=COMPOSE_SCRIPTS,
    )
