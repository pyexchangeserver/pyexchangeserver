"""Mail settings, Rules: the list and the editor form (server-rendered, no JavaScript)."""

from __future__ import annotations

from collections.abc import Sequence

from htpy import (
    Element,
    Node,
    a,
    button,
    details,
    div,
    fieldset,
    form,
    h3,
    input,
    label,
    legend,
    li,
    option,
    p,
    select,
    span,
    summary,
    textarea,
    ul,
)

from ....rules import editor, safeguards
from ....rules.editor import RuleSpec
from ...core.security import CSRF_FIELD
from .rules_model import FormData, RuleRow

BASE = "/mail/settings/rules"
SENDS_BADGE = "Sends mail"


def _outcome(errors: Sequence[str], saved: bool) -> Node:
    if errors:
        return ul(".settings-errors", role="alert")[[li[text] for text in errors]]
    return p(".settings-saved", role="status")["Saved."] if saved else None


def _post_button(
    rule_id: str, action: str, text: str, csrf_token: str, *, aria: str, danger: bool = False
) -> Element:
    return form(".inline-form", method="post", action=f"{BASE}/{rule_id}/{action}")[
        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
        button(".button" + (".button-danger" if danger else ""), type="submit", aria_label=aria)[
            text
        ],
    ]


def _confirm_form(row: RuleRow, csrf_token: str, *, two_step: bool) -> Element:
    """The password (and code) that turns on a rule an email program wrote."""
    field = f"confirm-{row.rule_id}"
    return form(".rule-confirm", method="post", action=f"{BASE}/{row.rule_id}/confirm")[
        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
        p(".settings-note")[
            "An email program added or changed this rule. It sends nothing until you confirm it "
            "here with your password" + (" and a code." if two_step else ".")
        ],
        label(for_=f"{field}-password")["Password"],
        input(
            f"#{field}-password",
            type="password",
            name="password",
            autocomplete="current-password",
            required=True,
        ),
        (
            [
                label(for_=f"{field}-code")["Code"],
                input(
                    f"#{field}-code",
                    type="text",
                    name="code",
                    inputmode="numeric",
                    autocomplete="one-time-code",
                ),
            ]
            if two_step
            else None
        ),
        button(".button.button-primary", type="submit", aria_label=f"Confirm {row.name}")[
            "Confirm and turn on"
        ],
    ]


def _ask_form(ask: tuple[str, str], csrf_token: str, two_step: bool) -> Element:
    """The password (and code) a change of the order or of what stops the rules asks for, on the
    action it was made from."""
    action, question = ask
    return form(".rule-confirm", method="post", action=action)[
        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
        p(".settings-note")[
            question + " Confirm it with your password" + (" and a code." if two_step else ".")
        ],
        label(for_="ask-password")["Password"],
        input(
            "#ask-password",
            type="password",
            name="password",
            autocomplete="current-password",
            required=True,
        ),
        (
            [
                label(for_="ask-code")["Code"],
                input(
                    "#ask-code",
                    type="text",
                    name="code",
                    inputmode="numeric",
                    autocomplete="one-time-code",
                ),
            ]
            if two_step
            else None
        ),
        button(".button.button-primary", type="submit")["Confirm"],
    ]


def _rule_item(row: RuleRow, csrf_token: str, two_step: bool = False) -> Element:
    name = row.name
    controls: list[Node] = []
    if row.editable:
        controls.append(
            a(".button", href=f"{BASE}/{row.rule_id}", aria_label=f"Edit {name}")["Edit"]
        )
    if row.awaiting:
        controls.append(_confirm_form(row, csrf_token, two_step=two_step))
    elif row.enabled:
        controls.append(
            _post_button(row.rule_id, "disable", "Turn off", csrf_token, aria=f"Turn off {name}")
        )
    elif row.sends:
        # Turning on a rule that sends mail asks for the password: it goes through the edit form
        # (a rule made in another program that cannot be edited here is turned on there).
        if row.editable:
            controls.append(
                a(".button", href=f"{BASE}/{row.rule_id}", aria_label=f"Turn on {name}")["Turn on"]
            )
    else:
        controls.append(
            _post_button(row.rule_id, "enable", "Turn on", csrf_token, aria=f"Turn on {name}")
        )
    if not row.first:
        controls.append(_post_button(row.rule_id, "up", "Up", csrf_token, aria=f"Move {name} up"))
    if not row.last:
        controls.append(
            _post_button(row.rule_id, "down", "Down", csrf_token, aria=f"Move {name} down")
        )
    controls.append(
        _post_button(
            row.rule_id, "delete", "Delete", csrf_token, aria=f"Delete {name}", danger=True
        )
    )
    return li(".rule" + ("" if row.enabled else ".rule-off"))[
        div(".rule-head")[
            span(".rule-name")[name],
            span(".rule-badge")[SENDS_BADGE] if row.sends else None,
            span(".rule-state")[
                "Waiting for your confirmation" if row.awaiting else "On" if row.enabled else "Off"
            ],
        ],
        ul(".rule-summary")[[li[line] for line in row.summary]],
        div(".rule-controls")[controls],
    ]


