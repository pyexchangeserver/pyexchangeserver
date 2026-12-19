"""Contacts: the htpy pages and components.

Three panes show lists, contacts by letter and the contact card. Rows,
the card and the edit form are plain links and forms with htmx attributes on top; the edit form's
⊕/⊖ are posts to :mod:`.forms`' conversation, so nothing here needs script except the photo
shrinking and "select all" in ``contacts.js``.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from htpy import (
    Element,
    Node,
    a,
    button,
    div,
    form,
    h1,
    h2,
    img,
    input,
    label,
    li,
    nav,
    option,
    p,
    select,
    span,
    textarea,
    ul,
)

from ...core.components.dialog import confirm_dialog
from ...core.components.icons import icon
from ...core.components.layout import empty_state, three_pane
from ...core.components.live import live_pane
from ...core.components.menu import menu_item, menu_separator, popover_menu
from ...core.components.sheet import SheetSection, settings_sheet
from ...core.components.shell import APPS_BY_SLUG
from ...core.render import Page
from ...core.security import CSRF_FIELD
from .forms import DETAIL_ATTRIBUTES, FormState
from .model import (
    ADDRESS_PARTS,
    ADDRESS_SLOTS,
    DETAIL_FIELDS,
    DISPLAY_CHOICES,
    DISPLAY_FIRST_LAST,
    DISPLAY_LAST_FIRST,
    EMAIL_SLOTS,
    FILE_AS_AUTO,
    FILE_AS_CHOICES,
    FILE_AS_KEEP,
    IM_SLOTS,
    PHONE_SLOTS,
    SORT_CHOICES,
    Contact,
    ContactRow,
    ContactsPage,
    ContactsPrefs,
    Group,
    Names,
    address_of,
    free_slots,
    grouped_by_letter,
    groups_of,
    image_type,
    in_group,
)

APP = APPS_BY_SLUG["contacts"]
TITLE = "Contacts - Webmail"
LETTERS = (*"ABCDEFGHIJKLMNOPQRSTUVWXYZ", "#")
MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
GROUPS_NOTE = "Lists appear on the Mac and on the web, not on the iPhone."
DETAIL_LABELS = {attr: label_ for attr, label_, _key in DETAIL_FIELDS}


@dataclass(frozen=True, slots=True)
class Scope:
    """Which list is open and what is searched for; carried in every URL of the page."""

    group: int | None = None
    query: str = ""

    def qs(self, **extra: str | int) -> str:
        params: dict[str, str | int] = {}
        if self.group is not None:
            params["list"] = self.group
        if self.query:
            params["q"] = self.query
        params.update({k: v for k, v in extra.items() if v != ""})
        return f"?{urlencode(params)}" if params else ""

    def page_url(self) -> str:
        return "/contacts" + self.qs()

    def list_url(self) -> str:
        return "/contacts/list" + self.qs()

    def card_url(self, mid: int) -> str:
        return f"/contacts/c/{mid}" + self.qs()

    def edit_url(self, mid: int) -> str:
        return f"/contacts/c/{mid}/edit" + self.qs()


def long_date(day) -> str:  # noqa: ANN001 - a datetime.date
    return f"{MONTHS[day.month - 1]} {day.day}, {day.year}"


def tel_href(number: str) -> str:
    return "tel:" + re.sub(r"[^\d+*#,;]", "", number)


def web_href(url: str) -> str | None:
    """A safe link for a stored web page: http(s) only; a bare host gets ``https://``."""
    text = url.strip()
    if re.match(r"https?://\S+$", text, re.IGNORECASE):
        return text
    if re.match(r"[\w.-]+\.[a-z]{2,}(/\S*)?$", text, re.IGNORECASE):
        return "https://" + text
    return None


def maps_href(address: str) -> str:
    return "https://maps.apple.com/?q=" + quote(address)


def compose_href(address: str) -> str:
    """The compose link of a stored e-mail value: its bare address (a value stored as
    ``"Name" <addr>`` would otherwise be the whole text in the To line)."""
    return "/mail/compose?to=" + quote(address_of(address), safe="@")


def monogram(names: Names) -> str:
    letters = (names.first[:1] + names.last[:1]) or names.company[:1] or names.file_as[:1]
    return letters.upper() or "?"


def photo_node(mid: int, has_photo: bool, names: Names, *, size: str = "large") -> Node:
    if has_photo:
        return img(
            f".contact-photo.contact-photo-{size}",
            src=f"/contacts/c/{mid}/photo",
            alt="",
            width="36" if size == "small" else "80",
            loading="lazy" if size == "small" else "eager",
        )
    return span(f".contact-photo.contact-photo-{size}.monogram", aria_hidden="true")[
        monogram(names)
    ]


