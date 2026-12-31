"""The Backups panel's pages (htpy). Nothing secret is ever an argument here except the one-time
encryption key, which is shown by :func:`key_content` and nowhere else."""

from __future__ import annotations

from collections.abc import Mapping

from htpy import Element, Node, code, div, form, h2, label, li, p, pre, span, ul
from htpy import input as html_input

from ....adminops import deployment
from ....adminops.helperclient import ServerStatus
from ....adminops.pushhook import NOT_AN_ADDRESS
from .ui import banner, csrf, submit, text_field
from .views import page_head

BACKUPS_PATH = "/admin/backups"
CONFIRM_WORD = "REPLACE"
NO_HELPER = (
    "Backups and alerts can be set up by hand: see docs/install-systemd.md and docs/operations.md."
)


def _job_line(name: str, record: Mapping[str, object] | None) -> Element:
    if not record:
        return li[span(".admin-alias")[name], " has not run yet."]
    ok = record.get("ok") is True
    return li[
        span(".admin-alias")[name],
        " ",
        span(".admin-badge.admin-badge-ok" if ok else ".admin-badge.admin-badge-warn")[
            "worked" if ok else "failed"
        ],
        f" last attempt {record.get('last_attempt') or 'never'}; ",
        f"last success {record.get('last_success') or 'never'}.",
    ]


def _confirm_field(what: str) -> Element:
    return div(".field")[
        label(for_="f-replace")[f"To replace what is set up, type {CONFIRM_WORD} here"],
        html_input(
            "#f-replace",
            type="text",
            name="replace",
            autocomplete="off",
            autocapitalize="off",
            spellcheck="false",
            maxlength="20",
        ),
        span(".admin-hint")[
            f"This overwrites the {what} that already work. Leave it empty to change nothing."
        ],
    ]


def _backup_form(csrf_token: str, configured: bool, typed: Mapping[str, str]) -> Element:
    return form(".admin-form", method="post", action=f"{BACKUPS_PATH}/configure")[
        csrf(csrf_token),
        text_field(
            "endpoint",
            "S3 address",
            typed.get("endpoint", ""),
            hint="Starting https://, for example https://s3.eu-central-1.amazonaws.com",
            required=True,
            maxlength=260,
        ),
        text_field("bucket", "Bucket name", typed.get("bucket", ""), required=True, maxlength=63),
        text_field("access_key_id", "Access key ID", "", required=True, maxlength=128),
        text_field(
            "secret_access_key",
            "Secret access key",
            "",
            required=True,
            kind="password",
            autocomplete="new-password",
            maxlength=256,
            hint="Used once to write the settings; never shown again.",
        ),
        _confirm_field("S3 settings") if configured else None,
        submit(
            "Replace the backup settings" if configured else "Save the backup settings",
            primary=not configured,
            danger=configured,
        ),
    ]


def _alerts_form(csrf_token: str, configured: bool, typed: Mapping[str, str]) -> Element:
    return form(".admin-form", method="post", action=f"{BACKUPS_PATH}/alerts")[
        csrf(csrf_token),
        text_field(
            "ntfy_server",
            "ntfy server",
            typed.get("ntfy_server", "https://ntfy.sh"),
            hint="Starting https://. The topic is like a password: pick a long random one.",
            required=True,
            maxlength=260,
        ),
        text_field("ntfy_topic", "Topic", "", required=True, maxlength=64),
        text_field(
            "healthcheck_url",
            "Healthchecks.io ping address (optional)",
            typed.get("healthcheck_url", ""),
            hint="A dead-man's switch: you hear if the whole machine goes quiet.",
            maxlength=400,
        ),
        _confirm_field("alert settings") if configured else None,
        submit(
            "Replace the alert settings" if configured else "Save the alert settings",
            primary=not configured,
            danger=configured,
        ),
    ]


def _entering_the_address(problem: str) -> list[Node]:
    """What to do on the host of a container that cannot send alerts."""
    if problem == NOT_AN_ADDRESS:
        return [
            p[
                f"{problem}. Correct the line in secrets/monitor.env, in the folder with "
                "compose.yaml, and run:"
            ],
            pre(".admin-command")[code["docker compose up -d"]],
        ]
    return [
        p[
            f"{problem}. If the monitor already sends alerts to your phone, your compose.yaml is "
            "from an older version: docs/install-docker.md, section 10, shows the lines to add. "
            "If not, run this next to compose.yaml, with a topic of your own:"
        ],
        pre(".admin-command")[code[deployment.alerts_command()]],
        p(".admin-note")[
            "The topic is like a password: pick a long random one. If the monitor runs, or is to "
            "run, it has to be able to read the file as well: docs/install-docker.md, “Give the "
            "containers read access”."
        ],
    ]


def _container_alerts(problem: str | None) -> Element:
    """The alerts of a container, which has their address from its host. ``problem``: why it can
    send none (``None``: it can). The address itself is not shown."""
    return div(".admin-card")[
        h2["Alerts"],
        p[
            span(".admin-badge.admin-badge-warn" if problem else ".admin-badge.admin-badge-ok")[
                "Not set up" if problem else "Set up"
            ],
            " Alerts reach your phone through ntfy.",
        ],
        _entering_the_address(problem)
        if problem
        else p(".admin-note")[
            "This server sends one when an admin role, an alias, a domain or a forwarding rule "
            "changes, an account is added or the admin is opened from a new address. The monitor, "
            "a container of its own, sends one when a health check fails."
        ],
    ]


