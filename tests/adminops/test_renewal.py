"""Let's Encrypt certificates are renewed in direct mode, by a daily task that shares the
port-80 responder, is picked up by the CertWatcher, logs a failure and writes it where the monitor
reads it. Against the fake ACME server."""

from __future__ import annotations

import asyncio
import logging
import ssl
import stat
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from pyexchangeserver.adminops.acme import (
    AcmeClient,
    CertStore,
    ChallengeResponder,
    leaf_info,
    renew_if_due,
)
from pyexchangeserver.certrenewal import (
    STATUS_FILE,
    CertRenewal,
    read_status,
    renewal_for,
    wanted_names,
)
from pyexchangeserver.config import Config
from pyexchangeserver.direct import serve_direct
from pyexchangeserver.tlsreload import CertWatcher

from .fake_acme import FakeAcme, in_the_second_certificate

NAMES = ["mail.example.com", "webmail.example.com", "autodiscover.example.com"]


async def _no_sleep(_seconds: float) -> None:
    return None


@dataclass
class Rig:
    acme: FakeAcme
    responder: ChallengeResponder
    directory: str
    store: CertStore

    def renewal(self, watcher: CertWatcher | None = None) -> CertRenewal:
        return CertRenewal(
            self.store,
            self.responder,
            directory_url=self.directory,
            sleep=_no_sleep,
            watcher=watcher,
        )


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    responder = ChallengeResponder()
    port80 = web.Application()
    port80.router.add_get("/.well-known/acme-challenge/{token}", responder.aiohttp_handler)
    challenge_server = TestServer(port80)
    await challenge_server.start_server()
    acme = FakeAcme(str(challenge_server.make_url("")).rstrip("/"))
    acme_server = TestServer(acme.app())
    await acme_server.start_server()
    acme.base = str(acme_server.make_url("")).rstrip("/")
    try:
        yield Rig(acme, responder, acme.base + "/directory", CertStore(tmp_path / "tls"))
    finally:
        await acme_server.close()
        await challenge_server.close()


async def _first_certificate(rig: Rig, days: int) -> bytes:
    """The certificate the wizard made, valid for ``days`` more days."""
    rig.acme.cert_days = days
    client = AcmeClient(rig.responder, directory_url=rig.directory, sleep=_no_sleep)
    issued = await client.obtain_certificate(NAMES)
    rig.store.save(issued)
    return issued.chain_pem


async def test_a_certificate_with_time_left_is_left_alone(rig: Rig) -> None:
    await _first_certificate(rig, 90)
    orders = len(rig.acme.orders)
    assert await rig.renewal().run_once() == "not due"
    assert len(rig.acme.orders) == orders
    status = read_status(rig.store.directory)
    assert status is not None and status["ok"] is True and status["outcome"] == "not due"


async def test_a_certificate_with_29_days_left_is_renewed_for_the_same_names(rig: Rig) -> None:
    old = await _first_certificate(rig, 20)
    rig.acme.cert_days = 90
    assert await rig.renewal().run_once() == "renewed"
    new = rig.store.current_chain()
    assert new is not None and new != old
    assert leaf_info(new)[1] == frozenset(NAMES)
    assert stat.S_IMODE(rig.store.key_path.stat().st_mode) == 0o600
    status = read_status(rig.store.directory)
    assert status is not None and status["outcome"] == "renewed" and status["failures"] == 0
    assert status["last_success_at"]


async def test_a_pair_that_cannot_be_loaded_is_renewed_however_long_it_would_last(
    rig: Rig,
) -> None:
    """The first certificate of the stored chain is good for 90 days, the chain is cut behind it:
    the running server went on with the old one until that ran out, and could not start again."""
    chain = await _first_certificate(rig, 90)
    rig.store.chain_path.write_bytes(chain[: in_the_second_certificate(chain)])
    assert await rig.renewal().run_once() == "renewed"
    assert rig.store.usable() and rig.store.current_chain() != chain


@pytest.mark.parametrize(
    "left", [b"", b"-----BEGIN CERTIFICATE-----\nMIIB", None], ids=["empty", "cut", "gone"]
)
async def test_a_file_that_names_no_host_any_more_is_replaced_for_the_names_it_had(
    rig: Rig, left: bytes | None
) -> None:
    """Without its first certificate the file says neither for whom it was nor until when. It was
    passed over as if none was wanted, and the next start of the server failed."""
    await _first_certificate(rig, 90)
    renewal = rig.renewal()
    assert await renewal.run_once() == "not due"
    if left is None:
        rig.store.chain_path.unlink()
    else:
        rig.store.chain_path.write_bytes(left)
    assert await renewal.run_once() == "renewed"
    chain = rig.store.current_chain()
    assert chain is not None and leaf_info(chain)[1] == frozenset(NAMES)
    assert rig.store.usable()