def list_content(
    rows: Sequence[RuleRow],
    csrf_token: str,
    *,
    errors: Sequence[str] = (),
    saved: bool = False,
    two_step: bool = False,
    ask: tuple[str, str] | None = None,
) -> Element:
    return div(".settings-form.settings-rules")[
        _outcome(errors, saved),
        _ask_form(ask, csrf_token, two_step) if ask else None,
        p(".settings-note")[
            "Rules run on each message that arrives in your Inbox, in this order. They are the "
            "same rules your mail programs show."
        ],
        div(".settings-actions")[a(".button.button-primary", href=f"{BASE}/new")["New rule"]],
        ul(".rule-list")[[_rule_item(row, csrf_token, two_step) for row in rows]]
        if rows
        else p(".settings-note")["You have no rules."],
    ]


def _lines(values: Sequence[str]) -> str:
    return "\n".join(values)


def _area(name: str, label_text: str, values: Sequence[str], hint: str = "") -> Element:
    return div(".field")[
        label(for_=f"rule-{name}")[label_text],
        textarea(
            f"#rule-{name}.settings-textarea",
            name=name,
            rows="2",
            maxlength="2000",
            aria_describedby=f"rule-{name}-hint" if hint else None,
        )[_lines(values)],
        p(f"#rule-{name}-hint.settings-note")[hint] if hint else None,
    ]


def _folder_select(
    name: str, label_text: str, folders: Sequence[tuple[int, str]], current: int | None
) -> Element:
    return div(".field")[
        label(for_=f"rule-{name}")[label_text],
        select(f"#rule-{name}", name=name)[
            option(value="")["(none)"],
            [option(value=str(fid), selected=fid == current)[title] for fid, title in folders],
        ],
    ]


