"""Mail settings: the sheet over the Mail page.

The sections in a left column,
the section's form on the right. Auto-Reply (a checkbox, Starts / Ends, the message, the status
line), Viewing (when a message is marked read, conversations, remote content and the senders it
is always loaded for) and Composing (quote the original in a reply, the signature). Every form is a
plain POST that comes back to the same section (``?saved=1`` says it worked, a refused form is
shown again with its reasons), so none of it needs JavaScript.
"""

from __future__ import annotations

from collections.abc import Sequence

from htpy import (
    Element,
    Node,
    button,
    div,
    form,
    h3,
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

from ...core.components.sheet import SheetSection, settings_sheet
from ...core.security import CSRF_FIELD
from .model import SIGNATURE_MAX, MailPrefs
from .settings_model import AUDIENCE_LABELS, REPLY_MAX, AutoReply

SECTIONS = (
    SheetSection("auto-reply", "Auto-Reply", "/mail/settings/auto-reply", "plane", "orange"),
    SheetSection("viewing", "Viewing", "/mail/settings/viewing", "eye", "blue"),
    SheetSection("composing", "Composing", "/mail/settings/composing", "pencil-line", "green"),
    SheetSection("rules", "Rules", "/mail/settings/rules", "funnel", "purple"),
)
#: The sections of the generic ``/mail/settings/{section}`` form handlers (Rules has its own).
SECTION_KEYS = tuple(section.key for section in SECTIONS if section.key != "rules")

_MARK_READ_LABELS = (
    ("now", "Right away"),
    ("2s", "After 2 seconds"),
    ("off", "Never"),
)


def _outcome(errors: Sequence[str], saved: bool) -> Node:
    if errors:
        return ul(".settings-errors", role="alert")[[li[text] for text in errors]]
    return p(".settings-saved", role="status")["Saved."] if saved else None


def _actions() -> Element:
    return div(".settings-actions")[button(".button.button-primary", type="submit")["Save changes"]]


def _form(section: str, csrf_token: str, *content: Node) -> Element:
    return form(
        f".settings-form.settings-{section}", method="post", action=f"/mail/settings/{section}"
    )[input(type="hidden", name=CSRF_FIELD, value=csrf_token), *content]


def auto_reply_form(
    values: AutoReply,
    csrf_token: str,
    *,
    zone: str,
    errors: Sequence[str] = (),
    saved: bool = False,
) -> Element:
    return _form(
        "auto-reply",
        csrf_token,
        _outcome(errors, saved),
        p(".settings-status")[values.status] if not errors else None,
        label(".check")[
            input(
                "#autoreply-enabled",
                type="checkbox",
                name="enabled",
                value="1",
                checked=values.enabled,
            ),
            span["Automatically reply to messages when I'm away"],
        ],
        h3["Schedule"],
        p(".settings-note")[
            f"Enter both dates in {zone}, or leave both blank to reply until you turn this off."
        ],
        div(".settings-row")[
            div(".field")[
                label(for_="autoreply-start")["Starts"],
                input("#autoreply-start", type="datetime-local", name="start", value=values.start),
            ],
            div(".field")[
                label(for_="autoreply-end")["Ends"],
                input("#autoreply-end", type="datetime-local", name="end", value=values.end),
            ],
        ],
        h3["Messages"],
        p(".settings-note")["Each sender receives one reply while you’re away."],
        div(".field")[
            label(for_="autoreply-internal")["Message to people in your organisation"],
            textarea(
                "#autoreply-internal.settings-textarea",
                name="internal",
                rows="5",
                maxlength=str(REPLY_MAX),
            )[values.internal],
        ],
        div(".field")[
            label(for_="autoreply-external")["Message to everyone else"],
            textarea(
                "#autoreply-external.settings-textarea",
                name="external",
                rows="5",
                maxlength=str(REPLY_MAX),
            )[values.external],
        ],
        div(".field")[
            label(for_="autoreply-audience")["Send the reply outside your organisation to"],
            select("#autoreply-audience", name="audience")[
                [
                    option(value=key, selected=key == values.audience)[text]
                    for key, text in AUDIENCE_LABELS.items()
                ]
            ],
        ],
        _actions(),
    )


def viewing_form(
    prefs: MailPrefs, csrf_token: str, *, errors: Sequence[str] = (), saved: bool = False
) -> Element:
    preferences = _form(
        "viewing",
        csrf_token,
        _outcome(errors, saved),
        div(".settings-group", role="radiogroup", aria_labelledby="mark-read-title")[
            h3("#mark-read-title")["Mark a message as read"],
            [
                label(".check")[
                    input(
                        type="radio",
                        name="mark_read",
                        value=value,
                        checked=prefs.mark_read == value,
                    ),
                    span[text],
                ]
                for value, text in _MARK_READ_LABELS
            ],
        ],
        label(".check")[
            input(
                "#viewing-threads",
                type="checkbox",
                name="threads",
                value="1",
                checked=prefs.threads,
            ),
            span["Organize by conversation"],
        ],
        h3["Privacy"],
        label(".check")[
            input(
                "#viewing-remote",
                type="checkbox",
                name="remote_all",
                value="1",
                checked=prefs.remote_all,
            ),
            span["Load remote content in messages"],
        ],
        p(".settings-note")[
            "Remote images can tell the sender you opened a message. Leave this off to choose "
            "which messages or senders can load images."
        ],
        _actions(),
    )
    # Each sender has its own Remove form. Nesting those in preferences breaks the first one.
    return div[preferences, _allowed_senders(prefs, csrf_token)]


def _allowed_senders(prefs: MailPrefs, csrf_token: str) -> Element:
    return div(".settings-group.settings-senders")[
        h3["Senders whose remote content is always loaded"],
        ul(".sender-list")[
            [
                li(".sender")[
                    span(".sender-address")[address or "A sender recorded without an address"],
                    form(".inline-form", method="post", action="/mail/settings/viewing/forget")[
                        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
                        input(type="hidden", name="key", value=key),
                        button(
                            ".button", type="submit", aria_label=f"Remove {address or 'sender'}"
                        )["Remove"],
                    ],
                ]
                for key, address in prefs.allowed_senders
            ]
        ]
        if prefs.allowed_senders
        else p(".settings-note")[
            "None yet. \u201cAlways for this sender\u201d on a message adds one."
        ],
    ]


def composing_form(
    prefs: MailPrefs, csrf_token: str, *, errors: Sequence[str] = (), saved: bool = False
) -> Element:
    return _form(
        "composing",
        csrf_token,
        _outcome(errors, saved),
        h3["Replies"],
        label(".check")[
            input(
                "#composing-include",
                type="checkbox",
                name="include_original",
                value="1",
                checked=prefs.include_original,
            ),
            span["Include the original message in a reply"],
        ],
        h3["Signature"],
        label(".check")[
            input(
                "#composing-signature-on",
                type="checkbox",
                name="signature_on",
                value="1",
                checked=prefs.signature_on,
            ),
            span["Add a signature to new messages and replies"],
        ],
        div(".field")[
            label(for_="composing-signature")["Signature text"],
            textarea(
                "#composing-signature.settings-textarea",
                name="signature",
                rows="5",
                maxlength=str(SIGNATURE_MAX),
                placeholder="Your name and contact details",
            )[prefs.signature],
            p(".settings-note")["Applies to messages you write in webmail."],
        ],
        _actions(),
    )


def settings_content(section: str, content: Node) -> Element:
    """The sheet for ``section`` (its form is ``content``), closing back to the Inbox."""
    return settings_sheet("Mail settings", SECTIONS, section, content, close_href="/mail")
