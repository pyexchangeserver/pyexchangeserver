"""The pages of the wizard: plain htpy, the webmail's tokens, no inline style or script."""

from __future__ import annotations

from aiohttp import web
from htpy import (
    Element,
    Node,
    VoidElement,
    a,
    br,
    button,
    code,
    div,
    form,
    h1,
    h2,
    h3,
    input,
    label,
    li,
    ol,
    p,
    pre,
    span,
    strong,
    textarea,
    ul,
)

from ..config import Config
from ..web.core.components.dnsmatrix import copy_button
from ..web.core.components.shell import document
from ..web.core.render import html_response
from ..web.core.security import CSRF_FIELD
from .preflight import Check

STYLES = ("css/setup.css", "css/dnsmatrix.css")
SCRIPTS = ("js/copy.js",)

STEP_TITLES = {
    "preflight": "Checks",
    "domain": "Your domain",
    "dns": "DNS records",
    "tls": "Certificate",
    "account": "Your account",
    "twostep": "Two-step",
    "components": "Extras",
    "finish": "Finish",
}


def page_response(
    title: str,
    body: Node,
    *,
    csrf: str | None,
    current: str = "",
    done: list[str] | None = None,
    status: int = 200,
) -> web.Response:
    content = div(".setup")[
        div(".setup-wrap")[
            h1(".setup-title")["Set up your mail server"],
            progress(current, done or []) if csrf else None,
            body,
        ]
    ]
    # timezone="UTC": the shared app.js posts the browser's zone to /prefs/timezone when the meta
    # is empty; the wizard has no such route, so it says it already has one.
    node = document(
        f"{title} - setup",
        content,
        csrf_token=csrf,
        styles=STYLES,
        scripts=SCRIPTS,
        timezone="UTC",
        chrome=False,
    )
    return html_response(node, status=status)


def progress(current: str, done: list[str]) -> Element:
    items = []
    for key, title in STEP_TITLES.items():
        cls = "step-current" if key == current else ("step-done" if key in done else "")
        items.append(li(class_=cls or None)[title])
    return ol(".setup-progress", aria_label="Steps")[items]


def card(*children: Node) -> Element:
    return div(".setup-card")[children]


def csrf_field(csrf: str) -> VoidElement:
    return input(type="hidden", name=CSRF_FIELD, value=csrf)


def field(
    name: str,
    title: str,
    *,
    value: str = "",
    help: str = "",  # noqa: A002
    type: str = "text",  # noqa: A002
    required: bool = True,
    autocomplete: str = "off",
    inputmode: str | None = None,
    autofocus: bool = False,
) -> Element:
    return div(".field")[
        label(for_=f"f-{name}")[title],
        input(
            f"#f-{name}",
            type=type,
            name=name,
            value=value,
            required=required,
            autocomplete=autocomplete,
            autocapitalize="none",
            autocorrect="off",
            spellcheck="false",
            inputmode=inputmode,
            autofocus=autofocus,
        ),
        p(".field-help")[help] if help else None,
    ]


def error_note(message: str | None) -> Node:
    return p(".form-error", role="alert")[message] if message else None


def token_page(config: Config, *, status: int = 200, message: str | None = None) -> web.Response:
    body = div(".setup-card.token-form")[
        h2["Enter your setup token"],
        p[
            "The token was printed where you started the server (the terminal or the journal). "
            "It works for one hour. If it ran out, run ",
            code["pyexchange-admin setup-url"],
            " for a new one.",
        ],
        p(".setup-notice")[
            "Your browser will say this connection is not private: the server made a temporary "
            "certificate for itself. Compare its fingerprint with the one printed next to the "
            "token before you go on."
        ],
        error_note(message),
        form(method="post", action="/token")[
            div(".field")[
                label(for_="f-token")["Token"],
                input(
                    "#f-token",
                    type="password",
                    name="token",
                    required=True,
                    autocomplete="off",
                    autocapitalize="none",
                    spellcheck="false",
                    autofocus=True,
                ),
            ],
            br,
            button(".button.button-primary", type="submit")["Continue"],
        ],
    ]
    return page_response("Token", body, csrf=None, status=status)