def rule_form(
    data: FormData,
    csrf_token: str,
    *,
    two_step: bool,
    srs: bool,
    errors: Sequence[str] = (),
) -> Element:
    spec: RuleSpec = data.spec
    target = f"{BASE}/{data.rule_id}" if data.rule_id else f"{BASE}/new"
    return form(".settings-form.settings-rule", method="post", action=target)[
        input(type="hidden", name=CSRF_FIELD, value=csrf_token),
        _outcome(errors, False),
        div(".field")[
            label(for_="rule-name")["Rule name"],
            input(
                "#rule-name",
                type="text",
                name="name",
                value=spec.name,
                maxlength="100",
                required=True,
            ),
        ],
        label(".check")[
            input(type="checkbox", name="enabled", value="1", checked=spec.enabled),
            span["Rule is on"],
        ],
        fieldset(".settings-group")[
            legend["When a message arrives"],
            label(".check")[
                input(type="radio", name="match", value="all", checked=spec.match_all),
                span["All messages"],
            ],
            label(".check")[
                input(type="radio", name="match", value="conditions", checked=not spec.match_all),
                span[
                    "Messages that match all of these (every box you fill in must match; "
                    "within a box, any one line is enough)"
                ],
            ],
            [
                _area(attr, text, getattr(spec, attr), "One per line.")
                for attr, _name, text in editor.CONDITIONS
            ],
        ],
        fieldset(".settings-group")[
            legend["Do this"],
            label(".check")[
                input(type="checkbox", name="mark_read", value="1", checked=spec.mark_read),
                span["Mark as read"],
            ],
            [
                label(".check")[
                    input(
                        type="checkbox",
                        name="drop_categories",
                        value="1",
                        checked=data.drop_categories,
                    ),
                    span[
                        "Also adds the Outlook "
                        + ("category " if len(data.categories) == 1 else "categories ")
                        + ", ".join(f"\u2018{c}\u2019" for c in data.categories)
                        + " (a label Outlook shows; webmail and Apple Mail do not). "
                        "Tick to remove."
                    ],
                ]
            ]
            if data.categories
            else None,
            _folder_select("copy", "Copy to folder", data.folders, spec.copy_fid),
            _folder_select("move", "Move to folder", data.folders, spec.move_fid),
            label(".check")[
                input(type="checkbox", name="delete", value="1", checked=spec.delete),
                span["Delete (moves it to Deleted Items; cannot be combined with Move)"],
            ],
            label(".check")[
                input(type="checkbox", name="stop", value="1", checked=spec.stop),
                span["Stop processing more rules"],
            ],
        ],
        fieldset(".settings-group.rule-sending")[
            legend["Send it on (these send mail from the server)"],
            p(".settings-note")[
                f"At most {safeguards.MAX_DESTINATIONS_PER_RULE} addresses in a rule. Mail that is "
                "spam is never sent on."
            ],
            div(".rule-kind")[
                h3["Forward"],
                p(".settings-note")[
                    "A new message from you, with the original inside it. The recipient sees it "
                    "came "
                    "from you, and your reply goes to the person you forwarded it to."
                ],
                _area("forward", "Forward to", spec.forward, "One address per line."),
                p(".settings-note")[
                    "Forward as an attachment sends the original as a file attached to a new "
                    "message from you."
                ],
                _area(
                    "forward_attachment",
                    "Forward as an attachment to",
                    spec.forward_attachment,
                    "One address per line.",
                ),
            ],
            div(".rule-kind")[
                h3["Redirect"],
                p(".settings-note")[
                    "The original message, untouched: it still shows the original sender, and a "
                    "reply goes to that sender, not to you. Our server sends it on under its own "
                    "return address and does not sign it again. Some mail systems may "
                    "refuse a redirected message."
                    if srs
                    else "Redirect is not available on this server."
                ],
                _area("redirect", "Redirect to", spec.redirect, "One address per line.")
                if srs
                else None,
            ],
            div(".rule-kind")[
                h3["Reply with a template"],
                p(".settings-note")[
                    "Answers each sender with one of your drafts (its subject and body). "
                    "Save a draft first. The rule keeps its own copy of the draft as it is when "
                    "you save, so changing the draft later does not change the reply (choose it "
                    "again to update the copy). Automatic mail and bulk mail is not answered."
                ],
                div(".field")[
                    label(for_="rule-reply")["Template"],
                    select("#rule-reply", name="reply_template")[
                        option(value="")["(none)"],
                        (
                            option(value=spec.reply_template, selected=True)[
                                "The saved copy of the template"
                            ]
                            if spec.reply_template
                            and spec.reply_template not in {i for i, _s in data.drafts}
                            else None
                        ),
                        [
                            option(value=item_id, selected=item_id == spec.reply_template)[subject]
                            for item_id, subject in data.drafts
                        ],
                    ],
                ],
            ],
            div(".rule-confirm")[
                h3["Confirm with your password"],
                p(".settings-note")[
                    "Needed to save or turn on a rule that sends mail"
                    + (", with the code from your authenticator app." if two_step else ".")
                ],
                div(".field")[
                    label(for_="rule-password")["Password"],
                    input(
                        "#rule-password",
                        type="password",
                        name="password",
                        autocomplete="current-password",
                        maxlength="1024",
                    ),
                ],
                div(".field")[
                    label(for_="rule-code")["Two-step code"],
                    input(
                        "#rule-code",
                        type="text",
                        name="code",
                        autocomplete="one-time-code",
                        inputmode="numeric",
                        maxlength="64",
                    ),
                ]
                if two_step
                else None,
            ],
        ],
        div(".settings-actions")[
            a(".button", href=BASE)["Cancel"],
            button(".button.button-primary", type="submit")["Save"],
        ],
        details(".settings-note")[
            summary["What can a rule do?"],
            p[
                "Conditions are the ones the server can check: the sender, the subject, "
                "the text of the "
                "message and who it was sent to. Rules made in Outlook or another program with "
                "other "
                "conditions are listed here but are edited there."
            ],
        ],
    ]