def name_markup(names: Names, fallback: str = "", display: str = DISPLAY_FIRST_LAST) -> Node:
    """The list's name: the surname (or the company, for a company card) in bold, written as the
    user's Display Order says (``First Last`` or ``Last, First``)."""
    if names.first or names.last:
        before = " ".join(part for part in (names.first, names.middle) if part)
        if display == DISPLAY_LAST_FIRST and names.last and before:
            return [
                span(".surname")[names.last],
                f", {before}",
                f" {names.suffix}" if names.suffix else None,
            ]
        return [
            f"{before} " if before and names.last else before,
            span(".surname")[names.last] if names.last else None,
            f" {names.suffix}" if names.suffix else None,
        ]
    if names.company or names.file_as:
        return span(".surname")[names.company or names.file_as]
    return span(".secondary")[fallback or "No Name"]


# ---- sidebar ----------------------------------------------------------------------------------


def sidebar(page: ContactsPage, scope: Scope, csrf: str) -> Element:
    """The Lists pane: All Contacts, then each group; a note says groups are not on the iPhone."""
    all_scope = Scope(query="")
    rows: list[Node] = [
        a(
            ".sidebar-item",
            {"aria-current": "true"} if scope.group is None else {},
            href=all_scope.page_url(),
        )[
            icon("contact"),
            span(".sidebar-item-label")["All Contacts"],
            span(".sidebar-item-count")[str(page.total)],
        ]
    ]
    for group in page.groups:
        current = scope.group == group.mid
        rows.append(
            div(".sidebar-row")[
                a(
                    ".sidebar-item",
                    {"aria-current": "true"} if current else {},
                    href=Scope(group=group.mid).page_url(),
                )[
                    icon("users"),
                    span(".sidebar-item-label")[group.name],
                    span(".sidebar-item-count")[str(len(group.members))],
                ],
                popover_menu(
                    icon("ellipsis"),
                    [
                        menu_item(
                            "Rename List",
                            icon_name="pencil",
                            attrs={
                                "hx-get": f"/contacts/groups/{group.mid}/rename",
                                "hx-target": "#dialog-slot",
                            },
                        ),
                        menu_item(
                            "Export vCard",
                            icon_name="download",
                            href=f"/contacts/groups/{group.mid}/vcard",
                        ),
                        menu_separator(),
                        menu_item(
                            "Delete List",
                            icon_name="trash",
                            danger=True,
                            attrs={
                                "hx-get": f"/contacts/groups/{group.mid}/delete",
                                "hx-target": "#dialog-slot",
                            },
                        ),
                    ],
                    label=f"List actions for {group.name}",
                    class_="row-menu",
                ),
            ]
        )
    return div(".contacts-sidebar")[
        div(".sidebar-heading.sidebar-heading-row")[
            h1["Contacts"],
            div(".sidebar-heading-end")[
                a(".icon-button", href="/contacts/settings", aria_label="Settings")[
                    icon("settings")
                ],
                a(".icon-button.mobile-only", href="#pane-list", aria_label="Back to contacts")[
                    icon("x")
                ],
            ],
        ],
        a(".button.button-primary.contact-create", href="/contacts/new" + scope.qs())[
            icon("user-plus"), "New contact"
        ],
        div(".sidebar-section-title.sidebar-heading-row")[
            "Lists",
            button(
                ".icon-button",
                type="button",
                aria_label="New List",
                hx_get="/contacts/groups/new",
                hx_target="#dialog-slot",
            )[icon("plus")],
        ],
        ul(".sidebar-list")[[li[row] for row in rows]],
        p(".sidebar-note")[GROUPS_NOTE],
    ]


# ---- the list ---------------------------------------------------------------------------------


def _row(
    row: ContactRow, scope: Scope, selected: int | None, display: str = DISPLAY_FIRST_LAST
) -> Element:
    current = {"aria-current": "true"} if row.mid == selected else {}
    name = row.names.display_by(display)
    address = address_of(row.emails[0]) if row.emails else ""
    subtitle = address or (row.names.company if row.names.first or row.names.last else "")
    return li(".contact-item")[
        input(
            ".contact-check",
            type="checkbox",
            name="mid",
            value=str(row.mid),
            aria_label=f"Select {name or address or 'contact'}",
        ),
        a(
            ".list-row.contact-row",
            current,
            href=scope.card_url(row.mid),
            hx_get=scope.card_url(row.mid),
            hx_target="#pane-detail",
            hx_push_url="true",
            data_mid=str(row.mid),
        )[
            photo_node(row.mid, row.has_photo, row.names, size="small"),
            span(".contact-summary")[
                span(".contact-name")[name_markup(row.names, address, display)],
                span(".contact-subtitle")[subtitle]
                if subtitle and name and subtitle != name
                else None,
            ],
        ],
    ]


