"""The wizard's routes: each step reads and writes ``server_setting`` so that it can resume."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import select

from .. import security
from ..admin.dkim_keygen import KeygenError, normalize_domain, public_txt_value
from ..adminops import deployment, dkim, passwords, roles
from ..adminops.acme import AcmeError, CertStore, needs_renewal, renew_if_due
from ..adminops.dnscheck import DomainSpec, bind_zone, expected_records
from ..adminops.helperclient import HelperError
from ..config import _parse_networks, _parse_port
from ..store import create_user, session_scope
from ..store.models import MailDomain, User, WebTotp
from ..web.core import totp
from ..web.core.components.dnsmatrix import dns_matrix
from ..web.core.render import html_response
from ..web.core.twostep import CodeVerdict, check_code, enable_two_step, has_two_step
from . import preflight, state, views
from .app import CTX_KEY, SESSION_KEY, SetupContext, render

log = logging.getLogger(__name__)

_HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_LOCAL = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,63}$")
_SELECTOR = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")


def _ctx(request: web.Request) -> SetupContext:
    return request.app[CTX_KEY]


def _csrf(request: web.Request) -> str:
    return request[SESSION_KEY].csrf


def _text(form: Any, name: str, limit: int = 300) -> str:
    value = form.get(name, "")
    return value.strip()[:limit] if isinstance(value, str) else ""


def _raw(form: Any, name: str, limit: int = 512) -> str:
    """A field exactly as typed (a password or a key: never trimmed, never logged)."""
    value = form.get(name, "")
    return value[:limit] if isinstance(value, str) else ""


async def _to_thread(fn: Any, *args: Any) -> Any:
    return await asyncio.to_thread(fn, *args)


# ---- index ------------------------------------------------------------------------------------


async def index(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    if SESSION_KEY not in request:
        return views.token_page(ctx.config)
    with session_scope(ctx.factory) as db:
        step = state.next_step(db)
    raise web.HTTPSeeOther(f"/step/{step}" if step != "finish" else "/step/finish")


# ---- 1. preflight -----------------------------------------------------------------------------


def _state_dir(ctx: SetupContext) -> Path:
    return ctx.config.state_dir or Path("/var/lib/pyexchange")


async def preflight_page(request: web.Request) -> web.StreamResponse:
    return render(request, "Checks", views.preflight_body(_csrf(request)), current="preflight")


async def preflight_run(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    checks, addresses = await preflight.run_preflight(ctx.probes, _state_dir(ctx))
    ctx.preflight_cache.update(addresses=addresses, checks=checks)
    node = views.preflight_result(
        _csrf(request), checks, bool(preflight.blocking(checks)), addresses.ipv4, addresses.ipv6
    )
    return html_response(node)


async def preflight_done(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    checks = ctx.preflight_cache.get("checks")
    addresses = ctx.preflight_cache.get("addresses")
    if checks is None or addresses is None or preflight.blocking(checks):
        raise web.HTTPSeeOther("/step/preflight")
    with session_scope(ctx.factory) as db:
        state.mark_done(
            db, "preflight", {"ipv4": addresses.ipv4 or "", "ipv6": addresses.ipv6 or ""}
        )
    raise web.HTTPSeeOther("/")


# ---- 2. domain and hostnames ------------------------------------------------------------------


def _domain_values(db: Any) -> dict[str, str]:
    saved = state.step_data(db, "domain")
    if saved:
        return {k: str(v) for k, v in saved.items() if k != "done"}
    found = state.step_data(db, "preflight")
    return {"ipv4": str(found.get("ipv4", "")), "ipv6": str(found.get("ipv6", ""))}


async def domain_page(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    with session_scope(ctx.factory) as db:
        values = _domain_values(db)
    return render(
        request, "Your domain", views.domain_body(_csrf(request), values, None), current="domain"
    )


def _valid_ip(text: str, version: int) -> bool:
    try:
        return ipaddress.ip_address(text).version == version
    except ValueError:
        return False


def _make_domain(ctx: SetupContext, values: dict[str, str]) -> None:
    """One transaction: the mail_domain row, its first DKIM key, the settings, the step."""
    domain, selector = values["domain"], values["selector"]
    with session_scope(ctx.factory) as db:
        old = state.step_data(db, "domain")
        previous = str(old.get("domain", ""))
        if previous and previous != domain:
            dkim.drop_domain_key(db, previous, ctx.config.dkim_dir)
            row = db.scalar(select(MailDomain).where(MailDomain.name == previous))
            if row is not None:
                db.delete(row)
            db.flush()
        row = db.scalar(select(MailDomain).where(MailDomain.name == domain))
        if row is None:
            row = MailDomain(name=domain)
            db.add(row)
        row.is_primary = True
        row.mail_host = values["mail_host"]
        db.flush()
        if row.selector != selector and row.key_path:
            dkim.drop_domain_key(db, domain, ctx.config.dkim_dir)
        if not row.key_path:
            dkim.make_domain_key(db, domain, selector, ctx.config.dkim_dir)
            db.flush()
        state.write_server_settings(
            db,
            {
                "DKIM_DOMAIN": domain,
                "DKIM_SELECTOR": row.selector,
                "DKIM_KEY_PATH": row.key_path,
                "HELO_NAME": values["mail_host"],
            },
        )
        state.mark_done(db, "domain", values)
        for later in ("dns", "tls"):  # a changed domain invalidates what depended on it
            if previous and previous != domain:
                state.delete(db, f"setup_{later}")


async def domain_submit(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    form = await request.post()
    values = {
        k: _text(form, k)
        for k in ("domain", "mail_host", "webmail_host", "ipv4", "ipv6", "selector")
    }
    error: str | None = None
    try:
        values["domain"] = normalize_domain(values["domain"])
    except KeygenError:
        error = "That does not look like a domain name. Use something like example.com."
    domain = values["domain"]
    values["mail_host"] = (values["mail_host"] or f"mail.{domain}").lower().rstrip(".")
    values["webmail_host"] = (values["webmail_host"] or f"webmail.{domain}").lower().rstrip(".")
    values["selector"] = (values["selector"] or "mail").lower()
    if error is None:
        for key, title in (
            ("mail_host", "The mail server name"),
            ("webmail_host", "The webmail name"),
        ):
            if not _HOST.match(values[key]) or not values[key].endswith("." + domain):
                example = key.split("_")[0]
                error = f"{title} must be a name inside {domain}, for example {example}.{domain}."
                break
    if error is None and not _SELECTOR.match(values["selector"]):
        error = "The DKIM name may only use letters, digits and dashes."
    if error is None and values["ipv4"] and not _valid_ip(values["ipv4"], 4):
        error = "That is not an IPv4 address."
    if error is None and values["ipv6"] and not _valid_ip(values["ipv6"], 6):
        error = "That is not an IPv6 address."
    if error is None and not (values["ipv4"] or values["ipv6"]):
        error = "Enter this server's public IP address."
    if error is None:
        try:
            await _to_thread(_make_domain, ctx, values)
        except (dkim.DkimError, state.SetupError) as exc:
            error = str(exc)
    if error is not None:
        return render(
            request,
            "Your domain",
            views.domain_body(_csrf(request), values, error),
            current="domain",
            status=400,
        )
    raise web.HTTPSeeOther("/")


# ---- 3. DNS -----------------------------------------------------------------------------------


def _spec(ctx: SetupContext) -> DomainSpec | None:
    with session_scope(ctx.factory) as db:
        info = state.step_data(db, "domain")
        if not info:
            return None
        row = db.scalar(select(MailDomain).where(MailDomain.name == str(info["domain"])))
        if row is None or not row.key_path:
            return None
        try:
            pem = Path(row.key_path).read_bytes()
            public = public_txt_value(pem).split("p=", 1)[1]
        except (OSError, ValueError, IndexError):
            return None
        return DomainSpec(
            name=row.name,
            mail_host=str(info["mail_host"]),
            webmail_host=str(info["webmail_host"]),
            selector=row.selector,
            dkim_public_key=public,
            ipv4=str(info.get("ipv4") or "") or None,
            ipv6=str(info.get("ipv6") or "") or None,
            helo_name=str(info["mail_host"]),
            is_primary=True,
            dkim_private_key_pem=pem,
            inbound_ready=False,  # MX is published last, from the panel's launch checklist
        )


async def dns_page(request: web.Request) -> web.StreamResponse:
    spec = _spec(_ctx(request))
    if spec is None:
        raise web.HTTPSeeOther("/step/domain")
    return render(request, "DNS records", views.dns_body(_csrf(request), spec.name), current="dns")


async def dns_matrix_fragment(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    spec = _spec(ctx)
    if spec is None:
        raise web.HTTPNotFound
    report = await ctx.checker.check(spec)
    return html_response(dns_matrix(report, poll_url="/step/dns/matrix", zone_url="/step/dns/zone"))


async def dns_zone(request: web.Request) -> web.StreamResponse:
    spec = _spec(_ctx(request))
    if spec is None:
        raise web.HTTPNotFound
    text = bind_zone(expected_records(spec), spec.name)
    return web.Response(
        text=text,
        content_type="text/plain",
        headers={"Content-Disposition": f'attachment; filename="{spec.name}.zone.txt"'},
    )


async def dns_done(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    with session_scope(ctx.factory) as db:
        state.mark_done(db, "dns")
    raise web.HTTPSeeOther("/")


# ---- 4. TLS -----------------------------------------------------------------------------------


def _tls_names(info: dict[str, Any]) -> list[str]:
    return [str(info["mail_host"]), str(info["webmail_host"]), f"autodiscover.{info['domain']}"]


async def tls_page(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    with session_scope(ctx.factory) as db:
        info = state.step_data(db, "domain")
        values = {k: str(v) for k, v in state.step_data(db, "tls").items() if k != "done"}
    if not info:
        raise web.HTTPSeeOther("/step/domain")
    body = views.tls_body(
        _csrf(request), str(info["domain"]), _tls_names(info), values, None, ctx.acme_listener
    )
    return render(request, "Certificate", body, current="tls")


async def _default_issue(ctx: SetupContext, names: list[str], email: str | None) -> None:
    store = CertStore(_state_dir(ctx) / "tls")
    async with aiohttp.ClientSession() as http:
        await renew_if_due(store, ctx.responder, names, contact_email=email, session=http)


async def _run_issue(ctx: SetupContext, names: list[str], email: str | None) -> None:
    ctx.tls_task.update(state="running", message="")
    try:
        if ctx.issue is not None:
            await ctx.issue(names, email)
        else:
            await _default_issue(ctx, names, email)
        ctx.tls_task.update(state="ok", message="")
    except AcmeError as exc:
        ctx.tls_task.update(state="error", message=str(exc))
    except Exception:
        log.exception("setup: the certificate could not be ordered")
        ctx.tls_task.update(
            state="error", message="The certificate could not be ordered. See the server log."
        )


DEFAULT_BIND = "127.0.0.1"


def parse_bind_address(text: str) -> str | None:
    """The address the protocol and web listeners bind in own-proxy mode, or ``None``: one IP,
    loopback, private, link-local or shared (CGNAT) -- never the wildcard and never a public
    address, because behind the proxy both listeners speak plain HTTP (TLS only once a certificate
    is configured)."""
    try:
        addr = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    if addr.is_unspecified or addr.is_multicast or addr.is_global:
        return None
    return str(addr)


def _write_proxy_settings(
    ctx: SetupContext, info: dict[str, Any], proxies: str, port: int, bind: str
) -> None:
    with session_scope(ctx.factory) as db:
        state.write_server_settings(
            db,
            {
                "WEB_PORT": str(port),
                "WEB_ORIGIN": f"https://{info['webmail_host']}",
                "TRUSTED_PROXIES": proxies,
                "HTTP_HOST": bind,
                "WEB_HOST": bind,
            },
        )
        state.mark_done(db, "tls", {"mode": "proxy", "bind": bind})


async def tls_submit(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    form = await request.post()
    with session_scope(ctx.factory) as db:
        info = state.step_data(db, "domain")
    if not info:
        raise web.HTTPSeeOther("/step/domain")
    mode = _text(form, "mode")
    values = {
        "email": _text(form, "email"),
        "proxies": _text(form, "proxies"),
        "web_port": _text(form, "web_port") or "8444",
        "bind": _text(form, "bind") or DEFAULT_BIND,
    }
    names = _tls_names(info)

    def again(error: str) -> web.StreamResponse:
        body = views.tls_body(
            _csrf(request), str(info["domain"]), names, values, error, ctx.acme_listener
        )
        return render(request, "Certificate", body, current="tls", status=400)

    if mode == "proxy":
        networks, ignored = _parse_networks(values["proxies"])
        port, ok = _parse_port(values["web_port"])
        bind = parse_bind_address(values["bind"])
        if bind is None:
            return again(
                "Enter one loopback or private address for this server to listen on, such as "
                "127.0.0.1 or the Docker bridge 172.17.0.1. Not 0.0.0.0 and not a public address: "
                "behind your proxy this server speaks plain HTTP until you give it a certificate."
            )
        if not networks or ignored:
            return again("Enter the addresses your proxy connects from, for example 172.18.0.0/16.")
        if not ok or port is None:
            return again("The port must be a number from 1 to 65535.")
        try:
            await _to_thread(_write_proxy_settings, ctx, info, ", ".join(networks), port, bind)
        except state.SetupError as exc:
            return again(str(exc))
        raise web.HTTPSeeOther("/")
    if mode != "letsencrypt":
        return again("Choose one of the two.")
    if values["email"] and not re.match(
        r"^[^@\s<>\",;]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$", values["email"]
    ):
        return again("That email address does not look right.")
    if ctx.tls_task.get("state") != "running":
        ctx.tls_task = {"state": "running", "message": "", "names": names}
        ctx.tls_task["task"] = asyncio.ensure_future(
            _run_issue(ctx, names, values["email"] or None)
        )
    return render(request, "Certificate", views.tls_waiting_body(), current="tls")


async def tls_status(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    return html_response(
        views.tls_progress(
            _csrf(request),
            str(ctx.tls_task.get("state", "error")),
            str(ctx.tls_task.get("message") or "Nothing is running."),
        )
    )


def _write_direct_settings(ctx: SetupContext, info: dict[str, Any]) -> bool:
    store = CertStore(_state_dir(ctx) / "tls")
    if needs_renewal(store.current_chain(), _tls_names(info)):
        return False
    with session_scope(ctx.factory) as db:
        state.write_server_settings(
            db,
            {
                "DIRECT_TLS": "1",
                "DIRECT_WEB_HOST": str(info["webmail_host"]),
                "WEB_ORIGIN": f"https://{info['webmail_host']}",
                "TLS_CERT": str(store.chain_path),
                "TLS_KEY": str(store.key_path),
            },
        )
        state.mark_done(db, "tls", {"mode": "letsencrypt"})
    return True


async def tls_done(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    with session_scope(ctx.factory) as db:
        info = state.step_data(db, "domain")
    if not info or not await _to_thread(_write_direct_settings, ctx, info):
        raise web.HTTPSeeOther("/step/tls")
    raise web.HTTPSeeOther("/")


# ---- 5. the first account ---------------------------------------------------------------------


def password_problem(password: str, local: str, domain: str) -> str | None:
    """The first reason the admin password is refused (``adminops.passwords``), or ``None``."""
    found = passwords.problems(password, f"{local}@{domain}")
    return found[0] if found else None


def _make_account(ctx: SetupContext, address: str, password: str, display: str) -> None:
    with session_scope(ctx.factory) as db:
        user = create_user(db, address, password, display_name=display)
        db.flush()
        roles.promote_first_user(db, user)
        state.mark_done(db, "account", {"address": address})


def _existing_admin(ctx: SetupContext) -> tuple[int, str, bool] | None:
    """The account a resumed wizard finds: ``(id, address, has two-step)``. It is the one the
    account step recorded, else the first account made."""
    with session_scope(ctx.factory) as db:
        address = str(state.step_data(db, "account").get("address", ""))
        user = db.scalar(select(User).where(User.primary_address == address)) if address else None
        if user is None:
            user = db.scalar(select(User).order_by(User.id).limit(1))
        if user is None:
            return None
        return user.id, user.primary_address, has_two_step(db, user.id)


def _resume(ctx: SetupContext, password: str, code: str) -> str | None:
    """Check the existing account's password (and two-step code); ``None`` when right, else the
    sentence for the page. Marks the account (and a two-step already on) as done."""
    now = datetime.now(UTC)
    with session_scope(ctx.factory) as db:
        address = str(state.step_data(db, "account").get("address", ""))
        user = db.scalar(select(User).where(User.primary_address == address)) if address else None
        if user is None:
            user = db.scalar(select(User).order_by(User.id).limit(1))
        if user is None:
            return "There is no account to continue with."
        try:
            right = security.verify_password(user.password_hash, password)
        except (InvalidHashError, VerificationError):
            right = False
        if not right:
            return "That password is not right."
        row = db.get(WebTotp, user.id)
        if row is not None:
            verdict = check_code(db, row, code, now, user.primary_address)
            if verdict is CodeVerdict.LOCKED:
                db.commit()
                return "Too many wrong codes. Wait a while and try again."
            if verdict is not CodeVerdict.ACCEPTED:
                db.commit()
                return "That code is not right."
        state.mark_done(db, "account", {"address": user.primary_address})
        if row is not None:
            state.mark_done(db, "twostep")
    return None


async def account_resume(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    existing = _existing_admin(ctx)
    if existing is None:
        raise web.HTTPSeeOther("/step/account")
    form = await request.post()
    error = await _to_thread(
        _resume, ctx, _raw(form, "password", passwords.MAX_LENGTH + 1), _text(form, "code", 64)
    )
    if error is not None:
        return render(
            request,
            "Your account",
            views.resume_body(_csrf(request), existing[1], existing[2], error),
            current="account",
            status=400,
        )
    raise web.HTTPSeeOther("/")


async def account_page(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    with session_scope(ctx.factory) as db:
        info = state.step_data(db, "domain")
    if not info:
        raise web.HTTPSeeOther("/step/domain")
    existing = _existing_admin(ctx)
    if existing is not None:
        return render(
            request,
            "Your account",
            views.resume_body(_csrf(request), existing[1], existing[2], None),
            current="account",
        )
    return render(
        request,
        "Your account",
        views.account_body(_csrf(request), str(info["domain"]), {}, None),
        current="account",
    )


async def account_submit(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    form = await request.post()
    with session_scope(ctx.factory) as db:
        info = state.step_data(db, "domain")
        exists = state.has_users(db)
    if not info:
        raise web.HTTPSeeOther("/step/domain")
    local = _text(form, "local", 64).lower()
    display = _text(form, "display_name", 120)
    password = _raw(form, "password", passwords.MAX_LENGTH + 1)
    confirm = _raw(form, "confirm", passwords.MAX_LENGTH + 1)
    domain = str(info["domain"])
    error: str | None = None
    if exists:
        error = "An account already exists. Continue to the next step."
    elif not _LOCAL.match(local):
        error = "Use letters, digits, dots, dashes or underscores before the @."
    elif password != confirm:
        error = "The two passwords are not the same."
    else:
        error = password_problem(password, local, domain)
    if error is None:
        try:
            await _to_thread(_make_account, ctx, f"{local}@{domain}", password, display)
        except ValueError as exc:
            error = str(exc)
    if error is not None:
        values = {"local": local, "display_name": display}  # the password is never sent back
        return render(
            request,
            "Your account",
            views.account_body(_csrf(request), domain, values, error),
            current="account",
            status=400,
        )
    raise web.HTTPSeeOther("/")


# ---- 6. two-step ------------------------------------------------------------------------------


def _admin(ctx: SetupContext) -> tuple[int, str] | None:
    with session_scope(ctx.factory) as db:
        address = str(state.step_data(db, "account").get("address", ""))
        user = db.scalar(select(User).where(User.primary_address == address)) if address else None
        return (user.id, user.primary_address) if user else None


def _twostep_page(request: web.Request, error: str | None, status: int = 200) -> web.StreamResponse:
    ctx = _ctx(request)
    admin = _admin(ctx)
    if admin is None:
        raise web.HTTPSeeOther("/step/account")
    session = request[SESSION_KEY]
    if "recovery" not in session.data:
        with session_scope(ctx.factory) as db:
            if has_two_step(db, admin[0]):  # a crash lost the codes: prove it is the owner
                raise web.HTTPSeeOther("/step/account")
    if "recovery" in session.data:
        return render(
            request,
            "Two-step",
            views.recovery_body(_csrf(request), session.data["recovery"]),
            current="twostep",
        )
    secret = session.data.setdefault("totp_secret", totp.new_secret())
    uri = totp.provisioning_uri(secret, admin[1], "Mail server")
    body = views.twostep_body(
        _csrf(request), admin[1], totp.qr_svg(uri), totp.group_secret(secret), error
    )
    return render(request, "Two-step", body, current="twostep", status=status)


async def twostep_page(request: web.Request) -> web.StreamResponse:
    return _twostep_page(request, None)


def _enable(ctx: SetupContext, user_id: int, secret: str, code: str) -> list[str] | None:
    with session_scope(ctx.factory) as db:
        codes = enable_two_step(db, user_id, secret, code)
        if codes is not None:
            state.put_json(db, "setup_twostep_pending", {"user": user_id})
        return codes


async def twostep_submit(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    admin = _admin(ctx)
    session = request[SESSION_KEY]
    secret = session.data.get("totp_secret")
    if admin is None or not secret:
        raise web.HTTPSeeOther("/step/twostep")
    form = await request.post()
    code = _text(form, "code", 32)
    codes = await _to_thread(_enable, ctx, admin[0], secret, code)
    if codes is None:
        return _twostep_page(
            request, "That code is not right. Wait for a new one and try again.", 400
        )
    session.data["recovery"] = codes
    session.data.pop("totp_secret", None)
    raise web.HTTPSeeOther("/step/twostep")


async def twostep_ack(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    session = request[SESSION_KEY]
    form = await request.post()
    if "recovery" not in session.data or form.get("saved") != "1":
        raise web.HTTPSeeOther("/step/twostep")
    session.data.pop("recovery", None)
    with session_scope(ctx.factory) as db:
        state.mark_done(db, "twostep")
    raise web.HTTPSeeOther("/")


# ---- 7. optional components -------------------------------------------------------------------


def commands() -> dict[str, str]:
    """What to run by hand for each optional component (docker lines in a container)."""
    return {
        "rspamd": deployment.rspamd_command("/opt/pyexchangeserver"),
        "monitor": deployment.monitor_command(),
        "alerts": (
            "Not available in a container: the alert settings are kept by a host service."
            if deployment.in_docker()
            else "Put the ntfy server and topic in /etc/pyexchangeserver/backup/ntfy.env "
            "(docs/operations.md)."
        ),
        "backup": deployment.backup_command(),
    }


async def _helper_up(ctx: SetupContext) -> tuple[bool, bool, bool]:
    """``(helper answers, docker installed, litestream installed)``."""
    litestream = bool(ctx.probes.which("litestream")) or Path("/usr/local/bin/litestream").is_file()
    try:
        status = await ctx.helper().status()
    except (HelperError, OSError):
        return False, bool(ctx.probes.which("docker")), litestream
    return True, status.docker, status.configured.get("litestream", litestream)


async def components_page(
    request: web.Request,
    notices: list[str] | None = None,
    shown: list[tuple[str, str]] | None = None,
) -> web.StreamResponse:
    ctx = _ctx(request)
    helper_ok, docker, litestream = await _helper_up(ctx)
    body = views.components_body(
        _csrf(request), helper_ok, docker, litestream, notices or [], shown or [], commands()
    )
    return render(request, "Extras", body, current="components")


def _store_rspamd(ctx: SetupContext, password: str) -> None:
    with session_scope(ctx.factory) as db:
        state.write_server_settings(
            db, {"RSPAMD_URL": "http://127.0.0.1:11333", "RSPAMD_PASSWORD": password}
        )


async def components_action(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    action = request.match_info["action"]
    form = await request.post()
    notices: list[str] = []
    shown: list[tuple[str, str]] = []
    helper = ctx.helper()
    try:
        if action == "rspamd":
            result = await helper.rspamd_enable()
            if result.secret:
                await _to_thread(_store_rspamd, ctx, result.secret)
            notices.append(
                result.message
                or "The spam filter is on. It takes effect after the restart at the end."
            )
        elif action == "monitor":
            notices.append((await helper.monitor_enable()).message or "Health checks are on.")
        elif action == "alerts":
            result = await helper.alerts_configure(
                ntfy_server=_text(form, "ntfy_server"), ntfy_topic=_text(form, "ntfy_topic")
            )
            notices.append(result.message or "Alert settings saved.")
        elif action == "backup":
            result = await helper.backup_configure(
                endpoint=_text(form, "endpoint"),
                bucket=_text(form, "bucket"),
                access_key_id=_text(form, "access_key_id"),
                secret_access_key=_raw(form, "secret_access_key"),
            )
            if result.secret:
                shown.append(("Backup encryption key", result.secret))
            enabled = await helper.backup_enable()
            notices.append(enabled.message or result.message or "Backups are on.")
        else:
            raise web.HTTPNotFound
    except HelperError as exc:
        notices.append(f"That did not work: {exc}")
    except OSError:
        notices.append("The helper service could not be reached.")
    return await components_page(request, notices, shown)


async def components_done(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    with session_scope(ctx.factory) as db:
        state.mark_done(db, "components")
    raise web.HTTPSeeOther("/")


# ---- finish -----------------------------------------------------------------------------------

REQUIRED = ("domain", "tls", "account", "twostep")


def _summary(ctx: SetupContext) -> tuple[list[tuple[str, str]], list[str], dict[str, Any]]:
    with session_scope(ctx.factory) as db:
        done = state.done_steps(db)
        domain = state.step_data(db, "domain")
        tls = state.step_data(db, "tls")
        account = state.step_data(db, "account")
    missing = [s for s in REQUIRED if s not in done]
    summary = [
        ("Domain", str(domain.get("domain", "-"))),
        ("Webmail", f"https://{domain.get('webmail_host', '-')}"),
        (
            "Certificate",
            {"letsencrypt": "Let's Encrypt, handled by this server", "proxy": "your own proxy"}.get(
                str(tls.get("mode")), "-"
            ),
        ),
        ("Administrator", str(account.get("address", "-"))),
    ]
    if tls.get("mode") == "proxy":
        summary.insert(
            3,
            (
                "Web and protocol listeners",
                f"{tls.get('bind', DEFAULT_BIND)} (plain HTTP, for the proxy)",
            ),
        )
        summary.insert(4, ("Mail encryption (STARTTLS)", views.SMTP_CERT_NOTE))
    return summary, missing, domain


async def finish_page(request: web.Request) -> web.StreamResponse:
    summary, missing, _domain = _summary(_ctx(request))
    return render(
        request, "Finish", views.finish_body(_csrf(request), summary, missing), current="finish"
    )


async def finish_submit(request: web.Request) -> web.StreamResponse:
    ctx = _ctx(request)
    _summary_, missing, domain = _summary(ctx)
    if missing:
        raise web.HTTPSeeOther("/step/finish")
    with session_scope(ctx.factory) as db:
        state.put(db, state.COMPLETE, "1")
        state.delete(db, state.TOKEN)
        state.delete(db, state.MARKER)
        state.audit.record(
            db,
            action="setup-complete",
            actor=state.ACTOR.address,
            target=str(domain.get("domain", "")),
        )
    response = views.done_page(f"https://{domain['webmail_host']}")
    response.del_cookie("pyx_setup", path="/")
    ctx.finished = True  # from the next request on, every address answers 404
    ctx.sessions.clear()
    asyncio.get_running_loop().call_later(ctx.exit_delay, ctx.stop.set)
    return response


def add_step_routes(app: web.Application) -> None:
    r = app.router
    r.add_get("/", index)
    r.add_get("/step/preflight", preflight_page)
    r.add_get("/step/preflight/run", preflight_run)
    r.add_post("/step/preflight", preflight_done)
    r.add_get("/step/domain", domain_page)
    r.add_post("/step/domain", domain_submit)
    r.add_get("/step/dns", dns_page)
    r.add_get("/step/dns/matrix", dns_matrix_fragment)
    r.add_get("/step/dns/zone", dns_zone)
    r.add_post("/step/dns", dns_done)
    r.add_get("/step/tls", tls_page)
    r.add_post("/step/tls", tls_submit)
    r.add_get("/step/tls/status", tls_status)
    r.add_post("/step/tls/done", tls_done)
    r.add_get("/step/account", account_page)
    r.add_post("/step/account", account_submit)
    r.add_post("/step/account/resume", account_resume)
    r.add_get("/step/twostep", twostep_page)
    r.add_post("/step/twostep", twostep_submit)
    r.add_post("/step/twostep/ack", twostep_ack)
    r.add_get("/step/components", components_page)
    r.add_post("/step/components/{action:rspamd|monitor|alerts|backup}", components_action)
    r.add_post("/step/components", components_done)
    r.add_get("/step/finish", finish_page)
    r.add_post("/finish", finish_submit)
