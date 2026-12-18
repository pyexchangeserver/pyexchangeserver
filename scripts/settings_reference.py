"""Print the settings reference as Markdown: every environment setting and every panel setting.

The names come from the code, so the reference cannot drift from it:

* the environment settings are the names ``Config._from_env`` in ``src/pyexchangeserver/config.py``
  reads (found by parsing that file); each one's default is read from a ``Config()`` instance. The
  one-line explanation of each is in :data:`ENV_DOCS` below, taken from the comments of that file;
  the script stops when a setting is read but not described, or described but no longer read;
* the settings the admin panel can edit are ``EDITABLE`` in
  ``src/pyexchangeserver/adminops/settings.py``, with the label and help the panel shows.

``docs/configuration.md`` holds the output between its two ``<!-- settings -->`` markers, and
``tests/repo/test_settings_reference.py`` checks that it is up to date.

    uv run python scripts/settings_reference.py            # print the reference
    uv run python scripts/settings_reference.py --write    # put it into docs/configuration.md
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "configuration.md"
CONFIG_PY = ROOT / "src" / "pyexchangeserver" / "config.py"
START, END = "<!-- settings -->", "<!-- /settings -->"

#: The Config attribute of a setting whose name is not simply its lower-cased env name.
FIELD = {
    "INBOUND_AUTH": "inbound_auth_enabled",
    "INBOUND_AUTHSERV_ID": "authserv_id",
    "GREYLIST": "greylist_enabled",
    "SMTP_LIMITS": "smtp_limits_enabled",
    "AUTH_LIMIT": "auth_limit_enabled",
    "DKIM_KEY_PATH": "dkim_key_path",
    "HTTP_MAX_BODY_BYTES": "http_max_body_bytes",
    "WEB_MAX_BODY": "web_max_body_bytes",
    "SELF_RESTART": "self_restart_flag",
}

#: Defaults that are not a plain field of Config().
SPECIAL_DEFAULT = {
    "WEB_HOST": "the value of `PYEXCHANGE_HTTP_HOST`",
    "WEB_MAX_BODY": "the value of `PYEXCHANGE_HTTP_MAX_BODY_BYTES`",
    # Config()'s own default stays off (a Config built in code checks nothing);
    # the environment's default is on.
    "INBOUND_AUTH": "on",
    # Config()'s own default is off (0), the environment's is a minute.
    "WEB_WARM_INTERVAL": "60",
}

#: What each setting does. Every name `Config._from_env` reads has an entry (a test pins that).
ENV_DOCS: dict[str, str] = {
    # storage and the HTTPS listener
    "DATABASE_URL": "SQLAlchemy URL of the one SQLite database.",
    "STATE_DIR": (
        "Directory for what the server makes itself: the setup certificate, the ACME account "
        "and the certificates it orders. Also holds the restart marker used to apply "
        "settings."
    ),
    "MIGRATIONS_DIR": (
        "Directory of the Alembic migrations the server applies when it starts. Unset: the "
        "`migrations` directory next to the code."
    ),
    "HTTP_HOST": (
        "Bind address of the listener for ActiveSync, EWS and Autodiscover. Comma-separated; "
        "list one IPv4 and one IPv6 address (`0.0.0.0,::`) for both families, because a bare "
        "`::` is IPv6 only. The first-run wizard and direct TLS default to `0.0.0.0`."
    ),
    "HTTP_PORT": (
        "Port of that listener. It serves TLS when `PYEXCHANGE_TLS_CERT` and "
        "`PYEXCHANGE_TLS_KEY` are set, plain HTTP otherwise."
    ),
    "HTTP_MAX_BODY_BYTES": (
        "Largest request body of that listener, in bytes (64 MiB: room for a 32 MiB message "
        "in base64 inside an EWS request)."
    ),
    "HTTP_MAX_CONNECTIONS": (
        "Most open connections in all on the direct-mode listeners (443 and 80). Connections "
        "past it are closed as they open."
    ),
    "HTTP_MAX_CONNECTIONS_PER_ADDRESS": (
        "Most open connections per client address (IPv6 per /64) on the direct-mode listeners."
    ),
    "TLS_CERT": (
        "Certificate chain (PEM) for SMTP STARTTLS, submission and the HTTPS listeners. "
        "Submission on 587 and 465 starts only when a certificate is set."
    ),
    "TLS_KEY": "Private key (PEM) of that certificate.",
    "TLS_RELOAD_INTERVAL": (
        "Seconds between checks for a renewed certificate file; `0` turns the check off. A "
        "renewed pair is loaded without a restart."
    ),
    # message limits
    "MAX_HEADER_BYTES": (
        "Largest header block of a message, in bytes, at every way in (SMTP, EWS, ActiveSync)."
    ),
    "MAX_HEADER_FIELD_BYTES": "Largest single header field, in bytes.",
    "MAX_HEADER_FIELDS": "Most header fields in one header block.",
    "MAX_MIME_PARTS": "Most MIME parts in one message.",
    # SMTP
    "SMTP_HOST": (
        "Bind address(es) of the inbound SMTP listener (port 25 in production), comma- "
        "separated like `PYEXCHANGE_HTTP_HOST`. Defaults to `0.0.0.0` with direct TLS or "
        "trusted proxies."
    ),
    "SMTP_PORT": (
        "Port of the inbound SMTP listener. The default is for development; production uses 25."
    ),
    "SMTP_MX_AUTH": (
        "Offer SMTP AUTH after STARTTLS on the inbound listener for older devices that can "
        "only submit on port 25. Requires a TLS certificate and key."
    ),
    "SMARTHOST": (
        "`host:port` of a relay for outbound mail. Unset: the server delivers directly to "
        'each recipient"s mail exchanger.'
    ),
    "SMARTHOST_USER": "SMTP AUTH user for the smarthost. Unset: no authentication.",
    "SMARTHOST_PASSWORD": "SMTP AUTH password for the smarthost. Secret.",
    "DKIM_DOMAIN": (
        "Primary DKIM signing domain. Signing is on only when this, the selector and the key "
        "path are all set."
    ),
    "DKIM_SELECTOR": "Selector of the primary DKIM key.",
    "DKIM_KEY_PATH": "Path of the primary DKIM private key (PEM).",
    "DKIM_KEYS": (
        "More DKIM keys, one per mail domain: comma-separated `domain:selector:key-path`. A "
        "message is signed with the key of its From domain, else with the primary key."
    ),
    "DKIM_DIR": "Directory where the keys made by the admin panel and the setup wizard are kept.",
    "HELO_NAME": (
        "Name the server gives in its SMTP greeting and in outbound EHLO. Set it to the mail "
        "host name (`mail.example.org`); the reverse DNS of the sending address should match "
        "it."
    ),
    "OUTBOUND_SOURCE_IP": (
        "Local address to bind for outbound delivery. Pins the sending address (for reverse "
        "DNS and SPF) and forces its family. Unset: the operating system chooses."
    ),
    "MSA_HOST": (
        "Bind addresses of the submission listeners, comma-separated. Defaults to `0.0.0.0` "
        "with direct TLS or trusted proxies."
    ),
    "MSA_SUBMISSION_PORT": (
        "Port of authenticated submission with STARTTLS (587 in production). Needs a certificate."
    ),
    "MSA_SMTPS_PORT": (
        "Port of authenticated submission with implicit TLS (465 in production). Needs a "
        "certificate."
    ),
    # inbound authentication, forwarding
    "INBOUND_AUTH": (
        "Check SPF, DKIM, DMARC and ARC on inbound mail and stamp an Authentication-Results "
        "header; a message that fails its sender domain's DMARC policy goes to Junk. Off: `0`, "
        "`false` or `no` (only behind another filter that already did these checks)."
    ),
    "INBOUND_AUTHSERV_ID": (
        "The authserv-id in that header. Unset: `PYEXCHANGE_HELO_NAME`, else the host name of "
        "the machine."
    ),
    "ARC_TRUSTED_SEALERS": (
        "Comma-separated domains whose ARC seals are believed: a valid chain from one of them "
        "that saw a DMARC pass can override a DMARC failure back to the Inbox. Empty: ARC is "
        "verified and recorded but never overrides."
    ),
    "FORWARDER_PROVIDERS": (
        "Comma-separated `domain=authserv-id` pairs added to the built-in providers (Outlook.com "
        "and Gmail) of the trusted-forwarders setting in webmail, for example a Google Workspace "
        "domain: `example.com=mx.google.com`. A user can list an address of these domains as an "
        "account they forward from. Empty: only the built-in providers."
    ),
    "SRS_SECRET": (
        "Secret for Sender Rewriting, used when a rule forwards mail. Unset: SRS is off. Secret."
    ),
    "SRS_DOMAIN": "Domain under which rewritten return addresses are made.",
    # rspamd
    "RSPAMD_URL": (
        'Base URL of rspamd"s scanning worker (`http://127.0.0.1:11333`). Empty: no spam '
        "filtering, and no request is ever made."
    ),
    "RSPAMD_TIMEOUT": "Seconds to wait for rspamd on each request.",
    "RSPAMD_PASSWORD": (
        'rspamd controller password, used to teach rspamd from the user"s Junk moves. Secret.'
    ),
    "RSPAMD_CONTROLLER_URL": (
        'Base URL of rspamd"s controller. Unset: the host of `PYEXCHANGE_RSPAMD_URL` on port 11334.'
    ),
    # front-door hardening
    "GREYLIST": (
        "Answer `451 4.7.1` at the end of DATA when rspamd asks for a deferral. Does nothing "
        "without rspamd."
    ),
    "GREYLIST_MIN_WAIT": (
        "Seconds after the first deferral from which the same message is accepted whatever "
        "rspamd says."
    ),
    "SMTP_LIMITS": "Turn the SMTP connection and message limits on or off.",
    "SMTP_MAX_CONNECTIONS": "Most open connections per client address (IPv6 per /64).",
    "SMTP_CONNECTIONS_PER_MINUTE": "Most new connections per client address in a minute.",
    "SMTP_MESSAGES_PER_CONNECTION": "Most messages in one SMTP session.",
    "SMTP_RECIPIENTS_PER_MESSAGE": "Most recipients in one message from an unauthenticated client.",
    "SMTP_MESSAGES_PER_HOUR": "Most messages per client address in an hour.",
    "SMTP_AUTH_MESSAGES_PER_HOUR": (
        "Most messages per signed-in account in an hour (an authenticated session is limited "
        "by account, not by address)."
    ),
    "SMTP_AUTH_RECIPIENTS_PER_MESSAGE": "Most recipients in one message from a signed-in account.",
    "SMTP_MAX_TOTAL_CONNECTIONS": (
        "Most open SMTP connections in all, whatever the client addresses (`421 4.3.2` above it)."
    ),
    "SMTP_DATA_MEMORY_MIB": (
        "MiB of message data that SMTP connections may hold in memory at once while a message "
        "is still arriving (`451 4.3.2` for the message that goes over). Keep it well below "
        "the server's memory."
    ),
    "SMTP_DATA_TIMEOUT": (
        "Seconds one message may take to arrive after DATA; the connection is dropped after it."
    ),
    "SMTP_INBOUND_AUTH_CONCURRENCY": (
        "Most inbound messages at once in their SPF, DKIM and DMARC checks (whose DNS lookups "
        "can take seconds each); the others wait, then get `451 4.3.2`. Keeps a sender with "
        "dead name servers from using up the workers that sign-ins and syncs share."
    ),
    "SMTP_MIN_FREE_MIB": (
        "MiB that must stay free on the database's volume for mail to be accepted; below it "
        "`MAIL FROM` and the end of DATA are answered `452 4.3.1` and the sender retries. "
        "Keep it above a few of the largest messages."
    ),
    "SMTP_LIMIT_EXEMPT": (
        "Comma-separated addresses and CIDR ranges that no SMTP limit and no HELO check "
        'applies to. Loopback and the server"s own addresses are always exempt.'
    ),
    "HELO_FORGERY_REJECT": (
        "Refuse (`550 5.7.1`, at MAIL FROM) an unauthenticated client that greets with this "
        'server"s own name, one of its mail domains or its address.'
    ),
    "HELO_OWN_NAMES": (
        'Comma-separated host names, domains or addresses to treat as this server"s own for '
        "that check, besides those derived from the other settings."
    ),
    "DMARC_REPORT_ADDRESS": (
        "Mailbox that receives the DMARC aggregate reports (the `rua=` address). Unset: the "
        "one local user named `dmarc-reports@...`."
    ),
    # logging, sign-in limits, admin
    "LOG_LEVEL": (
        'Level of the server"s own log: DEBUG, INFO, WARNING, ERROR or CRITICAL. An invalid '
        "value falls back to INFO."
    ),
    "AUTH_LIMIT": (
        "Limit failed sign-ins to SMTP, ActiveSync, EWS, Autodiscover and webmail. Required "
        "for non-loopback HTTP listeners. A trusted proxy provides the client IP. Direct TLS "
        "and standalone network listeners use the socket peer."
    ),
    "AUTH_LIMIT_THRESHOLD": (
        "Distinct wrong credentials from one address, within the window, that block the address."
    ),
    "AUTH_LIMIT_WINDOW": "The window, in seconds.",
    "AUTH_LIMIT_BLOCKS": (
        "Block lengths in seconds, comma-separated: the first block uses the first, each "
        "further offence the next, the last is the cap."
    ),
    "ADMIN_ALLOW_IPS": (
        "Comma-separated addresses and CIDR ranges that may reach `/admin`; empty means "
        "everyone. Others get a plain 404."
    ),
    "TRUSTED_PROXIES": (
        "Comma-separated addresses and CIDR ranges of reverse proxies whose `X-Real-IP` and "
        "`X-Forwarded-For` headers are believed. Empty: no header is believed. The web UI "
        "refuses to start with a port set and this empty, unless direct TLS is on (then the "
        'client address is the socket"s).'
    ),
    "CAPTURE_MAILBOXES": (
        "Comma-separated addresses whose ActiveSync, EWS and Autodiscover traffic is recorded "
        "(redacted) to the capture directory. Empty: capture is off. For test accounts only."
    ),
    "CAPTURE_DIR": "Directory for that recording.",
    # web UI and direct TLS
    "WEB_PORT": (
        'Port of the web UI"s own listener. Empty: the web UI is off, unless direct TLS is on.'
    ),
    "WEB_HOST": "Bind address(es) of the web UI listener.",
    "WEB_ORIGIN": (
        "The public origin of the web UI, `https://webmail.example.org`. Required when the "
        "web UI is on; used for origin checks and cookies, never taken from the Host header."
    ),
    "WEB_MAX_BODY": (
        "Largest upload to the web UI, in bytes. A message carries at most 35 MiB of "
        "attachments in all, so a value below that lowers the limit."
    ),
    "WEB_REQUIRE_TOTP": (
        "Send a user without two-step sign-in to set it up before anything else opens. An "
        "unreadable value counts as on."
    ),
    "WEB_MAX_STREAMS": "Most open live-update streams across all users.",
    "WEB_WARM_INTERVAL": (
        "Seconds between the web UI's keep-warm reads: for each user with a live web session "
        "(a few at most per round) the server reads and renders the Inbox page as the page "
        "itself does and throws the result away, so that the first open after a quiet period "
        "does not wait for code and database pages to come back from swap. It writes nothing. "
        "`0` turns it off."
    ),
    "WEB_DEV": (
        "Development only: an `http://` loopback origin, no `Secure` cookie. Refused unless "
        "the web host is a loopback address. Never set it on a server."
    ),
    "DIRECT_TLS": (
        "Direct TLS mode (set by the setup wizard): this server owns the HTTPS port and the "
        "HTTP port, with no proxy in front."
    ),
    "DIRECT_WEB_HOST": (
        "In direct mode, the Host name served as the web UI (`webmail.example.org`). Required "
        "with direct TLS."
    ),
    "DIRECT_HTTPS_PORT": "In direct mode, the HTTPS port (443).",
    "DIRECT_HTTP_PORT": (
        "In direct mode, the plain HTTP port: it answers the ACME challenge and redirects the "
        "rest to HTTPS (80)."
    ),
    "SETUP_PORT": (
        "Port of the first-run wizard. The wizard runs only while this is set, setup is not "
        "finished and the database has no user."
    ),
    "DEPLOYMENT": (
        "`docker` (set by the image): the admin panels name `docker compose` commands, and "
        "applying settings restarts the server by itself. Any other value is ignored."
    ),
    "SELF_RESTART": (
        "Restart by itself to apply settings (as in Docker) under systemd with "
        "`Restart=always` and no helper."
    ),
}


def env_names() -> list[str]:
    """The setting names `Config._from_env` reads, in the order the code reads them."""
    tree = ast.parse(CONFIG_PY.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in ("_env", "flag", "count")
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            found.append(node.args[0].value)
    return sorted(set(found))


def _show(value: object) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    if value is None or value == "" or value == () or value == frozenset():
        return "empty"
    if isinstance(value, tuple | frozenset):
        return ", ".join(str(v) for v in value)
    return str(value)


def _default(name: str) -> str:
    from pyexchangeserver.config import Config

    if name in SPECIAL_DEFAULT:
        return SPECIAL_DEFAULT[name]
    attribute = FIELD.get(name, name.lower())
    return _show(getattr(Config(), attribute))


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def problems() -> list[str]:
    """Why the reference cannot be made: a setting read but not described, or the reverse."""
    names = set(env_names())
    out = [
        f"{n} is read by config.py but not described in ENV_DOCS"
        for n in sorted(names - set(ENV_DOCS))
    ]
    out += [
        f"{n} is described in ENV_DOCS but config.py does not read it"
        for n in sorted(set(ENV_DOCS) - names)
    ]
    return out


def reference() -> str:
    from pyexchangeserver.adminops import settings

    bad = problems()
    if bad:
        raise SystemExit("settings_reference.py: " + "; ".join(bad))
    lines = [
        "### Environment settings",
        "",
        "Every name starts with `PYEXCHANGE_`. A switch is on for `1`, `true`, `yes` or `on`",
        "and off for `0`, `false`, `no` or `off`. The last column says whether the admin panel",
        "can also set it.",
        "",
        "| Setting | Default | What it does | Panel |",
        "|---|---|---|---|",
    ]
    for name in env_names():
        if name in settings.EDITABLE:
            panel = "hot" if name in settings.HOT_KEYS else "yes"
        elif name in settings.MANAGED:
            panel = "managed"
        else:
            panel = "no"
        lines.append(
            f"| `PYEXCHANGE_{name}` | {_cell(_default(name))} | {_cell(ENV_DOCS[name])} | {panel} |"
        )
    lines += [
        "",
        "### Settings the admin panel can edit",
        "",
        "The key is the environment name without `PYEXCHANGE_`. A secret is write-only once saved.",
        "",
        "| Key | Label | Help | Kind | Secret | Takes effect |",
        "|---|---|---|---|---|---|",
    ]
    for key, item in settings.EDITABLE.items():
        when = "at once" if key in settings.HOT_KEYS else "after a restart"
        lines.append(
            f"| `{key}` | {_cell(item.label)} | {_cell(item.help)} | {item.kind} | "
            f"{'yes' if item.secret else 'no'} | {when} |"
        )
    lines += [
        "",
        "These two are written by the Anti-spam panel when it starts or stops the bundled",
        "rspamd, and cannot be typed in:",
        "",
        "| Key | Label | Help | Secret |",
        "|---|---|---|---|",
    ]
    for key, item in settings.MANAGED.items():
        lines.append(
            f"| `{key}` | {_cell(item.label)} | {_cell(item.help)} | "
            f"{'yes' if item.secret else 'no'} |"
        )
    return "\n".join(lines)


def main() -> int:
    text = reference()
    if "--write" not in sys.argv:
        print(text)
        return 0
    doc = DOC.read_text(encoding="utf-8")
    before, rest = doc.split(START, 1)
    _old, after = rest.split(END, 1)
    DOC.write_text(f"{before}{START}\n{text}\n{END}{after}", encoding="utf-8")
    print(f"wrote {len(env_names())} environment settings into {DOC.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