def _external(member_name: str, address: str, remove_form: str) -> Element:
    """A group member that is no contact. Its remove button belongs to the form ``remove_form``
    (see :func:`_remove_member_form`): the row sits inside the selection form, and a form inside a
    form is dropped by the HTML parser (its end tag would close the selection form)."""
    return li(".contact-item.contact-external")[
        span(".contact-row.secondary")[member_name or address, " ", span(".secondary")[address]],
        button(".icon-button", type="submit", form=remove_form, aria_label="Remove from list")[
            icon("circle-minus")
        ],
    ]


def _remove_member_form(form_id: str, address: str, group: Group, csrf: str) -> Element:
    return form(
        f"#{form_id}.inline-form",
        method="post",
        action=f"/contacts/groups/{group.mid}/remove",
        hidden=True,
    )[
        input(type="hidden", name=CSRF_FIELD, value=csrf),
        input(type="hidden", name="address", value=address),
    ]


def letter_index(present: set[str]) -> Element:
    return nav(".letter-index", aria_label="Index")[
        [
            a(href=f"#letter-{'other' if letter == '#' else letter}")[letter]
            if letter in present
            else span(".dim")[letter]
            for letter in LETTERS
        ]
    ]


def list_body(
    page: ContactsPage,
    group: Group | None,
    scope: Scope,
    selected: int | None,
    csrf: str,
) -> list[Node]:
    """The rows of the open list by letter (a group shows its members; a member that is no contact
    of the user's is listed after them), plus the index bar."""
    rows = page.rows if group is None else tuple(r for r in page.rows if in_group(r, group))
    sections = grouped_by_letter(rows, page.prefs.sort)
    items: list[Node] = []
    remove_forms: list[Node] = []
    for letter, members in sections:
        items.append(
            li(".letter-header", id=f"letter-{'other' if letter == '#' else letter}")[letter]
        )
        items += [_row(row, scope, selected, page.prefs.display) for row in members]
    if group is not None:
        known = {e.casefold() for r in rows for e in r.emails}
        outside = [m for m in group.members if m.email.casefold() not in known]
        if outside:
            items.append(li(".letter-header")["Not in your contacts"])
            for index, member in enumerate(outside):
                form_id = f"remove-member-{index}"
                items.append(_external(member.name, member.email, form_id))
                remove_forms.append(_remove_member_form(form_id, member.email, group, csrf))
    if not items:
        if scope.query:
            empty: Node = empty_state("search", "No Results", "No contact matches the search.")
        elif group is not None:
            empty = empty_state("users", "No Contacts in This List", GROUPS_NOTE)
        else:
            empty = empty_state("contact", "No Contacts", "Choose New contact to add someone.")
        return [empty]
    return [
        form(
            "#contacts-selection.contacts-selection",
            method="post",
            action="/contacts/delete",
        )[
            input(type="hidden", name=CSRF_FIELD, value=csrf),
            div(".selection-bar", hidden=True, data_selection_bar=True)[
                span(".selection-count", data_selection_count=True),
                # Export is a GET form of its own, without the CSRF token: a token in a GET URL
                # lands in the browser history and the proxy's access log. contacts.js adds the
                # checked boxes to it when it is submitted.
                button(".button", type="submit", form="contacts-export", data_selection_needs=True)[
                    "Export vCard"
                ],
                # Delete asks first: the dialog names how many contacts go (on every device)
                button(
                    ".button.button-danger",
                    type="button",
                    hx_post="/contacts/delete/confirm",
                    hx_target="#dialog-slot",
                    data_selection_needs=True,
                )["Delete"],
                button(".button", type="button", data_selection_clear=True)["Done"],
            ],
            div(".contacts-scroll")[ul(".contact-list")[items]],
        ],
        form("#contacts-export", method="get", action="/contacts/vcard", hidden=True),
        remove_forms,
        letter_index({letter for letter, _rows in sections}),
    ]


