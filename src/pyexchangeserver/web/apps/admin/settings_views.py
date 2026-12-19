"""The Settings panel's pages (htpy) and the setting fields the Anti-spam panel reuses. Every
value is a child or an attribute value, so htpy escapes it; a secret is never rendered."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from htpy import (
    Element,
    Node,
    a,
    code,
    details,
    div,
    form,
    h2,
    label,
    li,
    option,
    p,
    pre,
    select,
    span,
    strong,
    summary,
    ul,
)
from htpy import input as html_input

from ....adminops import deployment
from ....adminops.helperclient import RestartState
from ....adminops.settings import EDITABLE, KNOWN, Editable, Pending
from ...core.components.icons import icon
from .ui import banner, csrf, submit
from .views import page_head

SETTINGS_PATH = "/admin/settings"
ALLOW_KEY = "ADMIN_ALLOW_IPS"
#: Edited on the Anti-spam page, not here.
ANTISPAM_KEYS: tuple[str, ...] = ("GREYLIST", "GREYLIST_MIN_WAIT", "HELO_FORGERY_REJECT")

#: (title, lead, keys): every other editable setting, in groups.
GROUPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "Outbound mail",
        "Send through a provider's relay instead of straight to each recipient's server.",
        ("SMARTHOST", "SMARTHOST_USER", "SMARTHOST_PASSWORD"),
    ),
    (
        "Limits on incoming connections",
        "Limit messages, recipients and connection rates for each sending IP address.",
        (
            "SMTP_LIMITS",
            "SMTP_MAX_CONNECTIONS",
            "SMTP_CONNECTIONS_PER_MINUTE",
            "SMTP_MESSAGES_PER_CONNECTION",
            "SMTP_RECIPIENTS_PER_MESSAGE",
            "SMTP_MESSAGES_PER_HOUR",
            "SMTP_AUTH_MESSAGES_PER_HOUR",
            "SMTP_AUTH_RECIPIENTS_PER_MESSAGE",
            "SMTP_LIMIT_EXEMPT",
        ),
    ),
    (
        "Sign-in protection",
        "Temporarily block an address after repeated failed sign-ins.",
        ("AUTH_LIMIT", "AUTH_LIMIT_THRESHOLD", "AUTH_LIMIT_WINDOW", "AUTH_LIMIT_BLOCKS"),
    ),
    (
        "Checks and reports",
        "Check incoming sender identities and collect DMARC reports.",
        ("INBOUND_AUTH", "DMARC_REPORT_ADDRESS"),
    ),
    ("Logging", "How much the server writes to its log.", ("LOG_LEVEL",)),
)

DEFAULT_WORDS = "the built-in default"


def stored_form(setting: Editable, value: str | None) -> str:
    """A stored value as a form shows it."""
    if value is None:
        return ""
    if setting.kind == "bool":
        return "on" if value == "1" else "off"
    return value


def _running_words(setting: Editable, running: str | None) -> str:
    if setting.secret:
        return "set" if running is not None else "not set"
    if running is None:
        return DEFAULT_WORDS
    return stored_form(setting, running) or DEFAULT_WORDS


def setting_field(
    setting: Editable,
    *,
    stored: str | None,
    running: str | None,
    locked: str | None,
    typed: str | None = None,
    error: str | None = None,
) -> Element:
    """One setting. ``locked`` is the env file's value (``""`` for a secret) when the environment
    sets it: a read-only row. ``stored`` is the value in the database."""
    key = setting.key
    ident = f"s-{key}"
    if locked is not None:
        return div(".field.admin-setting.admin-setting-locked")[
            label(for_=ident)[setting.label],
            html_input(f"#{ident}", type="text", value=locked, readonly=True, disabled=True)
            if not setting.secret
            else span(".admin-badge")["set"],
            span(".admin-hint")["Set in the env file; change it there, then restart the server."],
        ]
    shown = typed if typed is not None else stored_form(setting, stored)
    if setting.secret:
        control: Node = [
            html_input(
                f"#{ident}",
                type="password",
                name=ident,
                value="",
                autocomplete="new-password",
                placeholder="(unchanged)" if stored is not None else "",
                maxlength="500",
            ),
            span(".admin-badge")["set"] if stored is not None else span(".admin-badge")["not set"],
            label(".admin-check-inline")[
                html_input(type="checkbox", name=f"clear-{key}"), " Remove it"
            ]
            if stored is not None
            else None,
        ]
    elif setting.kind == "bool":
        control = select(f"#{ident}", name=ident)[
            [
                option(value=v, selected=shown == v)[words]
                for v, words in (
                    ("", f"Default ({DEFAULT_WORDS})"),
                    ("on", "On"),
                    ("off", "Off"),
                )
            ]
        ]
    else:
        control = html_input(
            f"#{ident}",
            type="text",
            name=ident,
            value=shown,
            maxlength="500",
            autocomplete="off",
            autocapitalize="off",
            spellcheck="false",
        )
    return div(".field.admin-setting")[
        label(for_=ident)[setting.label],
        control,
        span(".admin-hint")[
            setting.help.capitalize() if setting.help else "",
            ". In use now: ",
            _running_words(setting, running),
            ". Leave empty for the default." if not setting.secret else ".",
        ],
        p(".form-error", role="alert")[error] if error else None,
    ]


def fields_for(
    keys: Sequence[str],
    *,
    stored: Mapping[str, str],
    running: Mapping[str, str],
    locked: Mapping[str, str],
    typed: Mapping[str, str] | None = None,
    errors: Mapping[str, str] | None = None,
) -> list[Element]:
    return [
        setting_field(
            EDITABLE[k],
            stored=stored.get(k),
            running=running.get(k),
            locked=locked.get(k),
            typed=(typed or {}).get(k),
            error=(errors or {}).get(k),
        )
        for k in keys
    ]


def pending_card(
    items: Sequence[Pending], *, csrf_token: str, helper_present: bool, restart_busy: bool
) -> Element:
    def words(item: Pending) -> str:
        setting = KNOWN[item.key]
        if setting.secret:
            return "removed" if item.stored is None else "changed"
        old = _running_words(setting, item.running)
        new = stored_form(setting, item.stored) if item.stored is not None else DEFAULT_WORDS
        return f"{old}  ->  {new}"

    return div(".admin-card.admin-pending")[
        h2["Waiting to be applied"],
        ul(".admin-facts")[
            [
                li[span(".admin-alias")[KNOWN[i.key].label], " ", span(".admin-note")[words(i)]]
                for i in items
            ]
        ],
        p(".admin-note")[
            "These are saved but not in use: the server reads its settings when it starts. "
            "Applying restarts the server for a few seconds. If it does not come back up "
            "with them, the old settings are put back and it restarts again."
        ],
        div(".admin-actions")[
            form(".admin-inline-form", method="post", action=f"{SETTINGS_PATH}/apply")[
                csrf(csrf_token),
                submit("Apply and restart", primary=True)
                if helper_present and not restart_busy
                else None,
            ],
            form(".admin-inline-form", method="post", action=f"{SETTINGS_PATH}/discard")[
                csrf(csrf_token), submit("Discard these changes")
            ],
        ],
    ]


def no_helper_card(problem: str, *, what: str = "apply the settings") -> Element:
    return div(".admin-card.admin-warn")[
        h2["No helper in a container" if deployment.in_docker() else "The helper is not available"],
        p[problem],
        p[f"To {what} by hand, run on the server:"],
        pre(".admin-command")[code[deployment.restart_command()]],
        p(".admin-note")[
            "If the server then fails to start with the new settings, put the old ones back with:"
        ],
        [pre(".admin-command")[code[command]] for command in deployment.revert_commands()],
    ]


OUTCOME_WORDS = {
    "running": "The server is restarting.",
    "ok": "The server restarted and answered: the settings are in use.",
    "reverted": "The server did not come back with the new settings, so the old ones were put "
    "back and it was restarted again.",
    "failed": "The server did not come back up, and putting the old settings back did not help. "
    "Look at the Logs page and the Health page.",
    "interrupted": "The restart was interrupted. Check the Health page.",
}


def outcome_card(restart: RestartState | None, *, poll: bool) -> Element | None:
    if restart is None:
        return None
    attrs: dict[str, str] = (
        {
            "hx_get": f"{SETTINGS_PATH}/outcome",
            "hx_trigger": "every 3s",
            "hx_swap": "outerHTML",
        }
        if poll and restart.state == "running"
        else {}
    )
    return div(
        ".admin-card.admin-outcome", {"data-state": restart.state}, id="restart-outcome", **attrs
    )[
        h2["Last restart"],
        p[OUTCOME_WORDS.get(restart.state, "The state of the last restart is not known.")],
        p(".admin-note")[restart.message] if restart.message else None,
        p(".admin-note")[
            "Started ",
            restart.started_at,
            f", finished {restart.finished_at}." if restart.finished_at else ".",
        ],
        p(".admin-note")["The old settings were put back."] if restart.reverted else None,
    ]


def settings_content(
    *,
    csrf_token: str,
    stored: Mapping[str, str],
    running: Mapping[str, str],
    locked: Mapping[str, str],
    pending: Sequence[Pending],
    helper_present: bool,
    helper_problem: str,
    restart: RestartState | None,
    allow_stored: str,
    allow_locked: str | None,
    typed: Mapping[str, str] | None = None,
    errors: Mapping[str, str] | None = None,
    notice: str | None = None,
    error: str | None = None,
) -> Element:
    busy = restart is not None and restart.state == "running"
    return div(".admin-page")[
        page_head(
            "Server settings",
            "These settings affect all mailboxes. Values set in the env file are read-only here.",
        ),
        p(".admin-note")[
            "For your own password, devices and preferences, open ",
            a(href="/settings")["personal settings"],
            ".",
        ],
        banner(notice),
        banner(error, error=True),
        outcome_card(restart, poll=True),
        pending_card(
            pending, csrf_token=csrf_token, helper_present=helper_present, restart_busy=busy
        )
        if pending
        else None,
        no_helper_card(helper_problem) if pending and not helper_present else None,
        div(".field.admin-setting-search", hidden=True)[
            html_input(
                "#admin-find",
                type="search",
                placeholder="Find a server setting",
                aria_label="Find a server setting",
                autocomplete="off",
            ),
            span(".admin-hint", role="status"),
        ],
        form(".admin-form.admin-settings", method="post", action=SETTINGS_PATH)[
            csrf(csrf_token),
            [
                details(".admin-group", open=any(key in (errors or {}) for key in keys))[
                    summary[
                        icon(group_icon),
                        span[strong[title], span(".admin-note")[lead]],
                        icon("chevron-down"),
                    ],
                    *fields_for(
                        keys,
                        stored=stored,
                        running=running,
                        locked=locked,
                        typed=typed,
                        errors=errors,
                    ),
                ]
                for (title, lead, keys), group_icon in zip(
                    GROUPS,
                    ("send", "gauge", "shield-check", "mail-check", "scroll-text"),
                    strict=True,
                )
            ],
            div(".admin-actions.admin-save")[
                submit("Save", primary=True),
                p(".admin-note")[
                    "Save to validate and review your changes. Then apply and restart."
                ],
            ],
        ],
        div(".admin-card")[
            h2["Who may reach the admin"],
            span(".admin-badge.admin-badge-warn")["Changes take effect immediately"],
            p(".admin-note")[
                "Enter IP addresses or networks (such as 203.0.113.0/24), separated by commas. "
                "Include your current IP address, or leave the list empty to allow admins "
                "to sign in from any address."
            ],
            form(".admin-form", method="post", action=f"{SETTINGS_PATH}/allow-list")[
                csrf(csrf_token),
                div(".field")[
                    label(for_="f-allow")["Allowed addresses"],
                    html_input(
                        "#f-allow",
                        type="text",
                        name="allow",
                        value=allow_locked if allow_locked is not None else allow_stored,
                        readonly=allow_locked is not None,
                        maxlength="500",
                        autocomplete="off",
                    ),
                    span(".admin-hint")["Set in the env file; change it there."]
                    if allow_locked is not None
                    else None,
                ],
                submit("Save the list", primary=True) if allow_locked is None else None,
            ],
            p(".admin-note")[
                "If this ever locks everyone out, run on the server: ",
                code["pyexchange-admin admin-allow-clear"],
            ],
        ],
    ]
