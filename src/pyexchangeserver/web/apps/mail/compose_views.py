"""Mail: the compose panel.

A panel docked at the bottom right of the page:
the title bar, the toolbar, the To field with chips and
suggestions, "Cc/Bcc, From:" that opens the Cc, Bcc and From rows, the subject, the format bar
(Aa), the Squire editor, the attachment chips and the "Save this message as a draft?" dialog.

It is built by the server and driven by ``compose.js``: every gesture is a plain POST (save, send,
attach, remove, discard; ``compose_routes.py``). The editor's starting HTML travels in a hidden
``<textarea>`` (escaped text, never markup in the page), so the server writes no ``style=`` of its
own. Nothing here works without JavaScript: composing a message needs the editor.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from htpy import (
    Element,
    a,
    button,
    div,
    form,
    h2,
    input,
    label,
    li,
    option,
    p,
    select,
    span,
    textarea,
    ul,
)

from ....scheduledsend import MAX_AHEAD, PAST_GRACE
from ...core.components.icons import icon
from ...core.security import CSRF_FIELD
from .drafts import ComposeSeed, Person
from .views import size_text

#: What ``<input type="datetime-local">`` takes and sends.
LOCAL_FORMAT = "%Y-%m-%dT%H:%M"

PANEL_ID = "compose"


def _chip(person: Person, *, locked: bool) -> Element:
    return span(
        ".chip",
        data_name=person.name,
        data_address=person.address,
        title=person.address,
    )[
        span(".chip-label")[person.name or person.address],
        None
        if locked
        else button(
            ".chip-remove", type="button", aria_label=f"Remove {person.name or person.address}"
        )[icon("x", class_="icon-small")],
    ]


def _recipient_row(
    field: str, text: str, people: tuple[Person, ...], *, hidden: bool, locked: bool
) -> Element:
    return div(
        ".compose-row.compose-recipients",
        {"hidden": True} if hidden else {},
        data_field=field,
        data_extra=True if field != "to" else None,
    )[
        label(".compose-label", for_=f"compose-{field}")[text],
        div(".chips", data_chips=field)[
            [_chip(person, locked=locked) for person in people],
            input(
                f"#compose-{field}.chip-input",
                type="text",
                autocomplete="off",
                placeholder="Name or email address" if field == "to" and not people else None,
                autocapitalize="off",
                spellcheck="false",
                role="combobox",
                aria_autocomplete="list",
                aria_expanded="false",
                aria_controls="compose-suggestions",
                aria_label=text.rstrip(":"),
                data_chip_input=field,
                disabled=locked,
            ),
        ],
    ]


def _attachment(
    seed_mid: int | None, number: int, name: str, size: int, *, locked: bool
) -> Element:
    base = f"/mail/message/{seed_mid}/attachment/{number}" if seed_mid else ""
    return li(".compose-file", data_number=str(number), data_size=str(size))[
        icon("paperclip", class_="icon-small"),
        a(".compose-file-name", href=base, target="_blank", rel="noopener")[name or "attachment"]
        if base
        else span(".compose-file-name")[name or "attachment"],
        span(".secondary")[size_text(size)],
        None
        if locked
        else button(
            ".chip-remove", type="button", aria_label=f"Remove {name}", data_remove_file=True
        )[icon("x", class_="icon-small")],
    ]


def _forward_file(number: int, name: str, size: int) -> Element:
    return li(
        ".compose-file.compose-forward-file",
        data_forward_number=str(number),
        data_size=str(size),
    )[
        icon("paperclip", class_="icon-small"),
        span(".compose-file-name")[name or "attachment"],
        span(".secondary")[size_text(size)],
        button(
            ".chip-remove", type="button", aria_label=f"Remove {name}", data_remove_forward=True
        )[icon("x", class_="icon-small")],
    ]


def _format_bar() -> Element:
    def tool(name: str, icon_name: str, text: str, *, toggle: bool = True) -> Element:
        return button(
            ".tool-button.fmt-button",
            type="button",
            data_fmt=name,
            aria_label=text,
            aria_pressed="false" if toggle else None,
            title=text,
        )[icon(icon_name)]

    return div(".compose-format", hidden=True, role="toolbar", aria_label="Formatting")[
        tool("bold", "bold", "Bold"),
        tool("italic", "italic", "Italic"),
        tool("underline", "underline", "Underline"),
        tool("strikethrough", "strikethrough", "Strikethrough"),
        span(".fmt-gap"),
        tool("link", "link", "Link", toggle=False),
        tool("bullets", "list", "Bulleted list"),
        tool("numbers", "list-ordered", "Numbered list"),
        tool("quote", "quote", "Quote"),
        span(".fmt-gap"),
        tool("clear", "eraser", "Clear formatting", toggle=False),
    ]


def _save_dialog() -> Element:
    return div(".dialog-backdrop.compose-dialog", hidden=True)[
        div(".dialog-card", role="alertdialog", aria_modal="true", aria_labelledby="save-title")[
            icon("file-pen-line", class_="dialog-icon"),
            h2("#save-title")["Save this message as a draft?"],
            p["You can finish it later from Drafts."],
            div(".dialog-actions")[
                button(".dialog-button.dialog-button-primary", type="button", data_choice="save")[
                    "Save"
                ],
                button(".dialog-button", type="button", data_choice="discard")["Don't Save"],
                button(".dialog-button", type="button", data_choice="cancel")["Cancel"],
            ],
        ]
    ]


def _later_dialog(zone: ZoneInfo, now: datetime) -> Element:
    """Send later: the date and time the message is to go out, in the user's time zone."""
    low = (now - PAST_GRACE).astimezone(zone).strftime(LOCAL_FORMAT)
    high = (now + MAX_AHEAD).astimezone(zone).strftime(LOCAL_FORMAT)
    return div(".dialog-backdrop.compose-later", hidden=True)[
        div(".dialog-card", role="dialog", aria_modal="true", aria_labelledby="later-title")[
            icon("calendar-clock", class_="dialog-icon"),
            h2("#later-title")["Send later"],
            p[label(for_="compose-later-when")["Send this message on"],],
            input(
                "#compose-later-when",
                type="datetime-local",
                name="when",
                min=low,
                max=high,
                required=True,
                data_later="when",
            ),
            p(".secondary")[
                f"Choose a time up to a year ahead in {zone.key or 'UTC'}. "
                "You can change or cancel the message in Scheduled."
            ],
            p(".compose-later-error", role="alert", hidden=True, data_later="error"),
            div(".dialog-actions")[
                button(".dialog-button.dialog-button-primary", type="button", data_later="go")[
                    "Schedule"
                ],
                button(".dialog-button", type="button", data_later="cancel")["Cancel"],
            ],
        ]
    ]