def list_pane(
    page: ContactsPage, scope: Scope, selected: int | None, csrf: str, *, with_toolbar: bool = True
) -> Node:
    """The middle pane: toolbar (search, menus) and the live list. ``with_toolbar=False`` is the
    live pane alone (what a refresh or a search answers)."""
    group = next((g for g in page.groups if g.mid == scope.group), None)
    header: Node = None
    if group is not None:
        header = div(".list-header")[
            h2[group.name],
            p[f"{len(group.members)} member{'' if len(group.members) == 1 else 's'}"],
        ]
    live = live_pane(
        "contacts-live",
        url=scope.list_url(),
        watermark=page.watermark,
        content=[header, *list_body(page, group, scope, selected, csrf)],
        class_="contacts-live",
    )
    if not with_toolbar:
        return live
    menu_items: list[Node] = [
        menu_item("Select Contacts", icon_name="list-checks", attrs={"data-select-some": True}),
        menu_item("Select All Contacts", icon_name="list-checks", attrs={"data-select-all": True}),
        menu_item("Export All as vCard", icon_name="download", href="/contacts/vcard"),
    ]
    if group is not None:
        menu_items += [
            menu_item(
                "Export List as vCard",
                icon_name="download",
                href=f"/contacts/groups/{group.mid}/vcard",
            )
        ]
    return div(".contacts-list-wrap")[
        div(".pane-toolbar")[
            a(".icon-button.mobile-only", href="#pane-sidebar", aria_label="Show lists")[
                icon("panel-left")
            ],
            icon("search", class_="contacts-search-icon"),
            input(
                ".search-field",
                type="search",
                name="q",
                value=scope.query,
                placeholder="Search All Contacts" if group is None else f"Search {group.name}",
                aria_label="Search contacts",
                autocomplete="off",
                hx_get="/contacts/list",
                hx_trigger="input changed delay:250ms, search",
                hx_target="#contacts-live",
                hx_swap="outerHTML",
                hx_include="[name='list']",
                hx_push_url="false",
            ),
            input(type="hidden", name="list", value=str(scope.group)) if scope.group else None,
            a(
                ".icon-button.mobile-only",
                href="/contacts/new" + scope.qs(),
                aria_label="New contact",
            )[icon("user-plus")],
            popover_menu(
                icon("ellipsis"), menu_items, label="List actions", class_="list-menu", end=True
            ),
        ],
        live,
    ]


# ---- the card ---------------------------------------------------------------------------------


def _field(icon_name: str, label_text: str, value: Node) -> Element:
    return li(".card-field")[
        span(".field-icon")[icon(icon_name)],
        div(".field-body")[span(".field-label")[label_text], div(".field-value")[value]],
    ]


def card(
    contact: Contact,
    groups: Sequence[Group],
    scope: Scope,
    csrf: str,
    *,
    notice: str = "",
    display: str = DISPLAY_FIRST_LAST,
) -> Element:
    """The contact card with shortcuts for the first available email and phone number."""
    n = contact.names
    fields: list[Node] = []
    for entry in contact.phones:
        fields.append(_field("phone", entry.label, a(href=tel_href(entry.value))[entry.value]))
    for entry in contact.emails:
        fields.append(_field("mail", entry.label, a(href=compose_href(entry.value))[entry.value]))
    for entry in contact.messaging:
        fields.append(_field("message-circle", entry.label, entry.value))
    if contact.web_page:
        link = web_href(contact.web_page)
        fields.append(
            _field(
                "compass",
                "Homepage",
                a(href=link, target="_blank", rel="noopener noreferrer")[contact.web_page]
                if link
                else contact.web_page,
            )
        )
    for address in contact.addresses:
        fields.append(
            _field(
                "map-pin",
                address.label,
                a(href=maps_href(address.one_line), target="_blank", rel="noopener noreferrer")[
                    [div[line] for line in address.lines]
                ],
            )
        )
    if contact.birthday:
        fields.append(_field("cake", "Birthday", long_date(contact.birthday)))
    if contact.anniversary:
        fields.append(_field("calendar-heart", "Anniversary", long_date(contact.anniversary)))
    if contact.spouse:
        fields.append(_field("heart", "Spouse", contact.spouse))
    if n.nickname:
        fields.append(_field("user", "Nickname", n.nickname))
    if contact.notes:
        fields.append(_field("file-text", "Notes", div(".notes-text")[contact.notes]))
    emails = tuple(e.value for e in contact.emails)
    member_of = groups_of(emails, tuple(groups))
    others = [g for g in groups if g not in member_of]
    share = popover_menu(
        icon("share"),
        [menu_item("Export vCard", icon_name="download", href=f"/contacts/c/{contact.mid}/vcard")],
        label="Share",
        class_="card-menu",
        end=True,
    )
    plus = popover_menu(
        icon("plus"),
        [
            menu_item(
                "Create New Contact",
                icon_name="user",
                attrs={"hx-get": "/contacts/new" + scope.qs(), "hx-target": "#pane-detail"},
            ),
            menu_item(
                "Create New List",
                icon_name="users",
                attrs={"hx-get": "/contacts/groups/new", "hx-target": "#dialog-slot"},
            ),
        ],
        label="New",
        class_="card-menu",
        end=True,
    )
    more_items: list[Node] = [
        menu_item(
            f"Add to {g.name}",
            icon_name="users",
            attrs={
                "hx-post": f"/contacts/groups/{g.mid}/add",
                "hx-vals": json.dumps({"mid": contact.mid, "list": scope.group or ""}),
                "hx-target": "#pane-detail",
            },
        )
        for g in others
    ]
    more_items += [
        menu_item(
            f"Remove from {g.name}",
            icon_name="circle-minus",
            attrs={
                "hx-post": f"/contacts/groups/{g.mid}/remove-contact",
                "hx-vals": json.dumps({"mid": contact.mid, "list": scope.group or ""}),
                "hx-target": "#pane-detail",
            },
        )
        for g in member_of
    ]
    if more_items:
        more_items.append(menu_separator())
    more_items.append(
        menu_item(
            "Delete Contact",
            icon_name="trash",
            danger=True,
            attrs={"hx-get": f"/contacts/c/{contact.mid}/delete", "hx-target": "#dialog-slot"},
        )
    )
    more = popover_menu(icon("ellipsis"), more_items, label="More", class_="card-menu", end=True)
    return div("#contact-card.contact-card")[
        div(".card-toolbar")[
            a(".text-button.mobile-only", href=scope.page_url())[icon("chevron-left"), "Contacts"],
            a(
                ".button",
                href=scope.edit_url(contact.mid),
                hx_get=scope.edit_url(contact.mid),
                hx_target="#pane-detail",
            )[icon("pencil"), "Edit"],
            div(".card-toolbar-end")[share, plus, more],
        ],
        div(".card-column")[
            div(".card-head")[
                photo_node(contact.mid, contact.has_photo, n),
                div(".card-title")[
                    h2[n.display_by(display) or (emails[0] if emails else "No Name")],
                    p(".card-sub")[
                        " · ".join(part for part in (contact.job_title, contact.department) if part)
                    ]
                    if contact.job_title or contact.department
                    else None,
                    p(".card-sub")[n.company] if n.company and (n.first or n.last) else None,
                ],
            ],
            div(".card-actions")[
                a(".button", href=compose_href(emails[0]))[icon("mail"), "Email"]
                if emails
                else None,
                a(".button", href=tel_href(contact.phones[0].value))[icon("phone"), "Call"]
                if contact.phones
                else None,
            ]
            if emails or contact.phones
            else None,
            p(".form-error.card-notice", role="status")[notice] if notice else None,
            ul(".card-fields")[fields],
            div(".card-lists")[
                span(".field-label")["Lists"],
                ul(".chips")[
                    [li(".chip")[a(href=Scope(group=g.mid).page_url())[g.name],] for g in member_of]
                ],
            ]
            if member_of
            else None,
        ],
    ]


