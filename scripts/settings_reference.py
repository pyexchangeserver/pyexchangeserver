"""Build the server settings reference in docs/configuration.md.

Use ``uv run python scripts/settings_reference.py --write`` to refresh the tables.
Without ``--write``, the script prints them. The repository tests compare the result
with the checked-in reference and check that every name Config reads has a description.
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
    "PYX_NTFY_URL": "ntfy_url",
}

#: Defaults that are not a plain field of Config().
SPECIAL_DEFAULT = {
    "WEB_HOST": "Same as `PYEXCHANGE_HTTP_HOST`",
    "WEB_MAX_BODY": "Same as `PYEXCHANGE_HTTP_MAX_BODY_BYTES`",
    # Config()'s own default stays off (a Config built in code checks nothing);
    # the environment's default is on.
    "INBOUND_AUTH": "on",
    # Config()'s own default is off (0), the environment's is a minute.
    "WEB_WARM_INTERVAL": "60",
}

# Keep related settings together so the tables and their index have the same reading order.
ENV_DOCS: dict[str, dict[str, str]] = {
    "Storage": {
        "DATABASE_URL": "SQLAlchemy connection URL for the SQLite database.",
        "STATE_DIR": (
            "Directory for the setup certificate, ACME account, issued certificates and restart "
            "marker. Keep it private and persistent."
        ),
        "MIGRATIONS_DIR": (
            "Directory of Alembic migrations applied at startup. Defaults to the `migrations` "
            "directory beside the code."
        ),
    },
    "Exchange and TLS": {
        "HTTP_HOST": (
            "Bind addresses for ActiveSync, EWS and Autodiscover. Separate addresses with "
            "commas. Use `0.0.0.0,::` for both IP families. A bare `::` only covers IPv6. Setup "
            "and direct TLS default to `0.0.0.0`."
        ),
        "HTTP_PORT": (
            "Exchange port outside direct TLS mode. Serves HTTPS with a certificate and key, "
            "otherwise plain HTTP."
        ),
        "HTTP_MAX_BODY_BYTES": (
            "Maximum request size in bytes. The default leaves room for a 32 MiB message encoded "
            "as base64 in EWS."
        ),
        "HTTP_MAX_CONNECTIONS": (
            "Maximum open connections across the direct HTTP and HTTPS listeners. Excess "
            "connections close immediately."
        ),
        "HTTP_MAX_CONNECTIONS_PER_ADDRESS": (
            "Simultaneous connections per client on those listeners. IPv6 clients share a limit "
            "per /64."
        ),
        "TLS_CERT": (
            "Path to the PEM certificate chain for HTTPS, SMTP STARTTLS and submission. Both "
            "submission listeners need a certificate and key."
        ),
        "TLS_KEY": "Path to the matching private key in PEM format.",
        "TLS_RELOAD_INTERVAL": (
            "Seconds between checks for a renewed certificate and key. The server loads the new "
            "pair without restarting. Use `0` to disable checks."
        ),
        "TRUSTED_PROXIES": (
            "Comma-separated proxy IPs or CIDR ranges allowed to supply `X-Real-IP` and "
            "`X-Forwarded-For`. Leave empty to ignore forwarded headers. Required for webmail "
            "behind a proxy."
        ),
    },
    "Message structure": {
        "MAX_HEADER_BYTES": (
            "Maximum combined header size in bytes for messages from SMTP, EWS and ActiveSync."
        ),
        "MAX_HEADER_FIELD_BYTES": "Maximum bytes in a single header field.",
        "MAX_HEADER_FIELDS": "Maximum header fields in one block.",
        "MAX_MIME_PARTS": "Maximum MIME parts per message.",
    },
    "SMTP listeners": {
        "SMTP_HOST": (
            "Comma-separated addresses for incoming mail. Defaults to `0.0.0.0` with direct TLS "
            "or trusted proxies."
        ),
        "SMTP_PORT": "Port for mail from other servers. Use 25 in production.",
        "SMTP_MX_AUTH": (
            "Allow authenticated submission on the incoming mail port after STARTTLS. Only "
            "needed for older devices. Requires a TLS certificate and key."
        ),
        "MSA_HOST": (
            "Comma-separated addresses for authenticated submission. Defaults to `0.0.0.0` with "
            "direct TLS or trusted proxies."
        ),
        "MSA_SUBMISSION_PORT": "Submission port with STARTTLS. Use 587 in production.",
        "MSA_SMTPS_PORT": "Submission port with implicit TLS. Use 465 in production.",
    },
    "Sending and DKIM": {
        "SMARTHOST": (
            "Send outgoing mail through a relay at `host:port`. Leave empty to deliver directly "
            "to each recipient's mail exchanger."
        ),
        "SMARTHOST_USER": "SMTP username for the relay. Leave empty for unauthenticated delivery.",
        "SMARTHOST_PASSWORD": "Private SMTP password for the relay.",
        "HELO_NAME": (
            "Name in SMTP greetings and outgoing EHLO. Match the sending IP's reverse DNS, for "
            "example `mail.example.org`."
        ),
        "OUTBOUND_SOURCE_IP": (
            "Local IP to use for outbound delivery. This fixes the address and IP family for SPF "
            "and reverse DNS. Otherwise the operating system chooses."
        ),
        "DKIM_DOMAIN": (
            "Primary signing domain. Set this, the selector and the key path together to enable "
            "DKIM signing."
        ),
        "DKIM_SELECTOR": "Selector for the primary DKIM key.",
        "DKIM_KEY_PATH": "Path to the primary DKIM private key in PEM format.",
        "DKIM_KEYS": (
            "Additional keys as comma-separated `domain:selector:key-path` entries. The server "
            "signs with the From domain's key when available, otherwise the primary key."
        ),
        "DKIM_DIR": "Directory where setup and the admin panel save DKIM keys.",
    },
    "Sender checks and forwarding": {
        "INBOUND_AUTH": (
            "Check SPF, DKIM, DMARC and ARC, add `Authentication-Results` and move mail that "
            "fails the sender's DMARC policy to Junk. Disable only if an upstream filter already "
            "checks mail."
        ),
        "INBOUND_AUTHSERV_ID": (
            "Identifier for the service that adds the header. Defaults to `PYEXCHANGE_HELO_NAME` "
            "or the machine's host name."
        ),
        "ARC_TRUSTED_SEALERS": (
            "Comma-separated domains whose valid ARC chains can restore Inbox delivery after a "
            "DMARC failure if they saw a pass. Without this list, the server checks and records "
            "ARC only."
        ),
        "FORWARDER_PROVIDERS": (
            "Add comma-separated `domain=authserv-id` pairs to the Outlook.com and Gmail "
            "providers available in trusted forwarders. For Google Workspace, for example, use "
            "`example.com=mx.google.com`."
        ),
        "SRS_SECRET": (
            "Private key for rewriting return addresses on mail forwarded by rules. Leave empty "
            "to disable Sender Rewriting Scheme (SRS)."
        ),
        "SRS_DOMAIN": "Domain for rewritten return addresses.",
        "HELO_FORGERY_REJECT": (
            "Reject unauthenticated clients claiming this server's name, address or mail domain "
            "in their greeting. The reply at MAIL FROM is `550 5.7.1`."
        ),
        "HELO_OWN_NAMES": (
            "Extra host names, domains or addresses to protect from forged greetings, separated "
            "by commas."
        ),
        "DMARC_REPORT_ADDRESS": (
            "Mailbox receiving aggregate DMARC reports (the `rua=` address). If empty, the "
            "server looks for a single local `dmarc-reports` user."
        ),
    },
    "Spam and greylisting": {
        "RSPAMD_URL": (
            "Base URL of the Rspamd scanner, for example `http://127.0.0.1:11333`. Leave empty "
            "to disable scanning."
        ),
        "RSPAMD_TIMEOUT": "Seconds to wait for each Rspamd request.",
        "RSPAMD_PASSWORD": (
            "Private controller password for training Rspamd when someone moves mail into or out "
            "of Junk."
        ),
        "RSPAMD_CONTROLLER_URL": (
            "Base URL of the controller. Defaults to the scanner's host on port 11334."
        ),
        "GREYLIST": (
            "Ask the sender to retry with `451 4.7.1` after DATA when Rspamd requests a delay. "
            "Requires Rspamd."
        ),
        "GREYLIST_MIN_WAIT": (
            "Seconds after the first deferral before the same message can bypass further "
            "greylisting."
        ),
    },
    "SMTP limits": {
        "SMTP_LIMITS": "Enable per-client and account SMTP limits.",
        "SMTP_MAX_CONNECTIONS": (
            "Maximum open connections per client IP. IPv6 clients share a limit per /64."
        ),
        "SMTP_CONNECTIONS_PER_MINUTE": "New connections per client IP per minute.",
        "SMTP_MESSAGES_PER_CONNECTION": "Messages per SMTP session.",
        "SMTP_RECIPIENTS_PER_MESSAGE": "Recipients per message for an unauthenticated client.",
        "SMTP_MESSAGES_PER_HOUR": "Messages per hour from one unauthenticated client IP.",
        "SMTP_AUTH_MESSAGES_PER_HOUR": (
            "Messages per hour for a signed-in account, across client addresses."
        ),
        "SMTP_AUTH_RECIPIENTS_PER_MESSAGE": "Recipients per message for a signed-in account.",
        "SMTP_MAX_TOTAL_CONNECTIONS": (
            "Maximum open SMTP connections across all clients. Additional connections receive "
            "`421 4.3.2`."
        ),
        "SMTP_DATA_MEMORY_MIB": (
            "Total MiB available to buffer incoming SMTP DATA. Leave room for the rest of the "
            "server. Messages over budget get `451 4.3.2`."
        ),
        "SMTP_DATA_TIMEOUT": (
            "Seconds allowed for a message to arrive after DATA before the connection closes."
        ),
        "SMTP_INBOUND_AUTH_CONCURRENCY": (
            "Concurrent SPF, DKIM and DMARC checks. Other messages wait, then get `451 4.3.2`. "
            "This leaves workers available for sign-in and sync during slow DNS lookups."
        ),
        "SMTP_MIN_FREE_MIB": (
            "Minimum free MiB on the database volume. Below this, MAIL FROM and the end of DATA "
            "get `452 4.3.1` for retry. Reserve room for several large messages."
        ),
        "SMTP_LIMIT_EXEMPT": (
            "Comma-separated IPs and CIDR ranges exempt from per-client limits and HELO checks. "
            "Loopback and the server's own addresses are already exempt."
        ),
    },
    "Sign-in and logging": {
        "LOG_LEVEL": (
            "Log detail. Choose DEBUG, INFO, WARNING, ERROR or CRITICAL. Invalid values fall "
            "back to INFO."
        ),
        "AUTH_LIMIT": (
            "Limit failed sign-ins across SMTP, ActiveSync, EWS, Autodiscover and webmail. "
            "Required for HTTP listeners beyond loopback."
        ),
        "AUTH_LIMIT_THRESHOLD": (
            "Distinct bad credentials from a single IP within the time window that trigger a block."
        ),
        "AUTH_LIMIT_WINDOW": "Seconds over which failed sign-ins count.",
        "AUTH_LIMIT_BLOCKS": (
            "Block durations in seconds, separated by commas. Repeat offences advance through "
            "the list up to the final duration."
        ),
        "ADMIN_ALLOW_IPS": (
            "Comma-separated IPs or CIDR ranges that may reach `/admin`. Other addresses get "
            "HTTP 404. Empty allows any IP to reach the sign-in check."
        ),
    },
    "Alerts": {
        # (The monitor's name for it, whole: one line in one file serves both.)
        "PYX_NTFY_URL": (
            "Address of the ntfy topic that alerts for your phone go to. On Docker, put it in "
            "`secrets/monitor.env`, where the monitor reads it too. On systemd the root helper "
            "has it in `/etc/pyexchangeserver/backup/ntfy.env`, and the server doesn't read it. "
            "Whoever knows it can read the alerts."
        ),
    },
    "Webmail": {
        "WEB_PORT": (
            "Separate webmail port. Leave empty to disable this listener. Direct TLS serves "
            "webmail on the shared HTTPS port."
        ),
        "WEB_HOST": "Bind addresses for the separate webmail listener.",
        "WEB_ORIGIN": (
            "Required public origin for cookies and origin checks, for example "
            "`https://webmail.example.org`. The server never infers it from the Host header."
        ),
        "WEB_MAX_BODY": (
            "Maximum web upload in bytes. Lowering it can further restrict the 35 MiB total "
            "attachment limit per message."
        ),
        "WEB_REQUIRE_TOTP": (
            "Require two-step sign-in before opening webmail. An unrecognised value turns this on."
        ),
        "WEB_MAX_STREAMS": "Maximum simultaneous live update streams across all users.",
        "WEB_WARM_INTERVAL": (
            "Seconds between read-only Inbox renders for a few active sessions. This can speed "
            "up the first visit after the server has been idle. Use `0` to disable."
        ),
        "WEB_DEV": (
            "Local development only. Allows an HTTP loopback origin and omits the Secure cookie "
            "flag. Requires a loopback web host. Leave off on a live server."
        ),
    },
    "Direct TLS and setup": {
        "DIRECT_TLS": (
            "Serve HTTP and HTTPS directly. The setup wizard enables this mode for installations "
            "without a reverse proxy."
        ),
        "DIRECT_WEB_HOST": (
            "Webmail host name in direct TLS mode, for example `webmail.example.org`. Required "
            "in this mode."
        ),
        "DIRECT_HTTPS_PORT": "Shared HTTPS port for Exchange and webmail in direct mode.",
        "DIRECT_HTTP_PORT": "HTTP port for ACME challenges and redirects to HTTPS in direct mode.",
        "SETUP_PORT": (
            "First-run wizard port. The wizard starts only when this is set, setup is incomplete "
            "and the database has no user."
        ),
        "DEPLOYMENT": (
            "The image sets `docker` to show Compose commands in the admin panel and let the "
            "server restart itself. Other values have no effect."
        ),
        "SELF_RESTART": (
            "Let the server restart itself to apply settings under systemd with `Restart=always` "
            "and no helper."
        ),
    },
    "Test recordings": {
        "CAPTURE_MAILBOXES": (
            "Record ActiveSync, EWS and Autodiscover requests and replies for these "
            "comma-separated test addresses. Leave empty on a live server. Recordings can "
            "contain private data."
        ),
        "CAPTURE_DIR": (
            "Private directory for test recordings. Set a path outside the repository before "
            "enabling capture."
        ),
    },
}


def env_names() -> list[str]:
    """Return the sorted environment names read by `Config._from_env`: without the prefix where
    they have it, whole where `os.environ` itself is asked for a name of the monitor's."""
    tree = ast.parse(CONFIG_PY.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and (
                (isinstance(node.func, ast.Name) and node.func.id in ("_env", "flag", "count"))
                or ast.unparse(node.func) == "os.environ.get"
            )
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            found.append(node.args[0].value)
    return sorted(set(found))


def _whole(name: str) -> str:
    return name if name.startswith("PYX_") else f"PYEXCHANGE_{name}"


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
    documented = {key for group in ENV_DOCS.values() for key in group}
    out = [
        f"{n} is read by config.py but not described in ENV_DOCS"
        for n in sorted(names - documented)
    ]
    out += [
        f"{n} is described in ENV_DOCS but config.py does not read it"
        for n in sorted(documented - names)
    ]
    return out


def reference() -> str:
    from pyexchangeserver.adminops import settings

    bad = problems()
    if bad:
        raise SystemExit("settings_reference.py: " + "; ".join(bad))
    lines = ["### Environment settings", ""]
    for title in ENV_DOCS:
        anchor = title.lower().replace(" ", "-")
        lines.append(f"- [{title}](#{anchor})")
    lines += [
        "",
        "Enable with `1`, `true`, `yes` or `on`. Disable with `0`, `false`, `no` or `off`.",
        "Defaults apply to a bare server. The installers and setup wizard add their own values.",
        "",
        "The **Admin panel** column shows how you can change each setting when the environment",
        "leaves it unset. **Apply** restarts the service. **Live** takes effect immediately.",
        "**Anti-spam** follows the Rspamd controls. A dash means you need the environment file.",
    ]
    for title, group in ENV_DOCS.items():
        lines += [
            "",
            f"#### {title}",
            "",
            "| Setting | Default | What it controls | Admin panel |",
            "|---|---|---|---|",
        ]
        for name, help_text in group.items():
            if name in settings.EDITABLE:
                panel = "Live" if name in settings.HOT_KEYS else "Apply"
            elif name in settings.MANAGED:
                panel = "Anti-spam"
            else:
                panel = "—"
            lines.append(
                f"| `{_whole(name)}` | {_cell(_default(name))} | {_cell(help_text)} | {panel} |"
            )
    lines += [
        "",
        "### Settings the admin panel can edit",
        "",
        "Look up the label you see on screen. The corresponding environment name is the key",
        "with `PYEXCHANGE_` in front. You can replace saved secrets without seeing the old value.",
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
        "### Settings managed by Anti-spam",
        "",
        "The Anti-spam page sets these values when you start or stop the bundled Rspamd service.",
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