def backups_content(
    *,
    csrf_token: str,
    status: ServerStatus | None,
    problem: str,
    alerts_problem: str | None = None,
    typed: Mapping[str, str] | None = None,
    notice: str | None = None,
    error: str | None = None,
) -> Element:
    typed = typed or {}
    body: list[Node] = []
    if deployment.in_docker():
        body.append(
            div(".admin-card.admin-warn")[
                h2["No helper in a container"],
                p[problem],
                p[
                    "To turn on backups, set up the bucket and the key first "
                    "(docs/install-docker.md, section 7). Then run this on the host:"
                ],
                pre(".admin-command")[code[deployment.backup_command()]],
            ]
        )
        body.append(_container_alerts(alerts_problem))
        return _page(notice, error, body)
    if status is None:
        body.append(
            div(".admin-card.admin-warn")[
                h2["The helper is not available"], p[problem], p[NO_HELPER]
            ]
        )
        return _page(notice, error, body)
    s3 = status.configured.get("s3", False) and status.configured.get("ssec_key", False)
    lit = status.services.get("litestream", "unknown")
    timer = status.timers.get("pyx-config-backup.timer", {})
    on = lit == "active"
    body.append(
        div(".admin-card")[
            h2["Backups"],
            p[
                span(".admin-badge.admin-badge-ok" if on else ".admin-badge.admin-badge-warn")[
                    "On" if on else "Off"
                ],
                " ",
                "The database is copied to S3 as it changes, and the settings every night."
                if on
                else "Nothing is being backed up from here.",
            ],
            ul(".admin-facts")[
                li["S3 settings: ", "set up" if status.configured.get("s3") else "not set up"],
                li[
                    "Encryption key: ",
                    "on this machine" if status.configured.get("ssec_key") else "not made yet",
                ],
                li["Database copying (Litestream): ", lit],
                li["Nightly settings backup: ", timer.get("active", "unknown")],
                _job_line("Settings backup", status.jobs.get("last_config_backup")),
                _job_line("Restore drill", status.jobs.get("last_restore_drill")),
            ],
            _on_off(csrf_token, on=on, ready=s3),
        ]
    )
    body.append(
        div(".admin-card")[
            h2["S3 settings"],
            p(".admin-note")[
                "Backups are encrypted with a key made on this machine, shown once. Without that "
                "key a backup cannot be read, so keep a copy off this machine."
            ],
            p(".admin-note")[
                "This machine is already set up. Replacing needs a typed confirmation."
            ]
            if s3
            else None,
            _backup_form(csrf_token, bool(status.configured.get("s3")), typed),
        ]
    )
    alerts = status.configured.get("ntfy", False)
    mon = status.timers.get("pyx-monitor.timer", {}).get("active") == "active"
    body.append(
        div(".admin-card")[
            h2["Alerts and the monitor"],
            p[
                span(".admin-badge.admin-badge-ok" if alerts else ".admin-badge.admin-badge-warn")[
                    "Set up" if alerts else "Not set up"
                ],
                " Alerts reach your phone through ntfy.",
            ],
            p[
                span(".admin-badge.admin-badge-ok" if mon else ".admin-badge.admin-badge-warn")[
                    "On" if mon else "Off"
                ],
                " The monitor checks this machine's own host names every few minutes.",
            ],
            div(".admin-actions")[
                form(".admin-inline-form", method="post", action=f"{BACKUPS_PATH}/alerts/test")[
                    csrf(csrf_token), submit("Send a test alert")
                ]
                if alerts
                else None,
                form(
                    ".admin-inline-form",
                    method="post",
                    action=f"{BACKUPS_PATH}/monitor/{'disable' if mon else 'enable'}",
                )[
                    csrf(csrf_token),
                    submit("Turn the monitor off" if mon else "Turn the monitor on"),
                ],
            ],
            _alerts_form(csrf_token, bool(alerts), typed),
        ]
    )
    return _page(notice, error, body)


def _on_off(csrf_token: str, *, on: bool, ready: bool) -> Node:
    if on:
        return form(".admin-inline-form", method="post", action=f"{BACKUPS_PATH}/disable")[
            csrf(csrf_token), submit("Turn backups off", danger=True)
        ]
    if not ready:
        return p(".admin-note")["Save the S3 settings below first."]
    return form(".admin-form", method="post", action=f"{BACKUPS_PATH}/enable")[
        csrf(csrf_token),
        label(".admin-check-inline")[
            html_input(type="checkbox", name="saved", required=True),
            " I have a copy of the encryption key somewhere off this machine",
        ],
        submit("Turn backups on", primary=True),
    ]


def _page(notice: str | None, error: str | None, body: list[Node]) -> Element:
    return div(".admin-page")[
        page_head("Backups", "Where the database is copied to, the key, and how you are alerted."),
        banner(notice),
        banner(error, error=True),
        *body,
    ]


def key_content(*, csrf_token: str, key: str, message: str) -> Element:
    """The one page that shows the encryption key. The key is not stored by the server panel: a
    reload does not bring it back (the file is on the machine, root can read it)."""
    return div(".admin-page")[
        page_head("Save this key now", "It is shown once and cannot be shown again."),
        div(".admin-card.admin-warn")[
            h2["The backup encryption key"],
            p[message],
            code(".admin-key", id="ssec-key")[key],
            p(".admin-note")[
                "Copy it into a password manager or print it. Without it the backups in S3 are "
                "unreadable, and this machine is the only other place it lives."
            ],
            form(".admin-form", method="post", action=f"{BACKUPS_PATH}/enable")[
                csrf(csrf_token),
                label(".admin-check-inline")[
                    html_input(type="checkbox", name="saved", required=True, data_key_saved=True),
                    " I have saved the key",
                ],
                html_input(
                    ".button.button-primary",
                    type="submit",
                    value="Turn backups on",
                    data_needs_saved=True,
                ),
            ],
        ],
    ]