def no_contact() -> Element:
    return empty_state("contact", "No Contact Selected", "Choose a name to see contact details.")


# ---- the edit form ----------------------------------------------------------------------------


def _text(name: str, value: str, placeholder: str, *, error: str = "") -> Node:
    return input(
        ".edit-input",
        {"aria-invalid": "true"} if error else {},
        type="text",
        name=name,
        value=value,
        placeholder=placeholder,
        aria_label=placeholder,
        maxlength="256",
    )


def _op(op: str) -> dict[str, str]:
    """The htmx attributes of a ⊕/⊖: post the whole form with this ``op``; the form comes back."""
    return {
        "hx-post": "/contacts/edit/form",
        "hx-vals": json.dumps({"op": op}),
        "hx-target": "#contact-form",
        "hx-swap": "outerHTML",
    }


def _add_button(op: str, text: str, *, disabled: bool = False) -> Element:
    return button(
        ".add-row",
        _op(op) if not disabled else {},
        {"disabled": True} if disabled else {},
        type="button",
    )[icon("circle-plus"), span[text]]


def _remove_button(op: str, text: str) -> Element:
    return button(".remove-row", _op(op), type="button", aria_label=text)[icon("circle-minus")]


def _slot_select(
    name: str,
    slots: tuple[tuple[str, str, str], ...],
    rows: list[tuple[str, str]],
    current: str,
    aria: str,
) -> Element:
    return select(".edit-select", name=name, aria_label=aria)[
        [
            option(value=slot, selected=slot == current)[text]
            for slot, text in free_slots(slots, rows, keep=current)
        ]
    ]


def _list_section(
    title: str,
    section_name: str,
    slots: tuple[tuple[str, str, str], ...],
    rows: list[tuple[str, str]],
    *,
    full_note: str,
    error: str = "",
    kind: str = "text",
) -> Element:
    body: list[Node] = []
    for index, (slot, value) in enumerate(rows):
        body.append(
            div(".edit-row")[
                _remove_button(f"remove:{section_name}:{index}", f"Remove {title.lower()}"),
                _slot_select(f"{section_name}_slot", slots, rows, slot, f"{title} label"),
                input(
                    ".edit-input",
                    type=kind,
                    name=f"{section_name}_value",
                    value=value,
                    aria_label=title,
                    maxlength="256",
                ),
            ]
        )
    full = not free_slots(slots, rows)
    return div(".edit-section")[
        h2[title] if rows else None,
        body,
        p(".form-error")[error] if error else None,
        _add_button(f"add:{section_name}", f"Add {title.lower()}", disabled=full),
        p(".edit-note")[full_note] if full else None,
    ]