async def test_the_names_are_known_from_the_start(rig: Rig) -> None:
    """The file is lost in the minutes before the first check."""
    await _first_certificate(rig, 90)
    renewal = rig.renewal()
    sleeps = 0

    async def meanwhile(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps > 1:
            raise asyncio.CancelledError
        rig.store.chain_path.unlink()

    renewal._sleep = meanwhile
    with pytest.raises(asyncio.CancelledError):
        await renewal.run()
    assert rig.store.usable()


async def test_a_damaged_pair_that_cannot_be_replaced_is_told_to_the_monitor(rig: Rig) -> None:
    """The running server goes on with the certificate it has loaded. The next start would fail,
    and with 90 days left on that certificate the monitor was content."""
    chain = await _first_certificate(rig, 90)
    rig.acme.fail_challenge = "port 80 is closed"
    rig.store.chain_path.write_bytes(chain[: in_the_second_certificate(chain)])
    assert await rig.renewal().run_once() == "failed"
    status = read_status(rig.store.directory)
    assert status is not None and status["ok"] is False and status["damaged"] is True
    rig.store.chain_path.write_bytes(chain)
    assert await rig.renewal().run_once() == "not due"
    status = read_status(rig.store.directory)
    assert status is not None and status["ok"] is True and status["damaged"] is False


async def test_a_download_that_went_wrong_is_a_failed_renewal(rig: Rig) -> None:
    """It is tried again after hours, and the monitor reads of it, while weeks are left."""
    old = await _first_certificate(rig, 20)
    rig.acme.damage = lambda chain: chain[: in_the_second_certificate(chain)]
    assert await rig.renewal().run_once() == "failed"
    assert rig.store.current_chain() == old and rig.store.usable()
    status = read_status(rig.store.directory)
    assert status is not None and status["ok"] is False and "damaged" in status["error"]
    assert status["damaged"] is False, "(what is stored is the old one, which is good)"


async def test_a_certificate_file_that_cannot_be_read_does_not_end_the_task(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A wrong owner for a minute, a read error of the disk: the task ended without a word, and
    nothing was renewed until the next restart of the server."""
    await _first_certificate(rig, 90)
    renewal = rig.renewal()

    def refused() -> bytes | None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(rig.store, "current_chain", refused)
    monkeypatch.setattr(rig.store, "usable", refused)
    with caplog.at_level(logging.ERROR, logger="pyexchangeserver.certrenewal"):
        assert await renewal.run_once() == "failed"
    assert "the stored certificate cannot be read: PermissionError" in caplog.text
    status = read_status(rig.store.directory)
    assert status is not None and status["ok"] is False and status["failures"] == 1
    assert status["damaged"] is True
    monkeypatch.undo()
    assert await renewal.run_once() == "not due"
    status = read_status(rig.store.directory)
    assert status is not None and status["damaged"] is False


async def test_the_renewal_uses_the_responder_it_was_given(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The port-80 listener answers from one responder; the renewal must add to that one."""
    await _first_certificate(rig, 20)
    seen: list[str] = []
    real_add = rig.responder.add

    def spy(token: str, key_authorization: str) -> None:
        seen.append(token)
        real_add(token, key_authorization)

    monkeypatch.setattr(rig.responder, "add", spy)
    assert await rig.renewal().run_once() == "renewed"
    assert seen, "the challenge was not put on the shared responder"


async def test_the_cert_watcher_loads_the_renewed_certificate_at_once(
    rig: Rig, tmp_path: Path
) -> None:
    await _first_certificate(rig, 20)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(rig.store.chain_path, rig.store.key_path)
    watcher = CertWatcher(ctx, rig.store.chain_path, rig.store.key_path, 3600)
    assert await watcher.check_once() is False  # nothing changed yet
    rig.acme.cert_days = 90
    assert await rig.renewal(watcher=watcher).run_once() == "renewed"
    assert await watcher.check_once() is False  # the renewal already made it load
    assert watcher._loaded == watcher._safe_signature()


async def test_a_failure_is_logged_recorded_and_counted(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    old = await _first_certificate(rig, 20)
    rig.acme.fail_challenge = "the box cannot be reached\nfrom outside"
    renewal = rig.renewal()
    with caplog.at_level(logging.ERROR, logger="pyexchangeserver.certrenewal"):
        assert await renewal.run_once() == "failed"
        assert await renewal.run_once() == "failed"
    assert "certificate renewal failed" in caplog.text
    assert rig.store.current_chain() == old  # the certificate in use is untouched
    status = read_status(rig.store.directory)
    assert status is not None and status["ok"] is False and status["failures"] == 2
    assert "\n" not in status["error"] and status["error"]
    assert status["last_success_at"] == ""
    # and it recovers
    rig.acme.fail_challenge = None
    rig.acme.cert_days = 90
    assert await renewal.run_once() == "renewed"
    status = read_status(rig.store.directory)
    assert status is not None and status["ok"] is True and status["failures"] == 0


@pytest.mark.parametrize("found", [b"no certificate", b"", None], ids=["broken", "empty", "none"])
async def test_a_certificate_whose_names_nobody_knows_is_a_recorded_failure(
    rig: Rig, found: bytes | None, caplog: pytest.LogCaptureFixture
) -> None:
    """There is nothing to order one for. The log says so, and the monitor reads of it."""
    if found is not None:
        rig.store.directory.mkdir(parents=True)
        rig.store.chain_path.write_bytes(found)
    with caplog.at_level(logging.ERROR, logger="pyexchangeserver.certrenewal"):
        assert await rig.renewal().run_once() == "failed"
    assert "the stored certificate cannot be read" in caplog.text
    assert len(rig.acme.orders) == 0
    status = read_status(rig.store.directory)
    assert status is not None and status["ok"] is False


async def test_the_loop_checks_after_a_delay_daily_and_sooner_after_a_failure(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _first_certificate(rig, 90)
    sleeps: list[float] = []
    outcomes = iter(["failed", "not due", "not due"])
    renewal = CertRenewal(
        rig.store,
        rig.responder,
        directory_url=rig.directory,
        first_delay=11.0,
        interval=86400.0,
        retry=21600.0,
    )

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 4:
            raise asyncio.CancelledError

    async def fake_once() -> str:
        return next(outcomes)

    monkeypatch.setattr(renewal, "_sleep", fake_sleep)
    monkeypatch.setattr(renewal, "run_once", fake_once)
    with pytest.raises(asyncio.CancelledError):
        await renewal.run()
    assert sleeps == [11.0, 21600.0, 86400.0, 86400.0]


async def test_serve_direct_runs_the_background_task_and_cancels_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ran = asyncio.Event()
    cancelled = asyncio.Event()

    async def job() -> None:
        ran.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async with _serving(tmp_path, job):
        await asyncio.wait_for(ran.wait(), 5)
    assert cancelled.is_set()
    assert "background task" not in caplog.text


async def test_a_background_task_that_ends_by_itself_is_said_in_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def job() -> None:
        raise RuntimeError("the disk went away")

    async with _serving(tmp_path, job):
        await asyncio.sleep(0.05)
        assert "a background task has ended" in caplog.text
        assert "the disk went away" in caplog.text


@asynccontextmanager
async def _serving(
    tmp_path: Path, job: Callable[[], Coroutine[Any, Any, None]]
) -> AsyncIterator[None]:
    """``serve_direct`` with one background job, stopped at the end."""
    from .test_direct_mode import _cert, _make_app, _ports

    https, http = _ports(2)
    stop, ready = asyncio.Event(), asyncio.Event()
    from pyexchangeserver.authlimit import AuthRateLimiter
    from pyexchangeserver.httpguard import HttpAuthGuard

    guard = HttpAuthGuard.from_config(Config(direct_tls=True), AuthRateLimiter())
    events: list[str] = []
    task = asyncio.create_task(
        serve_direct(
            _make_app("protocol", 100, events, guard),
            _make_app("web", 1000, events, guard),
            web_host="webmail.example.test",
            hosts=("127.0.0.1",),
            https_port=https,
            http_port=http,
            ssl_context=_cert(tmp_path),
            responder=ChallengeResponder(),
            shutdown_timeout=1.0,
            stop=stop,
            ready=ready,
            background=[job],
        )
    )
    await asyncio.wait_for(ready.wait(), 10)
    try:
        yield
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)


def test_the_task_is_made_for_the_wizards_certificate_only(tmp_path: Path) -> None:
    responder = ChallengeResponder()
    tls = tmp_path / "tls"
    wizard = Config(
        direct_tls=True,
        direct_web_host="webmail.example.com",
        tls_cert=tls / "fullchain.pem",
        tls_key=tls / "privkey.pem",
    )
    renewal = renewal_for(wizard, responder, None)
    assert renewal is not None and renewal.store.directory == tls and renewal.responder is responder
    # somebody else's certificate, or no direct mode: not ours to renew
    other = Config(
        direct_tls=True,
        direct_web_host="webmail.example.com",
        tls_cert=tmp_path / "le" / "live" / "cert.pem",
        tls_key=tmp_path / "le" / "live" / "key.pem",
    )
    assert renewal_for(other, responder, None) is None
    assert renewal_for(Config(), responder, None) is None
    proxy = Config(tls_cert=tls / "fullchain.pem", tls_key=tls / "privkey.pem")
    assert renewal_for(proxy, responder, None) is None


def test_main_wires_the_renewal_into_serve_direct() -> None:
    """The one call site: the task is handed to serve_direct as ``background``."""
    source = (Path(__file__).parents[2] / "src/pyexchangeserver/__main__.py").read_text(
        encoding="utf-8"
    )
    call = "config, responder, cert_watcher, domains=lambda: _mail_domain_names(factory)"
    assert "renewal_for(" in source and call in source
    assert "background=[renewal.run]" in source
    assert STATUS_FILE == "renewal.json"


# --------------------------------------------------------------------------------------------
# The certificate follows the mail domains: an autodiscover name for each
# --------------------------------------------------------------------------------------------

HERE = {"192.0.2.10", "2001:db8::10"}


def _dns(table: dict[str, set[str]]):
    async def resolve(host: str) -> set[str]:
        return set(table.get(host, set()))

    return resolve


def _with_domains(rig: Rig, domains: list[str], table: dict[str, set[str]]) -> CertRenewal:
    return CertRenewal(
        rig.store,
        rig.responder,
        directory_url=rig.directory,
        sleep=_no_sleep,
        domains=lambda: domains,
        resolve=_dns(table),
    )


OURS = {"mail.example.com": HERE, "webmail.example.com": HERE}


async def test_an_added_domain_whose_dns_leads_here_gets_its_autodiscover_name() -> None:
    names = await wanted_names(
        frozenset(NAMES),
        ["example.com", "example.net"],
        _dns({**OURS, "autodiscover.example.net": {"192.0.2.10"}}),
    )
    assert names == set(NAMES) | {"autodiscover.example.net"}


async def test_a_domain_whose_dns_leads_elsewhere_is_left_off_for_now() -> None:
    table = {**OURS, "autodiscover.example.net": {"198.51.100.7"}}
    names = await wanted_names(frozenset(NAMES), ["example.com", "example.net"], _dns(table))
    assert names == set(NAMES)


async def test_a_removed_domain_loses_its_name_and_a_failed_lookup_keeps_one() -> None:
    current = frozenset(NAMES) | {"autodiscover.example.net", "autodiscover.example.org"}
    # example.net is no longer a mail domain; example.org is, but its lookup fails right now
    names = await wanted_names(current, ["example.com", "example.org"], _dns({}))
    assert names == set(NAMES) | {"autodiscover.example.org"}


async def test_the_hosts_of_the_certificate_are_kept_whatever_the_domains_say() -> None:
    names = await wanted_names(frozenset(NAMES), [], _dns({}))
    assert names == {"mail.example.com", "webmail.example.com"}


async def test_a_domain_added_in_the_panel_is_on_the_certificate_long_before_expiry(
    rig: Rig,
) -> None:
    await _first_certificate(rig, 90)
    table = {**OURS, "autodiscover.example.net": {"2001:db8::10"}}
    renewal = _with_domains(rig, ["example.com", "example.net"], table)
    assert await renewal.run_once() == "renewed"
    chain = rig.store.current_chain()
    assert chain is not None
    assert leaf_info(chain)[1] == frozenset(NAMES) | {"autodiscover.example.net"}
    # nothing changed since: no new order
    orders = len(rig.acme.orders)
    assert await renewal.run_once() == "not due"
    assert len(rig.acme.orders) == orders


async def test_a_domain_without_its_records_yet_does_not_make_an_order(rig: Rig) -> None:
    await _first_certificate(rig, 90)
    orders = len(rig.acme.orders)
    renewal = _with_domains(rig, ["example.com", "example.net"], dict(OURS))
    assert await renewal.run_once() == "not due"
    assert len(rig.acme.orders) == orders


async def test_a_removed_domain_leaves_the_certificate(rig: Rig) -> None:
    rig.acme.cert_days = 90
    issued = await renew_if_due(
        rig.store,
        rig.responder,
        [*NAMES, "autodiscover.example.net"],
        directory_url=rig.directory,
    )
    assert issued is not None
    assert await _with_domains(rig, ["example.com"], dict(OURS)).run_once() == "renewed"
    chain = rig.store.current_chain()
    assert chain is not None and leaf_info(chain)[1] == frozenset(NAMES)


async def test_with_domains_the_loop_compares_the_names_every_quarter_hour(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []
    renewal = _with_domains(rig, ["example.com"], dict(OURS))

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise asyncio.CancelledError

    async def fake_once() -> str:
        return "not due"

    monkeypatch.setattr(renewal, "_sleep", fake_sleep)
    monkeypatch.setattr(renewal, "run_once", fake_once)
    with pytest.raises(asyncio.CancelledError):
        await renewal.run()
    assert sleeps[1:] == [900.0, 900.0]
