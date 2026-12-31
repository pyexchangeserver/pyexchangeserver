"""The wizard end to end against a real setup server, a fake DNS and no helper."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from lxml import html as lxml_html
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from adminops.fake_dns import FakeResolver
from adminops.test_dnscheck import good_dns
from pyexchangeserver.adminops import deployment
from pyexchangeserver.adminops.dnscheck import answer_txt
from pyexchangeserver.adminops.settings import config_from_database
from pyexchangeserver.config import Config
from pyexchangeserver.setup import state, steps
from pyexchangeserver.store import session_scope
from pyexchangeserver.store.models import AdminAudit, MailDomain, User, WebTotp
from pyexchangeserver.web.core import totp

from .harness import Browser, make_config, running

PASSWORD = "correct horse battery staple 7"
DOMAIN_FORM = {
    "domain": "Example.com",
    "mail_host": "",
    "webmail_host": "",
    "ipv4": "203.0.113.10",
    "ipv6": "2001:db8::10",
    "selector": "default",
}


async def _through_domain(b: Browser) -> None:
    await b.sign_in()
    root = await b.get("/")
    assert root.status == 303 and root.headers["Location"] == "/step/preflight"
    await b.get("/step/preflight")
    run = await b.get("/step/preflight/run")
    assert run.status == 200 and "Continue" in run.body_text
    assert (await b.post("/step/preflight")).status == 303
    await b.get("/step/domain")
    resp = await b.post("/step/domain", DOMAIN_FORM)
    assert resp.status == 303, resp.body_text


async def test_domain_validation_and_the_key(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await b.sign_in()
        await b.get("/step/domain")
        bad = [
            {**DOMAIN_FORM, "domain": "not a domain"},
            {**DOMAIN_FORM, "mail_host": "mail.other.org"},
            {**DOMAIN_FORM, "ipv4": "999.1.1.1"},
            {**DOMAIN_FORM, "ipv4": "", "ipv6": ""},
            {**DOMAIN_FORM, "selector": "a b"},
        ]
        for form in bad:
            resp = await b.post("/step/domain", form)
            assert resp.status == 400, form
            assert 'role="alert"' in resp.body_text
        with session_scope(factory) as s:
            assert s.scalar(select(MailDomain)) is None
        assert (await b.post("/step/domain", DOMAIN_FORM)).status == 303
        with session_scope(factory) as s:
            row = s.scalar(select(MailDomain))
            assert row and row.name == "example.com" and row.is_primary
            assert row.mail_host == "mail.example.com" and row.selector == "default"
            assert Path(row.key_path).read_bytes().startswith(b"-----BEGIN")
            assert state.get(s, "DKIM_DOMAIN") == "example.com"
        # saying it again keeps the key; changing the domain drops the old row and key
        old_key = Path(row.key_path)
        assert (await b.post("/step/domain", DOMAIN_FORM)).status == 303
        assert old_key.exists()
        assert (await b.post("/step/domain", {**DOMAIN_FORM, "domain": "other.org"})).status == 303
        with session_scope(factory) as s:
            assert [r.name for r in s.scalars(select(MailDomain))] == ["other.org"]
        assert not old_key.exists()


async def test_the_wizard_resumes_from_server_setting(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
    async with running(tmp_path, factory) as again:  # a new process, the same database
        await again.sign_in()
        root = await again.get("/")
        assert root.status == 303 and root.headers["Location"] == "/step/dns"


async def test_dns_step_matrix_zone_and_a_hostile_txt(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    resolver = FakeResolver()
    async with running(tmp_path, factory, resolver=resolver) as b:
        await _through_domain(b)
        spec = steps._spec(b.ctx)
        assert spec is not None and spec.inbound_ready is False
        good_dns(spec, resolver)
        page = await b.get("/step/dns")
        assert page.status == 200 and "/step/dns/matrix" in page.body_text
        matrix = await b.get("/step/dns/matrix")
        assert matrix.status == 200 and 'data-record="mx"' in matrix.body_text
        evil = "<script>alert(1)</script><img src=x onerror=alert(2)>"
        resolver.set("_dmarc.example.com", "TXT", answer_txt(evil))
        resolver.set("example.com", "TXT", answer_txt("v=spf1 " + evil))
        hostile = await b.get("/step/dns/matrix")
        text = hostile.body_text
        assert "<script" not in text.lower() and "<img" not in text
        zone = await b.get("/step/dns/zone")
        assert zone.status == 200 and "$ORIGIN example.com." in zone.body_text
        assert "attachment" in zone.headers["Content-Disposition"]
        assert (await b.post("/step/dns")).status == 303


async def test_tls_letsencrypt_writes_the_direct_settings(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        await b.get("/step/tls")
        bad = await b.post("/step/tls", {"mode": "letsencrypt", "email": "not an email"})
        assert bad.status == 400
        resp = await b.post("/step/tls", {"mode": "letsencrypt", "email": "me@example.com"})
        assert resp.status == 200 and "/step/tls/status" in resp.body_text
        await b.ctx.tls_task["task"]
        status = await b.get("/step/tls/status")
        assert "The certificate is in place" in status.body_text
        assert (await b.post("/step/tls/done")).status == 303
        with session_scope(factory) as s:
            assert state.get(s, "DIRECT_TLS") == "1"
            assert state.get(s, "WEB_ORIGIN") == "https://webmail.example.com"
            assert state.get(s, "DIRECT_WEB_HOST") == "webmail.example.com"
            assert state.step_data(s, "tls")["mode"] == "letsencrypt"


async def test_tls_failure_is_said_plainly(tmp_path: Path, factory: sessionmaker[Session]) -> None:
    from pyexchangeserver.adminops.acme import ChallengeFailed

    async with running(tmp_path, factory) as b:
        await _through_domain(b)

        async def refuse(_names: list[str], _email: str | None) -> None:
            raise ChallengeFailed("mail.example.com", "The name does not point here yet.")

        b.ctx.issue = refuse
        await b.post("/step/tls", {"mode": "letsencrypt"})
        await b.ctx.tls_task["task"]
        status = await b.get("/step/tls/status")
        assert "does not point here" in status.body_text
        # and "done" without a certificate goes back
        resp = await b.post("/step/tls/done")
        assert resp.status == 303 and resp.headers["Location"] == "/step/tls"


async def test_tls_own_proxy_writes_the_proxy_settings(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        await b.get("/step/tls")
        no = await b.post("/step/tls", {"mode": "proxy", "proxies": "", "web_port": "8444"})
        assert no.status == 400
        ok = await b.post(
            "/step/tls", {"mode": "proxy", "proxies": "172.18.0.0/16", "web_port": "8444"}
        )
        assert ok.status == 303
        with session_scope(factory) as s:
            assert state.get(s, "WEB_PORT") == "8444"
            assert state.get(s, "TRUSTED_PROXIES") == "172.18.0.0/16"
            assert state.get(s, "DIRECT_TLS") is None


async def test_account_password_policy_and_the_password_never_leaks(
    tmp_path: Path, factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        await b.get("/step/account")
        short = await b.post(
            "/step/account", {"local": "admin", "password": "short", "confirm": "short"}
        )
        assert short.status == 400 and "at least 12" in short.body_text
        other = await b.post(
            "/step/account", {"local": "admin", "password": PASSWORD, "confirm": PASSWORD + "x"}
        )
        assert other.status == 400 and PASSWORD not in other.body_text
        weird = await b.post(
            "/step/account", {"local": "a b@c", "password": PASSWORD, "confirm": PASSWORD}
        )
        assert weird.status == 400
        assert (
            await b.post(
                "/step/account",
                {
                    "local": "admin",
                    "password": PASSWORD,
                    "confirm": PASSWORD,
                    "display_name": "Ann",
                },
            )
        ).status == 303
        # a second try cannot add a second account
        again = await b.post(
            "/step/account", {"local": "two", "password": PASSWORD, "confirm": PASSWORD}
        )
        assert again.status == 400
        with session_scope(factory) as s:
            users = list(s.scalars(select(User)))
            assert [u.primary_address for u in users] == ["admin@example.com"]
            assert users[0].is_admin
            audit_text = " ".join(
                f"{a.action} {a.target} {a.detail} {a.actor}" for a in s.scalars(select(AdminAudit))
            )
        assert PASSWORD not in audit_text
        assert all(PASSWORD not in page for page in b.seen)
    assert all(PASSWORD not in r.getMessage() for r in caplog.records)


async def _account(b: Browser) -> None:
    await b.get("/step/account")
    resp = await b.post(
        "/step/account", {"local": "admin", "password": PASSWORD, "confirm": PASSWORD}
    )
    assert resp.status == 303


async def test_two_step_needs_a_right_code_then_shows_recovery_codes_once(
    tmp_path: Path, factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with running(tmp_path, factory) as b:
        await _through_domain(b)
        await _account(b)
        page = await b.get("/step/twostep")
        assert (
            page.status == 200 and "<svg" in page.body_text and "two-step-secret" in page.body_text
        )
        session = next(iter(b.ctx.sessions._by_hash.values()))
        secret = session.data["totp_secret"]
        wrong = await b.post("/step/twostep", {"code": "000000"})
        assert wrong.status == 400 and "not right" in wrong.body_text
        with session_scope(factory) as s:
            assert s.scalar(select(WebTotp)) is None
        code = totp.code_for_step(secret, totp.step_at(datetime.now(UTC)))
        done = await b.post("/step/twostep", {"code": code})
        assert done.status == 303
        shown = await b.get("/step/twostep")
        assert len(re.findall(r"<li>[A-Z2-7]{4}(?:-[A-Z2-7]{4}){3}</li>", shown.body_text)) == 10
        # not yet "done" until the codes are acknowledged
        with session_scope(factory) as s:
            assert "twostep" not in state.done_steps(s)
        assert (await b.post("/step/twostep/ack", {})).status == 303
        assert (await b.post("/step/twostep/ack", {"saved": "1"})).status == 303
        with session_scope(factory) as s:
            assert "twostep" in state.done_steps(s)
        again = await b.get("/step/twostep")  # the codes are gone for good
        assert not re.search(r"[A-Z2-7]{4}-[A-Z2-7]{4}-", again.body_text)
    assert all(secret not in r.getMessage() for r in caplog.records)


async def test_components_without_the_helper_show_the_commands(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await b.sign_in()
        page = await b.get("/step/components")
        assert page.status == 200
        assert "helper service is not running" in page.body_text
        assert "run_rspamd_docker.sh" in page.body_text
        resp = await b.post("/step/components/rspamd", {})
        assert resp.status == 200
        assert resp.status == 200 and "helper service" in resp.body_text
        assert (await b.post("/step/components/nonsense", {})).status in (404, 405)
        assert (await b.post("/step/components")).status == 303


@pytest.fixture
def _in_a_container() -> Iterator[None]:
    deployment.configure(Config(deployment="docker"))
    yield
    deployment.configure(Config())


@pytest.mark.usefixtures("_in_a_container")
async def test_components_in_a_container_say_what_to_do_on_its_host(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    """The page said that health checks were not needed there and alerts not to be had. compose.yaml
    has a profile for the one, and the file for the other."""
    async with running(tmp_path, factory) as b:
        await b.sign_in()
        page = (await b.get("/step/components")).body_text
    shown = {
        fold.xpath("string(summary)").strip(): fold.xpath("string(pre)").splitlines()
        for fold in lxml_html.fromstring(page).xpath("//details[@class='setup-fold']")
    }
    assert shown["Health checks"] == ["docker compose --profile monitor up -d"]
    assert shown["Spam filter (rspamd)"] == ["docker compose --profile rspamd up -d"]
    assert shown["Backups"] == ["docker compose --profile backup up -d"]
    make, enter, start = shown["Alerts"]
    assert make == "mkdir -p -m 700 secrets"
    line = r"printf '\\nPYX_NTFY_URL=https://\S+\\n' >> secrets/monitor.env"
    assert re.fullmatch(line, enter)
    assert start == "docker compose up -d"  # (a restart would keep the old environment)
    compose = (Path(__file__).parents[2] / "compose.yaml").read_text(encoding="utf-8")
    assert "profiles: [monitor]" in compose and "- path: ./secrets/monitor.env" in compose
    text = " ".join(lxml_html.fromstring(page).text_content().split())
    assert "When you have finished the setup" in text and "docs/install-docker.md" in text
    for untrue in ("Not available", "Not needed", "not installed", "not running", "later in Admin"):
        assert untrue not in text, untrue


async def test_components_with_a_helper_store_the_rspamd_secret_and_show_the_backup_key_once(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    from pyexchangeserver.adminops.helperclient import ComponentResult, HelperClient, ServerStatus

    class Helper(HelperClient):
        def __init__(self) -> None:
            super().__init__("/nonexistent")

        async def status(self) -> ServerStatus:
            return ServerStatus(True, {}, {}, {}, None, (), {}, {}, None)

        async def rspamd_enable(self) -> ComponentResult:
            return ComponentResult("rspamd is up", secret="rspamd-pass-123")

        async def backup_configure(self, **_kw: object) -> ComponentResult:
            return ComponentResult("saved", secret="ssec-key-abc")

        async def backup_enable(self) -> ComponentResult:
            return ComponentResult("backups on")

    async with running(tmp_path, factory) as b:
        b.ctx.helper = Helper
        await b.sign_in()
        await b.get("/step/components")
        resp = await b.post("/step/components/rspamd", {})
        assert "rspamd is up" in resp.body_text and "rspamd-pass-123" not in resp.body_text
        with session_scope(factory) as s:
            assert state.get(s, "RSPAMD_PASSWORD") == "rspamd-pass-123"
            assert state.get(s, "RSPAMD_URL") == "http://127.0.0.1:11333"
        resp = await b.post(
            "/step/components/backup",
            {
                "endpoint": "https://s3.example",
                "bucket": "b",
                "access_key_id": "k",
                "secret_access_key": "s",
            },
        )
        assert "ssec-key-abc" in resp.body_text
        later = await b.get("/step/components")
        assert "ssec-key-abc" not in later.body_text


async def test_finish_needs_every_required_step(
    tmp_path: Path, factory: sessionmaker[Session]
) -> None:
    async with running(tmp_path, factory) as b:
        await b.sign_in()
        await b.get("/step/finish")
        resp = await b.post("/finish")
        assert resp.status == 303 and resp.headers["Location"] == "/step/finish"
        assert not b.ctx.finished and not b.ctx.stop.is_set()
        with session_scope(factory) as s:
            assert not state.is_complete(s)


async def test_the_whole_wizard_then_finish_leaves_a_server_that_starts_normally(
    tmp_path: Path, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    resolver = FakeResolver()
    async with running(tmp_path, factory, resolver=resolver) as b:
        await _through_domain(b)
        assert (await b.post("/step/dns")).status == 303
        await b.post("/step/tls", {"mode": "letsencrypt"})
        await b.ctx.tls_task["task"]
        assert (await b.post("/step/tls/done")).status == 303
        await _account(b)
        await b.get("/step/twostep")
        secret = next(iter(b.ctx.sessions._by_hash.values())).data["totp_secret"]
        code = totp.code_for_step(secret, totp.step_at(datetime.now(UTC)))
        await b.post("/step/twostep", {"code": code})
        await b.get("/step/twostep")
        await b.post("/step/twostep/ack", {"saved": "1"})
        await b.post("/step/components")
        root = await b.get("/")
        assert root.headers["Location"] == "/step/finish"
        summary = await b.get("/step/finish")
        assert "admin@example.com" in summary.body_text
        done = await b.post("/finish")
        assert done.status == 200
        assert "https://webmail.example.com/admin" in done.body_text
        await asyncio.wait_for(b.ctx.stop.wait(), 2)  # the process would now exit with status 0
        assert (await b.get("/step/finish")).status == 404
        with session_scope(factory) as s:
            assert state.is_complete(s) and state.get(s, state.TOKEN) is None
        assert state.setup_wanted(make_config(tmp_path, factory), factory) is False
    # the next start: the overlay builds a config that may start (direct mode, https origin)
    config = config_from_database(Config(database_url=str(factory.kw["bind"].url)))
    assert config.direct_tls and config.direct_web_host == "webmail.example.com"
    assert config.web_origin == "https://webmail.example.com"
    assert config.web_startup_errors() == ()
    assert config.helo_name == "mail.example.com" and config.dkim_domain == "example.com"