def photo_data_url(state: FormState) -> str | None:
    if state.data.photo_action != "replace" or not state.data.photo:
        return None
    try:
        kind = image_type(base64.b64decode(state.data.photo, validate=True))
    except ValueError:
        return None
    return f"data:{kind};base64,{state.data.photo}" if kind else None


def edit_form(
    state: FormState,
    errors: dict[str, str],
    csrf: str,
    scope: Scope,
    *,
    contact: Contact | None,
    banner: str = "",
) -> Element:
    """The edit form (a new contact when ``contact`` is None): Cancel, Save, then the sections."""
    data = state.data
    mid = contact.mid if contact is not None else None
    action = f"/contacts/c/{mid}" if mid is not None else "/contacts/new"
    cancel = scope.card_url(mid) if mid is not None else scope.page_url()
    names = Names(first=data.first, last=data.last, company=data.company)
    shown_photo = photo_data_url(state)
    has_stored = contact.has_photo if contact is not None else False
    keeping = data.photo_action == "keep" and has_stored
    photo: Node
    if shown_photo:
        photo = img(
            ".contact-photo.contact-photo-large", src=shown_photo, alt="", data_photo_preview=True
        )
    elif keeping and mid is not None:
        photo = img(
            ".contact-photo.contact-photo-large",
            src=f"/contacts/c/{mid}/photo",
            alt="",
            data_photo_preview=True,
        )
    else:
        photo = span(".contact-photo.contact-photo-large.monogram", data_photo_preview=True)[
            monogram(names)
        ]
    detail_rows: list[Node] = []
    for attr in DETAIL_ATTRIBUTES:
        if attr in state.show:
            detail_rows.append(
                div(".edit-row")[
                    _remove_button(f"remove:{attr}", f"Remove {DETAIL_LABELS[attr].lower()}"),
                    _text(attr, getattr(data, attr), DETAIL_LABELS[attr]),
                ]
            )
    if "file_as" in state.show:
        detail_rows.append(
            div(".edit-row")[
                _remove_button("remove:file_as", "Remove file as"),
                select(".edit-select.edit-select-wide", name="file_as", aria_label="File as")[
                    option(value=FILE_AS_AUTO, selected=data.file_as == FILE_AS_AUTO)[
                        "File as: automatic"
                    ],
                    [
                        option(value=name, selected=data.file_as == name)[f"File as: {text}"]
                        for name, text in FILE_AS_CHOICES
                    ],
                    option(value=FILE_AS_KEEP, selected=data.file_as == FILE_AS_KEEP)[
                        "File as: as it is now"
                    ],
                ],
            ]
        )
    addable: list[Node] = [
        menu_item(label_text, attrs=_op(f"add:detail:{attr}"))
        for attr, label_text, _key in DETAIL_FIELDS
        if attr not in state.show
    ]
    if "file_as" not in state.show:
        addable.append(menu_item("File As", attrs=_op("add:file_as")))
    address_rows: list[Node] = []
    taken = [(address.slot, "") for address in data.addresses]
    for index, address in enumerate(data.addresses):
        labels = {slot: text for slot, text, _p in ADDRESS_SLOTS}
        address_rows.append(
            div(".edit-address")[
                div(".edit-row")[
                    _remove_button(f"remove:address:{index}", "Remove address"),
                    select(".edit-select", name="address_slot", aria_label="Address label")[
                        [
                            option(value=slot, selected=slot == address.slot)[text]
                            for slot, text in free_slots(ADDRESS_SLOTS, taken, keep=address.slot)
                        ]
                    ],
                ],
                [
                    _text(f"address_{attr}", getattr(address, attr), part_label)
                    for attr, _suffix, part_label in ADDRESS_PARTS
                ],
            ]
        )
        del labels
    single: list[Node] = []
    for name, title, icon_label, kind in (
        ("web_page", "URL", "Homepage", "text"),
        ("birthday", "Birthday", "Birthday", "date"),
        ("anniversary", "Date", "Anniversary", "date"),
        ("spouse", "Related People", "Spouse", "text"),
    ):
        if name in state.show:
            single.append(
                div(".edit-section")[
                    h2[title],
                    div(".edit-row")[
                        _remove_button(f"remove:{name}", f"Remove {title.lower()}"),
                        input(
                            ".edit-input",
                            {"aria-invalid": "true"} if name in errors else {},
                            type=kind,
                            name=name,
                            value=getattr(data, name),
                            aria_label=icon_label,
                            maxlength="256",
                        ),
                    ],
                    p(".form-error")[errors[name]] if name in errors else None,
                ]
            )
        else:
            single.append(
                div(".edit-section.edit-section-closed")[
                    _add_button(f"add:{name}", f"Add {icon_label.lower()}")
                ]
            )
    return form(
        "#contact-form.contact-edit",
        method="post",
        action=action,
        hx_post=action,
        hx_target="#pane-detail",
        data_live_editing=True,
    )[
        input(type="hidden", name=CSRF_FIELD, value=csrf),
        input(type="hidden", name="cn", value=str(state.change_number)),
        input(type="hidden", name="mid", value=str(mid or 0)),
        input(type="hidden", name="list", value=str(scope.group)) if scope.group else None,
        input(type="hidden", name="q", value=scope.query) if scope.query else None,
        [input(type="hidden", name="show", value=name) for name in sorted(state.show)],
        input(type="hidden", name="photo_action", value=data.photo_action, data_photo_action=True),
        input(
            type="hidden",
            name="photo",
            value=data.photo if data.photo_action == "replace" else "",
            data_photo_data=True,
        ),
        div(".edit-toolbar")[
            a(
                ".text-button",
                href=cancel,
                hx_get=cancel if mid is not None else None,
                hx_target="#pane-detail",
            )["Cancel"],
            button(".button.button-primary", type="submit")["Save"],
        ],
        div(".edit-body")[
            h2["Edit contact" if contact else "New contact"],
            div(".changed-elsewhere.form-banner", role="alert")[
                icon("refresh-cw", class_="icon-small"),
                span[banner],
                a(".button", href=scope.edit_url(mid) if mid is not None else scope.page_url())[
                    "Reload"
                ],
            ]
            if banner
            else None,
            div(".edit-photo")[
                photo,
                div(".photo-actions")[
                    label(".text-button", for_="photo-file")["Edit photo"],
                    input(
                        "#photo-file.visually-hidden",
                        type="file",
                        accept="image/*",
                        data_photo_input=True,
                    ),
                    button(
                        ".text-button",
                        type="button",
                        data_photo_remove=True,
                        hidden=not (keeping or shown_photo),
                    )["Remove"],
                    p(".form-error")[errors["photo"]] if "photo" in errors else None,
                ],
            ],
            div(".edit-section")[
                _text("first", data.first, "First name", error=errors.get("first", "")),
                _text("last", data.last, "Last name"),
                p(".form-error")[errors["first"]] if "first" in errors else None,
                detail_rows,
                popover_menu(
                    [icon("circle-plus"), span["Contact Details"]],
                    addable,
                    label="Add contact detail",
                    class_="add-menu",
                )
                if addable
                else None,
            ],
            _list_section(
                "Phone",
                "phone",
                PHONE_SLOTS,
                data.phones,
                full_note=f"All {len(PHONE_SLOTS)} phone labels Exchange has are in use.",
                error=errors.get("phones", ""),
                kind="tel",
            ),
            _list_section(
                "Email",
                "email",
                EMAIL_SLOTS,
                data.emails,
                full_note="Exchange keeps three e-mail addresses per contact.",
                error=errors.get("emails", ""),
                kind="email",
            ),
            single[0],
            div(".edit-section")[
                h2["Address"] if address_rows else None,
                address_rows,
                p(".form-error")[errors["addresses"]] if "addresses" in errors else None,
                _add_button("add:address", "Add address", disabled=len(data.addresses) >= 3),
                p(".edit-note")["Exchange keeps a home, a work and an other address."]
                if len(data.addresses) >= 3
                else None,
            ],
            single[1],
            single[2],
            single[3],
            _list_section(
                "Instant Message",
                "im",
                IM_SLOTS,
                data.messaging,
                full_note="Exchange keeps three instant-message addresses per contact.",
                error=errors.get("messaging", ""),
            ),
            div(".edit-section")[
                h2["Notes"],
                textarea(".edit-input.edit-notes", name="notes", rows="5", aria_label="Notes")[
                    data.notes
                ],
                p(".form-error")[errors["notes"]] if "notes" in errors else None,
            ],
            button(
                ".delete-contact",
                type="button",
                hx_get=f"/contacts/c/{mid}/delete",
                hx_target="#dialog-slot",
            )["Delete Contact"]
            if mid is not None
            else None,
        ],
    ]