_ERROR_WORDS = {
    403: "This request was refused.",
    404: "There is nothing at this address.",
    405: "This address does not accept that kind of request.",
    413: "That is larger than this page accepts.",
}


def error_page(status: int) -> web.Response:
    text = _ERROR_WORDS.get(status, "Something went wrong. Please try again in a moment.")
    body = card(h2["Not possible"], p[text], a(href="/")["Back to the start"])
    return page_response("Error", body, csrf=None, status=status)


# ---- steps ----------------------------------------------------------------------------------


def checks_list(checks: list[Check]) -> Element:
    return ul(".check-list")[
        [
            li(f".check-item.check-{c.status}")[
                h3[c.title],
                p[c.text],
                p(".check-fix")[c.fix] if c.fix else None,
            ]
            for c in checks
        ]
    ]


def preflight_body(csrf: str) -> Element:
    return card(
        h2["First, a look at this machine"],
        p["Mail needs a few things to be right. This only looks; nothing is changed."],
        div(
            "#preflight-result.loading",
            hx_get="/step/preflight/run",
            hx_trigger="load",
            hx_swap="outerHTML",
        )["Checking..."],
    )


def preflight_result(
    csrf: str, checks: list[Check], blocked: bool, ipv4: str | None, ipv6: str | None
) -> Element:
    return div("#preflight-result")[
        checks_list(checks),
        p(".setup-warning", role="alert")["Fix the red items, then check again."]
        if blocked
        else None,
        form(method="post", action="/step/preflight")[
            csrf_field(csrf),
            div(".setup-actions")[
                button(".button.button-primary", type="submit", disabled=blocked)["Continue"],
                a(".button", href="/step/preflight")["Check again"],
            ],
        ],
    ]


def domain_body(csrf: str, values: dict[str, str], error: str | None) -> Element:
    return card(
        h2["Your domain"],
        p[
            "The domain is the part after the @ in your addresses. You must own it and be able "
            "to change its DNS records."
        ],
        error_note(error),
        form(".setup-form", method="post", action="/step/domain")[
            csrf_field(csrf),
            field(
                "domain",
                "Domain",
                value=values.get("domain", ""),
                help="For example example.com",
                autofocus=True,
            ),
            field(
                "mail_host",
                "Mail server name",
                value=values.get("mail_host", ""),
                help="Leave empty for mail.<your domain>. Other computers find this server by it.",
                required=False,
            ),
            field(
                "webmail_host",
                "Webmail name",
                value=values.get("webmail_host", ""),
                help="Leave empty for webmail.<your domain>. This is where you sign in later.",
                required=False,
            ),
            field(
                "ipv4",
                "This server's IPv4 address",
                value=values.get("ipv4", ""),
                help="Found automatically when it can be; check it.",
                required=False,
                inputmode="decimal",
            ),
            field(
                "ipv6",
                "This server's IPv6 address (optional)",
                value=values.get("ipv6", ""),
                required=False,
            ),
            field(
                "selector",
                "DKIM name",
                value=values.get("selector", "mail"),
                help="A short label for the key that signs your mail. 'mail' is fine.",
            ),
            button(".button.button-primary", type="submit")["Make the signing key and continue"],
        ],
    )


def dns_body(csrf: str, domain: str) -> Element:
    return card(
        h2["Publish the DNS records"],
        p[
            "Add these records where you manage ",
            strong[domain],
            ". The list checks itself against public DNS every few seconds. Start with the "
            "address records. The MX record, which sends your mail here, goes in last: publish it "
            "only when you are ready to receive mail on this server (the launch checklist in the "
            "panel will remind you).",
        ],
        div(
            "#dns-matrix.loading",
            hx_get="/step/dns/matrix",
            hx_trigger="load",
            hx_swap="outerHTML",
        )["Looking up your records..."],
        form(method="post", action="/step/dns")[
            csrf_field(csrf),
            p(".field-help")[
                "You can continue before everything is green. Let's Encrypt in the next step "
                "needs the address records of the mail and webmail names to be right."
            ],
            button(".button.button-primary", type="submit")["Continue"],
        ],
    )


