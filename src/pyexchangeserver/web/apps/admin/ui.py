"""Small pieces the admin panels share: a form field, the CSRF input, a notice banner, a size.

Everything that comes from outside is a child or an attribute value, which htpy escapes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from htpy import Element, Node, VoidElement, a, button, div, input, label, option, p, select, span

from ...core.security import CSRF_FIELD

#: Short, fixed notices a redirect can ask for (``?notice=code``): never text from the request.
NOTICES: Mapping[str, str] = {
    "created": "The account was created.",
    "names": "The names were saved.",
    "password": "The password was changed and the person was told.",
    "disabled": "The account is disabled. Mail still arrives for it.",
    "enabled": "The account can sign in again.",
    "alias-added": "The alias was added. Mail to it arrives in this mailbox now.",
    "alias-removed": "The alias was removed. Mail to it is refused from now on.",
    "device-removed": "The device was removed. It sets itself up again the next time it connects.",
    "sync-reset": "Sync was reset. Their phones and computers start over.",
    "sessions-revoked": "They were signed out of webmail everywhere.",
    "two-step-reset": "Two-step sign-in was turned off and they were signed out of webmail.",
    "delegate-saved": "The delegate was saved.",
    "delegate-removed": "The delegate was removed.",
    "permission-set": "The folder permission was set.",
    "granted": "The admin role was granted.",
    "revoked": "The admin role was taken away.",
    "transferred": "The admin role was handed over.",
    "settings-saved": "The settings were saved. They are not in use until you apply them.",
    "settings-discarded": "The pending changes were discarded.",
    "settings-applying": "Applying: the server is restarting. This page shows how it went.",
    "allow-saved": "The list of who may reach the admin was saved. It is in force now.",
    "antispam-working": "Working on it. This page shows how it goes.",
    "backup-saved": "The backup settings were saved. The existing encryption key was kept.",
    "backup-enabled": "Backups are on.",
    "backup-disabled": "Backups are off. Nothing more is copied until you turn them on.",
    "alerts-saved": "The alert settings were saved and the monitor was turned on.",
    "alerts-tested": "A test alert was sent. Look at your phone.",
    "monitor-on": "The monitor is on.",
    "monitor-off": "The monitor is off.",
    "queue-retried": "The message will be tried again within a minute.",
    "queue-removed": "The message was removed from the queue.",
    "domain-added": "The domain was added and its signing key made. Now publish its DNS records.",
    "domain-removed": "The domain was removed.",
    "dkim-made": "The signing key was made and is in use. Publish its DNS record below.",
    "dkim-staged": "The new key was made. Publish its record, then switch when the checks pass.",
    "dkim-switched": "Mail is signed with the new key from now on. Remove the old record from DNS "
    "in a few days.",
    "dmarc-created": "The report mailbox was made. Now put it in your _dmarc record (shown below).",
    "forwarding-saved": "The forwarding switch was saved. It is in force now.",
    "dkim-cancelled": "The key change was given up. Signing did not change.",
}


def csrf(token: str) -> VoidElement:
    return input(type="hidden", name=CSRF_FIELD, value=token)


def banner(text: str | None, *, error: bool = False, link: tuple[str, str] | None = None) -> Node:
    """A notice or an error; ``link`` is (path, words) for a way on, shown after the text."""
    if not text:
        return None
    return p(
        ".admin-banner.admin-banner-error" if error else ".admin-banner",
        role="alert" if error else "status",
    )[text, " ", a(href=link[0])[link[1]] if link else None]


def notice_for(code: str) -> str | None:
    return NOTICES.get(code)


def text_field(
    name: str,
    title: str,
    value: str = "",
    *,
    hint: str = "",
    required: bool = False,
    autocomplete: str = "off",
    kind: str = "text",
    maxlength: int | None = None,
) -> Element:
    ident = f"f-{name}"
    return div(".field")[
        label(for_=ident)[title],
        input(
            f"#{ident}",
            type=kind,
            name=name,
            value=value,
            required=required,
            autocomplete=autocomplete,
            maxlength=str(maxlength) if maxlength else None,
            autocapitalize="off",
            spellcheck="false",
        ),
        span(".admin-hint")[hint] if hint else None,
    ]


def address_field(
    name: str,
    title: str,
    value: str,
    domains: Sequence[str],
    *,
    hint: str = "",
) -> Element:
    """An address in one of this server's domains: the part before the ``@`` is typed, the domain
    is chosen from ``domains``. The form posts ``<name>_local`` and ``<name>_domain``; the handler
    joins them (:func:`joined_address`). ``value`` (a whole address) fills both on a re-show."""
    ident = f"f-{name}"
    local, at, domain = value.rpartition("@")
    if not at:
        local, domain = value, ""
    return div(".field")[
        label(for_=ident)[title],
        div(".admin-address")[
            input(
                f"#{ident}",
                type="text",
                name=f"{name}_local",
                value=local,
                required=True,
                autocomplete="off",
                maxlength="64",
                autocapitalize="off",
                spellcheck="false",
                aria_label=f"{title}: the part before the @",
            ),
            span(".admin-address-at", aria_hidden="true")["@"],
            select(f"#{ident}-domain", name=f"{name}_domain", aria_label=f"{title}: the domain")[
                [option(value=d, selected=d == domain)[d] for d in domains]
            ],
        ],
        span(".admin-hint")[hint] if hint else None,
    ]


def joined_address(form: Mapping[str, object], name: str, limit: int = 400) -> str:
    """The address an :func:`address_field` posted: ``<local>@<domain>``. A form that posts the
    whole address in ``name`` (a script, an older page) is read as before; the handlers check the
    domain is one of the server's either way."""

    def field(key: str) -> str:
        value = form.get(key)
        return value[:limit] if isinstance(value, str) else ""

    local, domain = field(f"{name}_local").strip(), field(f"{name}_domain").strip()
    if local or domain:
        return f"{local}@{domain}" if domain else local
    return field(name)


def choice(name: str, title: str, options: list[tuple[str, str]], chosen: str) -> Element:
    ident = f"f-{name}"
    return div(".field")[
        label(for_=ident)[title],
        select(f"#{ident}", name=name)[
            [option(value=value, selected=value == chosen)[text] for value, text in options]
        ],
    ]


def submit(
    text: str, *, danger: bool = False, primary: bool = False, disabled: bool = False
) -> Element:
    classes = ".button"
    if primary:
        classes += ".button-primary"
    if danger:
        classes += ".button-danger"
    return button(classes, type="submit", disabled=disabled)[text]


def size_text(size: int) -> str:
    """Bytes as a short human size."""
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"