# ---- dialogs ----------------------------------------------------------------------------------


def prompt_dialog(
    *, title: str, action: str, csrf: str, value: str = "", confirm: str, error: str = ""
) -> Element:
    """A small card asking for one name (new / rename list), posting to ``action``."""
    return div(".dialog-backdrop", data_dismissable=True)[
        form(
            ".dialog-card.prompt-card",
            method="post",
            action=action,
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
                value=value,
                placeholder="List name",
                aria_label="List name",
                maxlength="256",
                required=True,
                autofocus=True,
            ),
            p(".form-error")[error] if error else None,
            div(".dialog-actions")[
                button(".dialog-button.dialog-button-primary", type="submit")[confirm],
                a(".dialog-button", href="/contacts", data_dismiss=True)["Cancel"],
            ],
        ]
    ]


def delete_contact_dialog(contact: Contact, scope: Scope, csrf: str) -> Element:
    return confirm_dialog(
        title="Delete Contact?",
        text=f"{contact.names.display or 'This contact'} is deleted on the iPhone and the Mac too.",
        confirm_label="Delete Contact",
        action=f"/contacts/c/{contact.mid}/delete",
        csrf_token=csrf,
        cancel_href=scope.card_url(contact.mid),
        icon_name="trash",
        danger=True,
        fields={"list": str(scope.group)} if scope.group else None,
    )


