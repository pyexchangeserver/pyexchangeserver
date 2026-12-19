"""Notes folders, search results and editor.

Each pane doubles as a separate screen on phones. The editor needs script (``notes.js`` loads
Squire and DOMPurify, connects the toolbar and autosaves). Without it, the server-rendered note
is still readable and search submits as an ordinary GET.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from htpy import (
    Element,
    Node,
    a,
    button,
    div,
    form,
    h1,
    h2,
    input,
    li,
    noscript,
    p,
    span,
    ul,
)
from markupsafe import Markup

from ...core.components.dialog import confirm_dialog
from ...core.components.icons import icon
from ...core.components.layout import empty_state, three_pane
from ...core.components.live import changed_elsewhere_notice, live_pane, refresh_url
from ...core.components.menu import menu_item, menu_separator, popover_menu
from ...core.components.shell import APPS_BY_SLUG
from ...core.dates import list_date, long_date
from ...core.render import Page
from ...core.security import CSRF_FIELD
from ...core.static import static_url
from ...core.textinput import parse_uint
from .model import Note, NoteRow, NotesFolder, NotesPage

APP = APPS_BY_SLUG["notes"]
TITLE = "Notes - Webmail"
ALL = "all"
#: The id of the New Note form that sits beside the note form (see :func:`editor`).
COMPOSE_FORM = "compose-note"

CHECKLIST_TIP = "Exchange notes cannot hold checklists"
TABLE_TIP = "Exchange notes cannot hold tables"

#: The Aa menu: (block tag the editor uses, label).
BLOCK_STYLES = (
    ("h1", "Title"),
    ("h2", "Heading"),
    ("h3", "Subheading"),
    ("div", "Body"),
    ("pre", "Monospaced"),
)
LIST_STYLES = (
    ("ul", "Bulleted List", "list"),
    ("dash", "Dashed List", "minus"),
    ("ol", "Numbered List", "list-ordered"),
)
INLINE_STYLES = (
    ("bold", "Bold", "B"),
    ("italic", "Italic", "I"),
    ("underline", "Underline", "U"),
    ("strikethrough", "Strikethrough", "S"),
)


@dataclass(frozen=True, slots=True)
class Scope:
    """The open folder (``"all"`` or a folder's ``fid``) and the search; carried in every URL."""

    folder: str = ALL
    query: str = ""

    @property
    def fid(self) -> int | None:
        return parse_uint(self.folder)

    def qs(self, **extra: str | int) -> str:
        params: dict[str, str | int] = {}
        if self.folder != ALL:
            params["folder"] = self.folder
        if self.query:
            params["q"] = self.query
        params.update({k: v for k, v in extra.items() if v != ""})
        return f"?{urlencode(params)}" if params else ""

    def page_url(self) -> str:
        return "/notes" + self.qs()

    def list_url(self) -> str:
        return "/notes/list" + self.qs()

    def note_url(self, mid: int) -> str:
        return f"/notes/n/{mid}" + self.qs()


# ---- the sidebar --------------------------------------------------------------------------------


def sidebar(page: NotesPage, scope: Scope, csrf: str) -> Element:
    """All Notes, individual folders and their actions."""
    rows: list[Node] = [
        li[
            a(
                ".sidebar-item",
                {"aria-current": "true"} if scope.folder == ALL else {},
                href=Scope().page_url(),
            )[
                icon("notebook-text"),
                span(".sidebar-item-label")["All Notes"],
                span(".sidebar-item-count")[str(page.total)],
            ]
        ]
    ]
    for folder in page.folders:
        items: list[Node] = []
        if not folder.is_default:
            items += [
                menu_item(
                    "Rename Folder",
                    icon_name="pencil",
                    attrs={
                        "hx-get": f"/notes/folders/{folder.fid}/rename",
                        "hx-target": "#dialog-slot",
                    },
                ),
                menu_separator(),
                menu_item(
                    "Delete Folder",
                    icon_name="trash",
                    danger=True,
                    attrs={
                        "hx-get": f"/notes/folders/{folder.fid}/delete",
                        "hx-target": "#dialog-slot",
                    },
                ),
            ]
        rows.append(
            li(".sidebar-row")[
                a(
                    ".sidebar-item",
                    {"aria-current": "true"} if scope.fid == folder.fid else {},
                    href=Scope(str(folder.fid)).page_url(),
                )[
                    icon("folder"),
                    span(".sidebar-item-label")[folder.name],
                    span(".sidebar-item-count")[str(folder.count)],
                ],
                popover_menu(
                    icon("ellipsis"),
                    items,
                    label=f"Actions for {folder.name}",
                    class_="row-menu",
                )
                if items
                else None,
            ]
        )
    return div(".notes-sidebar")[
        div(".sidebar-heading")[
            h1["Folders"],
            a(".notes-mobile", href="#pane-list")["Done"],
        ],
        ul(".sidebar-list")[rows],
        button(
            ".new-folder",
            type="button",
            hx_get="/notes/folders/new",
            hx_target="#dialog-slot",
        )[icon("folder-plus"), span["New Folder"]],
        a(".notes-settings", href="/settings#regional")[
            icon("clock"), span["Date & time settings"]
        ],
    ]


# ---- the list ---------------------------------------------------------------------------------


def _row(row: NoteRow, scope: Scope, selected: int | None, zone: ZoneInfo, clock: str) -> Element:
    url = scope.note_url(row.mid)
    return li[
        a(
            ".list-row.note-row",
            {"aria-current": "true"} if row.mid == selected else {},
            href=url,
            hx_get=url,
            hx_target="#pane-detail",
            hx_push_url="true",
            data_mid=str(row.mid),
            data_cn=str(row.change_number),
        )[
            div(".note-line")[
                div(".note-title")[row.title or "New Note"],
                span(".note-date")[list_date(row.modified, zone, clock=clock)],
            ],
            span(".note-snippet")[row.snippet] if row.snippet else None,
            div(".note-folder")[icon("folder", class_="icon-small"), span[row.folder]],
        ]
    ]


def list_pane(
    page: NotesPage,
    scope: Scope,
    selected: int | None,
    zone: ZoneInfo,
    clock: str,
    *,
    toolbar_csrf: str | None = None,
) -> Node:
    """A search or live refresh only needs the rows. Include the toolbar on full pages."""
    rows: Node
    if page.rows:
        rows = ul(".note-list")[[_row(r, scope, selected, zone, clock) for r in page.rows]]
    elif scope.query:
        rows = empty_state("search", "No Results", "Try another word or a different folder.")
    else:
        rows = empty_state("notebook", "No notes yet", "Choose New Note to start writing.")
    live = live_pane(
        "notes-live",
        url=scope.list_url(),
        watermark=page.watermark,
        content=div(".notes-scroll")[rows],
        class_="notes-live",
    )
    if toolbar_csrf is None:
        return live
    title = next((f.name for f in page.folders if f.fid == scope.fid), "All Notes")
    return div(".notes-list-wrap")[
        div(".notes-mobile.notes-mobile-header")[
            a(href="#pane-sidebar")[icon("chevron-left"), "Folders"],
            span[title],
            compose_button(scope, toolbar_csrf),
        ],
        form(
            ".pane-toolbar",
            method="get",
            action="/notes",
            role="search",
            hx_get="/notes/list",
            hx_trigger="input delay:250ms, submit",
            hx_target="#notes-live",
            hx_swap="outerHTML",
            hx_sync="this:replace",
            hx_push_url="false",
        )[
            icon("search"),
            input(
                "#notes-search.search-field",
                type="search",
                name="q",
                value=scope.query,
                placeholder="Search notes",
                maxlength="100",
                aria_label="Search notes",
                autocomplete="off",
            ),
            input(type="hidden", name="folder", value=scope.folder)
            if scope.folder != ALL
            else None,
        ],
        live,
    ]


# ---- the editor -------------------------------------------------------------------------------


def _compose_form(scope: Scope, csrf: str, form_id: str | None, *content: Node) -> Element:
    """The POST that makes a new note in the open folder (``hx-post`` on top for htmx)."""
    return form(
        f"#{form_id}.compose-form" if form_id else ".compose-form",
        method="post",
        action="/notes/new",
        hx_post="/notes/new",
        hx_target="#pane-detail",
        hidden=bool(form_id),
    )[
        input(type="hidden", name=CSRF_FIELD, value=csrf),
        input(type="hidden", name="folder", value=scope.folder),
        input(type="hidden", name="q", value=scope.query) if scope.query else None,
        content,
    ]


def _compose_submit(form_id: str | None = None) -> Element:
    """New Note may target a sibling form to avoid nesting forms in the editor."""
    return button(
        ".button.button-primary.write-note",
        {"form": form_id} if form_id else {},
        type="submit",
        aria_label="New Note",
        title="New Note",
    )[icon("square-pen"), span["New Note"]]


def compose_button(scope: Scope, csrf: str) -> Element:
    """Create a new note in the open folder."""
    return _compose_form(scope, csrf, None, _compose_submit())


def _format_menu() -> Element:
    items: list[Node] = [
        li(".format-row", role="group", aria_label="Text style")[
            [
                button(
                    f".format-button.format-{name}",
                    type="button",
                    aria_label=label,
                    title=label,
                    data_format=name,
                )[letter]
                for name, label, letter in INLINE_STYLES
            ]
        ],
        menu_separator(),
    ]
    items += [menu_item(label, attrs={"data-block": tag}) for tag, label in BLOCK_STYLES]
    items.append(menu_separator())
    items += [
        menu_item(label, icon_name=icon_name, attrs={"data-list": name})
        for name, label, icon_name in LIST_STYLES
    ]
    items.append(menu_separator())
    for label, name, tip in (
        ("Checklist", "list-checks", CHECKLIST_TIP),
        ("Table", "table", TABLE_TIP),
    ):
        items.append(
            menu_item(
                label, icon_name=name, attrs={"disabled": True, "aria-label": label, "title": tip}
            )
        )
    return popover_menu(
        icon("a-large-small"), items, label="Format", class_="format-menu tool-menu"
    )


def _move_menu(note: Note, folders: tuple[NotesFolder, ...]) -> Element:
    return popover_menu(
        icon("folder-input"),
        [
            menu_item(
                f.name,
                icon_name="folder",
                current=f.fid == note.fid,
                attrs={"data-move-fid": str(f.fid)},
            )
            for f in folders
        ],
        label="Move to Folder",
        class_="move-menu tool-menu",
        end=True,
    )


def editor(
    note: Note,
    folders: tuple[NotesFolder, ...],
    scope: Scope,
    csrf: str,
    zone: ZoneInfo,
    clock: str,
    watermark: int,
    *,
    is_new: bool = False,
) -> Element:
    """The detail pane: a live pane holding the toolbar, the date, and the Squire editor.

    ``notes.js`` sets ``data-live-editing`` on the form while there are unsaved changes (the live
    refresh then never replaces the text) and, with it, ``data-live-check``: ``data-check-url``
    plus the change number the editor holds (``live.js`` shows the "changed elsewhere" bar only
    when that check says the note changed)."""
    url = scope.note_url(note.mid)
    return div(
        "#note-live.live-pane.note-live",
        data_live_pane=True,
        data_watermark=str(watermark),
        hx_get=refresh_url(url, watermark),
        hx_trigger="sse:changed",
        hx_target="this",
        hx_swap="outerHTML",
        hx_sync="this:replace",
        hx_include="#note-cn",
        # The pane's hx-target="this" / hx-swap="outerHTML" are for its own refresh. htmx passes an
        # ancestor's hx-swap down, so without this New Note (target #pane-detail) and Delete Note
        # (target #dialog-slot) would replace those elements themselves and the page would lose
        # them (as live_pane does for the other apps).
        hx_disinherit="*",
    )[
        changed_elsewhere_notice(
            reload_url=url,
            target_id="note-live",
            message="This note changed somewhere else.",
        ),
        form(
            "#note-form.note-form",
            method="post",
            action=f"/notes/n/{note.mid}",
            data_note_form=True,
            data_mid=str(note.mid),
            data_save_url=f"/notes/n/{note.mid}",
            data_check_url=f"/notes/n/{note.mid}/check",
            data_move_url=f"/notes/n/{note.mid}/move",
            data_discard_url=f"/notes/n/{note.mid}/discard",
            data_list_url=scope.page_url(),
            data_new="1" if is_new else "0",
            data_purify=static_url("vendor/purify-3.4.17.min.js"),
            data_squire=static_url("vendor/squire-2.4.9.js"),
        )[
            input("#note-cn", type="hidden", name="cn", value=str(note.change_number)),
            div(".note-toolbar", role="toolbar", aria_label="Note")[
                a(".notes-mobile", href=scope.page_url())[icon("chevron-left"), "Notes"],
                div(".tool-group")[
                    _format_menu(),
                    [
                        button(
                            ".tool-button.tool-shortcut",
                            type="button",
                            aria_label=label,
                            title=label,
                            data_format=name,
                        )[icon(name)]
                        for name, label, _ in INLINE_STYLES[:3]
                    ],
                    button(
                        ".tool-button.tool-shortcut",
                        type="button",
                        data_list="ul",
                        title="Bulleted List",
                        aria_label="Bulleted List",
                    )[icon("list")],
                ],
                div(".tool-group")[
                    _move_menu(note, folders),
                    button(
                        ".tool-button.tool-danger",
                        type="button",
                        aria_label="Delete Note",
                        title="Delete Note",
                        hx_get=f"/notes/n/{note.mid}/delete" + scope.qs(),
                        hx_target="#dialog-slot",
                    )[icon("trash")],
                    _compose_submit(COMPOSE_FORM),
                ],
            ],
            div(".note-scroll")[
                div(".note-meta")[
                    icon("folder", class_="icon-small"),
                    span(".note-location")[note.folder],
                    span(".note-stamp", data_note_stamp=True)[
                        long_date(note.modified, zone, clock=clock)
                    ],
                ],
                div(
                    "#note-editor.note-editor",
                    aria_label="Note",
                    role="textbox",
                    aria_multiline="true",
                    aria_readonly="true",
                    data_note_editor=True,
                )[Markup(note.html)],
                noscript[p(".note-nojs")["Editing a note needs JavaScript."]],
            ],
            div(".note-footer")[
                button(
                    ".save-note",
                    type="button",
                    data_note_save=True,
                    aria_keyshortcuts="Control+S Meta+S",
                    hidden=True,
                )[icon("save", class_="icon-small"), "Save now"],
                p(".note-status", role="status", data_note_status=True),
            ],
        ],
        # not inside #note-form: a form inside a form is dropped by the HTML parser, and its end
        # tag would close the note form before the editor
        _compose_form(scope, csrf, COMPOSE_FORM),
    ]


def no_note(scope: Scope, csrf: str) -> Element:
    return div(".no-note")[
        empty_state(
            "notebook-pen", "No Note Selected", "Open a note from the list or start a new one."
        ),
        compose_button(scope, csrf),
    ]


def detail_page(content: Node) -> Page:
    """Only the detail pane's content, for an htmx swap into ``#pane-detail``."""
    return Page(title=TITLE, content=content, app=APP)


# ---- dialogs ------------------------------------------------------------------------------------


def folder_dialog(
    *, title: str, action: str, csrf: str, name: str, confirm: str, error: str = ""
) -> Element:
    """New folder / rename folder: a name."""
    return div(".dialog-backdrop", data_dismissable=True)[
        form(
            ".dialog-card.prompt-card",
            method="post",
            action=action,
            hx_post=action,
            hx_target="#dialog-slot",
            role="dialog",
            aria_modal="true",
            aria_labelledby="dialog-title",
        )[
            h2("#dialog-title")[title],
            input(type="hidden", name=CSRF_FIELD, value=csrf),
            input(
                ".edit-input",
                type="text",
                name="name",
                value=name,
                placeholder="Folder name",
                aria_label="Folder name",
                maxlength="100",
                required=True,
            ),
            p(".form-error")[error] if error else None,
            div(".dialog-actions")[
                button(".dialog-button.dialog-button-primary", type="submit")[confirm],
                a(".dialog-button", href="/notes", data_dismiss=True)["Cancel"],
            ],
        ]
    ]


def delete_note_dialog(note: Note, scope: Scope, csrf: str) -> Element:
    return confirm_dialog(
        title="Delete Note?",
        text=f"\u201c{note.title or 'New Note'}\u201d is deleted on the iPhone and the Mac too.",
        confirm_label="Delete Note",
        action=f"/notes/n/{note.mid}/delete",
        csrf_token=csrf,
        cancel_href=scope.note_url(note.mid),
        icon_name="trash",
        danger=True,
        fields={"folder": scope.folder, "q": scope.query},
    )


def delete_folder_dialog(
    folder: NotesFolder, csrf: str, inner_folders: int = 0, inner_notes: int = 0
) -> Element:
    """The question before deleting a folder. A delete takes the folders inside the folder (a Mac
    may nest them) and everything in those too, so the text counts them: ``inner_folders`` /
    ``inner_notes``."""
    count = folder.count
    text = (
        f"{count} note{'' if count == 1 else 's'} in it will be deleted"
        " on the iPhone and the Mac too."
        if count
        else "The folder goes away on the iPhone and the Mac too."
    )
    if inner_folders:
        text += (
            f" The {inner_folders} folder{'' if inner_folders == 1 else 's'} inside it"
            f" {'goes' if inner_folders == 1 else 'go'} with it, with"
            f" {inner_notes} note{'' if inner_notes == 1 else 's'}."
        )
    return confirm_dialog(
        title=f"Delete {folder.name}?",
        text=text,
        confirm_label="Delete Folder",
        action=f"/notes/folders/{folder.fid}/delete",
        csrf_token=csrf,
        cancel_href=Scope(str(folder.fid)).page_url(),
        icon_name="trash",
        danger=True,
    )


# ---- pages ------------------------------------------------------------------------------------


def notes_content(
    page: NotesPage,
    scope: Scope,
    selected: int | None,
    detail: Node,
    csrf: str,
    zone: ZoneInfo,
    clock: str,
) -> Node:
    """The three panes with ``detail`` (the editor or the empty state) in the third."""
    return [
        three_pane(
            sidebar_label="Folders",
            list_label="Notes",
            detail_label="Note",
            sidebar=sidebar(page, scope, csrf),
            list_pane=list_pane(page, scope, selected, zone, clock, toolbar_csrf=csrf),
            detail=detail,
        ),
        div("#dialog-slot"),
    ]


def notes_page(
    page: NotesPage,
    scope: Scope,
    selected: int | None,
    detail: Node,
    csrf: str,
    zone: ZoneInfo,
    clock: str,
) -> Page:
    return Page(
        title=TITLE,
        content=notes_content(page, scope, selected, detail, csrf, zone, clock),
        app=APP,
    )