SMTP_CERT_NOTE = (
    "mail on port 25 does not pass through your proxy. To offer encryption (STARTTLS), set "
    "PYEXCHANGE_TLS_CERT and PYEXCHANGE_TLS_KEY in /etc/pyexchangeserver/pyexchange.env to the "
    "certificate and key files your proxy uses (readable by this server's account), then restart. "
    "With a certificate set, the web and protocol listeners use TLS as well: point your proxy at "
    "https:// on the address below."
)


def tls_body(
    csrf: str, domain: str, hosts: list[str], values: dict[str, str], error: str | None, acme: bool
) -> Element:
    return card(
        h2["The certificate"],
        p["Browsers and mail programs need a certificate to trust this server."],
        error_note(error),
        form(".setup-form", method="post", action="/step/tls")[
            csrf_field(csrf),
            div(".field")[
                label(".check")[
                    input(type="radio", name="mode", value="letsencrypt", checked=True),
                    " Get a free certificate from Let's Encrypt (recommended)",
                ],
                p(".field-help")[
                    "This server answers on ports 80 and 443 itself. It needs the A records of ",
                    ", ".join(hosts),
                    " to point here already.",
                ],
            ],
            None
            if acme
            else p(".setup-warning")[
                "Port 80 could not be opened, so Let's Encrypt cannot reach this server. "
                "Free the port, or choose your own proxy below."
            ],
            field(
                "email",
                "Email for expiry notices (optional)",
                value=values.get("email", ""),
                required=False,
                type="email",
                autocomplete="email",
            ),
            div(".field")[
                label(".check")[
                    input(type="radio", name="mode", value="proxy"),
                    " I have my own proxy in front of this server",
                ],
                p(".field-help")[
                    "Your proxy keeps the certificate and passes webmail to this server."
                ],
                p(".field-help")[
                    "Behind a proxy this server speaks plain HTTP, so it listens on the address "
                    "below only (loopback unless you change it). Also: ",
                    SMTP_CERT_NOTE,
                ],
            ],
            field(
                "bind",
                "Address to listen on (own-proxy only)",
                value=values.get("bind", "127.0.0.1"),
                required=False,
                inputmode="decimal",
            ),
            div(".field")[
                label(for_="f-proxies")["Proxy addresses (only for the own-proxy choice)"],
                textarea(
                    "#f-proxies",
                    name="proxies",
                    rows="2",
                    spellcheck="false",
                    placeholder="172.18.0.0/16, 10.0.0.5",
                )[values.get("proxies", "")],
                p(".field-help")["Networks your proxy connects from, separated by commas."],
            ],
            field(
                "web_port",
                "Port for the proxy to connect to (own-proxy only)",
                value=values.get("web_port", "8444"),
                required=False,
                inputmode="numeric",
            ),
            button(".button.button-primary", type="submit")["Continue"],
        ],
    )


def tls_progress(csrf: str, state_name: str, message: str) -> Element:
    if state_name == "running":
        return div(
            "#tls-status",
            hx_get="/step/tls/status",
            hx_trigger="every 2s",
            hx_swap="outerHTML",
        )[p(".loading")["Asking Let's Encrypt. This takes a short while..."]]
    if state_name == "ok":
        return div("#tls-status")[
            p(".setup-notice")["The certificate is in place."],
            form(method="post", action="/step/tls/done")[
                csrf_field(csrf), button(".button.button-primary", type="submit")["Continue"]
            ],
        ]
    return div("#tls-status")[
        p(".form-error", role="alert")[message],
        a(".button", href="/step/tls")["Try again"],
    ]