def delete_many_dialog(count: int, extra: int, mids: Sequence[int], csrf: str) -> Element:
    """The question before the selection bar's Delete: ``count`` contacts go now (``mids``; at
    most 500 are deleted at a time), ``extra`` more were selected and are kept."""
    noun = "Contact" if count == 1 else "Contacts"
    text = (
        f"{count} contact{'' if count == 1 else 's'} "
        f"{'is' if count == 1 else 'are'} deleted on the iPhone and the Mac too."
    )
    if extra:
        text += f" The other {extra} selected stay: at most {count} are deleted at once."
    return confirm_dialog(
        title=f"Delete {count} {noun}?",
        text=text,
        confirm_label=f"Delete {count} {noun}",
        action="/contacts/delete",
        csrf_token=csrf,
        cancel_href="/contacts",
        icon_name="trash",
        danger=True,
        fields={"mids": ",".join(str(mid) for mid in mids)},
    )


def delete_group_dialog(group: Group, csrf: str) -> Element:
    return confirm_dialog(
        title=f"Delete {group.name}?",
        text="The list goes away on the Mac and the web. The contacts in it stay.",
        confirm_label="Delete List",
        action=f"/contacts/groups/{group.mid}/delete",
        csrf_token=csrf,
        cancel_href=Scope(group=group.mid).page_url(),
        icon_name="trash",
        danger=True,
    )


# ---- pages ------------------------------------------------------------------------------------


def contacts_content(
    page: ContactsPage, scope: Scope, selected: int | None, detail: Node, csrf: str
) -> Node:
    """The three panes with ``detail`` (a card, a form or the empty state) in the third."""
    return [
        three_pane(
            sidebar_label="Lists",
            list_label="Contacts",
            detail_label="Contact",
            sidebar=sidebar(page, scope, csrf),
            list_pane=list_pane(page, scope, selected, csrf),
            detail=detail,
        ),
        div("#dialog-slot"),
    ]


def contacts_page(
    page: ContactsPage, scope: Scope, selected: int | None, detail: Node, csrf: str
) -> Page:
    return Page(title=TITLE, content=contacts_content(page, scope, selected, detail, csrf), app=APP)


def detail_page(detail: Node) -> Page:
    """Only the detail pane's content, for an htmx swap into ``#pane-detail``."""
    return Page(title=TITLE, content=detail, app=APP)


# ---- settings -----------------------------------------------------------------------------------

SETTINGS_SECTIONS = (SheetSection("general", "Names", "/contacts/settings", "contact", "blue"),)


def settings_form(prefs: ContactsPrefs, csrf: str, *, saved: bool = False) -> Element:
    """Sort Order and Display Order: plain selects in a form; Save posts them."""
    return form(
        ".settings-form",
        method="post",
        action="/contacts/settings",
    )[
        input(type="hidden", name=CSRF_FIELD, value=csrf),
        p(".edit-note")["Choose how names appear in Contacts on the web."],
        div(".field-row")[
            label(for_="sort")["Sort list by"],
            select("#sort.edit-select", name="sort")[
                [
                    option(value=value, selected=value == prefs.sort)[text]
                    for value, text in SORT_CHOICES
                ]
            ],
        ],
        div(".field-row")[
            label(for_="display")["Show names as"],
            select("#display.edit-select", name="display")[
                [
                    option(value=value, selected=value == prefs.display)[
                        Names(first="Sam", last="Lee").display_by(value)
                    ]
                    for value, _ in DISPLAY_CHOICES
                ]
            ],
        ],
        p(".form-banner", role="status")["Saved."] if saved else None,
        div(".settings-actions")[
            a(".button", href="/contacts")["Done" if saved else "Cancel"],
            button(".button.button-primary", type="submit")["Save"],
        ],
    ]


def settings_page(page: ContactsPage, csrf: str, *, saved: bool = False) -> Page:
    """The Contacts page with the settings sheet over it (``/contacts/settings``)."""
    sheet = settings_sheet(
        "Contacts Settings",
        SETTINGS_SECTIONS,
        "general",
        settings_form(page.prefs, csrf, saved=saved),
        close_href="/contacts",
    )
    return Page(
        title="Contacts Settings - Webmail",
        content=[contacts_content(page, Scope(), None, no_contact(), csrf), sheet],
        app=APP,
    )