def _chosen_identity(seed: ComposeSeed) -> str:
    """The address the message goes out from, as the collapsed fields' summary names it: the one
    the From menu has selected (a reply to mail sent to an alias is from that alias), not the
    first address of the account."""
    chosen = next(
        (i for i in seed.identities if i.address.casefold() == seed.sender.casefold()), None
    )
    if chosen is None and seed.identities:
        chosen = seed.identities[0]
    return chosen.text if chosen is not None else ""


def compose_panel(
    seed: ComposeSeed,
    csrf_token: str,
    zone: ZoneInfo | None = None,
    now: datetime | None = None,
) -> Element:
    """The panel for ``seed`` (a blank message, a reply, a forward or a reopened draft). ``zone``
    is the user's time zone, which Send later asks the time in. A ``locked`` seed can be sent as it
    is and not changed: the panel shows it, and has nothing to change it with."""
    has_extra = bool(seed.cc or seed.bcc)
    locked = seed.locked
    from_options = [
        option(value=i.address, selected=i.address.casefold() == seed.sender.casefold())[i.text]
        for i in seed.identities
    ]
    files = [
        _attachment(seed.mid, a_.number, a_.name, a_.size, locked=locked) for a_ in seed.attachments
    ]
    files += [_forward_file(a_.number, a_.name, a_.size) for a_ in seed.forward_files]
    return div(
        f"#{PANEL_ID}.compose-panel",
        role="dialog",
        aria_label=seed.title,
        data_compose_id=seed.compose_id,
        data_mid=str(seed.mid) if seed.mid is not None else None,
        data_cn=str(seed.change_number) if seed.change_number is not None else None,
        data_source=seed.source,
        data_source_id=seed.source_id or None,
        data_forward_from=str(seed.forward_from) if seed.forward_from is not None else None,
        data_size_cap=str(seed.size_cap) if seed.size_cap else None,
        data_locked=locked,
    )[
        form(".compose-form", method="post", action="/mail/compose/send", novalidate=True)[
            input(type="hidden", name=CSRF_FIELD, value=csrf_token),
            input(type="hidden", name="in_reply_to", value=seed.in_reply_to),
            input(type="hidden", name="references", value=seed.references),
            div(".compose-bar")[
                icon("mail-pen"),
                span(".compose-title", id="compose-title")[seed.title],
                button(
                    ".tool-button",
                    type="button",
                    data_compose="save",
                    aria_label="Save draft",
                    aria_keyshortcuts="Control+s Meta+s",
                    title="Save draft (Ctrl or ⌘ + S)",
                )[icon("save")],
                button(
                    ".tool-button",
                    type="button",
                    data_compose="expand",
                    aria_label="Expand",
                    aria_pressed="false",
                    title="Expand",
                )[icon("maximize-2")],
                button(
                    ".tool-button",
                    type="button",
                    data_compose="close",
                    aria_label="Close",
                    title="Close",
                )[icon("x")],
            ],
            p(".compose-notice")[seed.notice] if seed.notice else None,
            div(".compose-fields")[
                _recipient_row("to", "To:", seed.to, hidden=False, locked=locked),
                _recipient_row("cc", "Cc:", seed.cc, hidden=not has_extra, locked=locked),
                _recipient_row("bcc", "Bcc:", seed.bcc, hidden=not has_extra, locked=locked),
                div(
                    ".compose-row.compose-from",
                    {"hidden": True} if not has_extra else {},
                    data_extra=True,
                )[
                    label(".compose-label", for_="compose-from")["From:"],
                    select("#compose-from", name="from", disabled=locked)[from_options],
                ],
                button(
                    ".compose-more",
                    {"hidden": True} if has_extra else {},
                    type="button",
                    data_compose="more",
                )[f"Cc/Bcc, From: {_chosen_identity(seed)}"],
                div(".compose-row")[
                    input(
                        "#compose-subject.compose-subject",
                        type="text",
                        name="subject",
                        value=seed.subject,
                        placeholder="Subject",
                        aria_label="Subject",
                        autocomplete="off",
                        maxlength="500",
                        readonly=locked,
                    )
                ],
            ],
            ul("#compose-suggestions.compose-suggest", hidden=True, role="listbox"),
            None if locked else _format_bar(),
            div(
                "#compose-editor.compose-editor",
                aria_label="Message",
                role="textbox",
                aria_multiline="true",
                aria_readonly="true" if locked else None,
            ),
            textarea("#compose-initial", hidden=True, readonly=True, aria_hidden="true")[seed.body],
            ul(".compose-files", hidden=not files)[files],
            p(".compose-status", role="status", aria_live="polite"),
            div(".compose-conflict", hidden=True, role="alert")[
                span["This draft was changed on another device."],
                None
                if locked
                else button(".button", type="button", data_compose="keep")["Keep mine"],
                button(".button", type="button", data_compose="reload")["Reload"],
            ],
            div(".compose-gone", hidden=True, role="alert")[
                span["This draft was deleted or sent on another device."],
                None
                if locked
                else [
                    button(".button", type="button", data_compose="unhold", hidden=True)[
                        "Cancel sending"
                    ],
                    button(".button", type="button", data_compose="savenew")["Save as New Draft"],
                ],
            ],
            _compose_tools(locked=locked),
        ],
        _save_dialog(),
        _later_dialog(zone or ZoneInfo("UTC"), now or datetime.now(UTC)),
    ]


def _compose_tools(*, locked: bool) -> Element:
    def tool(name: str, glyph: str, text: str) -> Element:
        return button(
            ".tool-button",
            type="button",
            data_compose=name,
            aria_label=text,
            title=text,
            aria_pressed="false" if name == "format" else None,
        )[icon(glyph)]

    editing = [
        tool("attach", "paperclip", "Attach a file"),
        input("#compose-file", type="file", multiple=True, hidden=True, data_compose="file"),
        tool("format", "type", "Format"),
        span(".fmt-gap"),
        tool("undo", "undo-2", "Undo"),
        tool("redo", "redo-2", "Redo"),
    ]
    return div(".compose-tools")[
        None if locked else editing,
        button(
            ".tool-button.compose-later-button",
            type="button",
            data_compose="later",
            aria_label="Send later",
            title="Send later",
        )[icon("calendar-clock"), span["Send later"]],
        button(".button.button-primary.compose-send", type="submit", data_compose="send")[
            icon("send", class_="icon-small"), "Send"
        ],
    ]