def tls_waiting_body() -> Element:
    return card(
        h2["Getting your certificate"],
        div(
            "#tls-status",
            hx_get="/step/tls/status",
            hx_trigger="load",
            hx_swap="outerHTML",
        )[p(".loading")["Starting..."]],
    )


def account_body(csrf: str, domain: str, values: dict[str, str], error: str | None) -> Element:
    return card(
        h2["Your account"],
        p[
            "This is the first mailbox. It is the administrator: it manages the server from the "
            "web admin panel."
        ],
        error_note(error),
        form(".setup-form", method="post", action="/step/account")[
            csrf_field(csrf),
            div(".field")[
                label(for_="f-local")["Address"],
                input(
                    "#f-local",
                    type="text",
                    name="local",
                    value=values.get("local", "admin"),
                    required=True,
                    autocomplete="username",
                    autocapitalize="none",
                    spellcheck="false",
                ),
                p(".field-help")[f"The part before @{domain}"],
            ],
            field("display_name", "Name", value=values.get("display_name", ""), required=False),
            field(
                "password",
                "Password",
                type="password",
                autocomplete="new-password",
                help="At least 12 characters. A few random words is a good password.",
            ),
            field("confirm", "Password again", type="password", autocomplete="new-password"),
            button(".button.button-primary", type="submit")["Create the account"],
        ],
    )


def resume_body(csrf: str, address: str, two_step: bool, error: str | None) -> Element:
    return card(
        h2["Continue with your account"],
        p[
            f"{address} was already created by an earlier run of this setup. Type its password",
            " and the 6-digit code from its authenticator app to carry on."
            if two_step
            else " to carry on.",
        ],
        error_note(error),
        form(".setup-form", method="post", action="/step/account/resume")[
            csrf_field(csrf),
            field("password", "Password", type="password", autocomplete="current-password"),
            field(
                "code",
                "Code from the app (or a recovery code)",
                inputmode="numeric",
                autocomplete="one-time-code",
            )
            if two_step
            else None,
            button(".button.button-primary", type="submit")["Continue"],
        ],
    )


def twostep_body(csrf: str, address: str, qr: str, secret_text: str, error: str | None) -> Element:
    from markupsafe import Markup

    return card(
        h2["Turn on two-step sign-in"],
        p[
            "Administrators need a second step. Scan this with an authenticator app (Apple "
            "Passwords, Google Authenticator, 1Password...), then type the 6-digit code it shows."
        ],
        div(".two-step-qr", role="img", aria_label="QR code for the authenticator app")[Markup(qr)],
        p["Or type this key into the app: "],
        p(".two-step-secret")[secret_text],
        error_note(error),
        form(".two-step-form", method="post", action="/step/twostep")[
            csrf_field(csrf),
            field(
                "code",
                "Code from the app",
                inputmode="numeric",
                autocomplete="one-time-code",
                autofocus=True,
            ),
            button(".button.button-primary", type="submit")["Turn on"],
        ],
    )


def recovery_body(csrf: str, codes: list[str]) -> Element:
    return card(
        h2["Keep your recovery codes"],
        p[
            "If you lose your phone, each of these codes signs you in once. They are shown only "
            "now. Write them down or save them in a password manager."
        ],
        ul(".recovery-codes")[[li[c] for c in codes]],
        copy_button("\n".join(codes), "Copy all"),
        form(method="post", action="/step/twostep/ack")[
            csrf_field(csrf),
            label(".check")[
                input(type="checkbox", name="saved", value="1", required=True),
                " I have saved my recovery codes",
            ],
            button(".button.button-primary", type="submit")["Continue"],
        ],
    )


LITESTREAM_HELP = (
    "Backups need the Litestream program, which is not installed on this machine. Download the "
    "0.5.x release for your system from https://github.com/benbjohnson/litestream/releases, check "
    "its checksum, then run: sudo deployment/ops/install.sh --litestream-bin /path/to/litestream"
)


def components_body(
    csrf: str,
    helper_ok: bool,
    docker: bool,
    litestream: bool,
    notices: list[str],
    secrets_shown: list[tuple[str, str]],
    commands: dict[str, str],
) -> Element:
    def block(key: str, title: str, text: str, *forms: Node) -> Element:
        return div(".setup-card")[
            h3[title],
            p[text],
            forms
            if helper_ok
            else [
                p(".setup-notice")[
                    "The helper service is not running on this machine, so this cannot be done "
                    "from here. Run this in a terminal instead:"
                ],
                pre(".setup-code")[commands[key]],
            ],
        ]

    def post(action: str, label_: str, *fields: Node) -> Element:
        return form(".setup-form", method="post", action=action)[
            csrf_field(csrf), fields, button(".button", type="submit")[label_]
        ]

    return div(".setup-wrap")[
        card(
            h2["Optional extras"],
            p["None of these is needed to start. Each can be added later from the admin panel."],
            [p(".setup-notice")[n] for n in notices],
            [
                div(".setup-warning")[
                    p[strong[title], ": shown once. Save it now."],
                    pre(".setup-code")[value],
                    copy_button(value),
                ]
                for title, value in secrets_shown
            ],
        ),
        block(
            "rspamd",
            "Spam filter (rspamd)",
            "A filter that scores incoming mail. It runs in Docker."
            + ("" if docker else " Docker is not installed here, so you may want to skip this."),
            post("/step/components/rspamd", "Turn on the spam filter"),
        ),
        block(
            "monitor",
            "Health checks",
            "A timer that checks the server every few minutes.",
            post("/step/components/monitor", "Turn on health checks"),
        ),
        block(
            "alerts",
            "Alerts",
            "Phone alerts through ntfy when a check fails.",
            post(
                "/step/components/alerts",
                "Save alert settings",
                field("ntfy_server", "ntfy server", value="https://ntfy.sh", type="url"),
                field("ntfy_topic", "ntfy topic", help="A hard-to-guess name."),
            ),
        ),
        block(
            "backup",
            "Backups",
            "Continuous encrypted backup of the mail database to an S3 bucket."
            + ("" if litestream else " " + LITESTREAM_HELP),
            post(
                "/step/components/backup",
                "Save and turn on backups",
                field("endpoint", "S3 endpoint", type="url"),
                field("bucket", "Bucket"),
                field("access_key_id", "Access key ID"),
                field("secret_access_key", "Secret access key", type="password"),
            ),
        ),
        card(
            form(method="post", action="/step/components")[
                csrf_field(csrf),
                button(".button.button-primary", type="submit")["Continue"],
            ]
        ),
    ]


def finish_body(csrf: str, summary: list[tuple[str, str]], missing: list[str]) -> Element:
    return card(
        h2["Ready to finish"],
        ul[[li[strong[k], ": ", v] for k, v in summary]],
        p(".setup-warning", role="alert")[
            "Not done yet: ", ", ".join(STEP_TITLES.get(m, m) for m in missing)
        ]
        if missing
        else None,
        p["Finishing restarts the server in its normal mode. This page then goes away for good."],
        form(method="post", action="/finish")[
            csrf_field(csrf),
            button(".button.button-primary", type="submit", disabled=bool(missing))["Finish setup"],
        ],
    )


def done_page(origin: str) -> web.Response:
    url = f"{origin}/admin"
    body = div(".setup-card")[
        h2["All set"],
        p["The server is restarting in its normal mode. Wait a minute, then open:"],
        p[a(href=url)[url]],
        p(".field-help")[
            "Sign in with the account you just made. The dashboard there has a launch checklist: "
            "publish the MX record, send a test mail both ways, and invite your family."
        ],
        p(".field-help")[
            "Before connecting your iPhone, Mac or SMTP client, open ",
            a(href=f"{origin}/settings/app-passwords")["App passwords in webmail"],
            " and create a separate password for each device.",
        ],
        span(".setup-notice")["This setup page is gone once the server has restarted."],
    ]
    # No refresh script: the page's policy forbids scripts of its own and calls to other origins.
    return page_response("Done", body, csrf=None, status=200)
