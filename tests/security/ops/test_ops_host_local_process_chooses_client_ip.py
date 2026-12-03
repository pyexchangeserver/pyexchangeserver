"""The trusted-proxy range also trusts the host's own Docker bridge address.

Attacker: a local process on the box (model 5), or any container later attached to the default
Docker bridge. ``PYEXCHANGE_TRUSTED_PROXIES=172.17.0.0/16`` (journal: "client IPs derived behind
trusted proxies 172.17.0.0/16") is meant to name the BunkerWeb container, 172.17.0.2. EAS, EWS,
Autodiscover (8443) and the web client (8444) listen on 172.17.0.1, which is the host's own
``docker0`` address and sits inside that /16. A process on the host that connects to
172.17.0.1:8443 arrives with source address 172.17.0.1 (``ip route get 172.17.0.1`` on the box:
``local 172.17.0.1 dev lo src 172.17.0.1``), so ``httpguard.client_ip`` believes the ``X-Real-IP``
(or ``X-Forwarded-For``) header that process sends: it picks its own client address for every
request.

What that buys it: the per-address failure limiter (``AuthRateLimiter``, shared by SMTP, EAS, EWS,
Autodiscover and the web sign-in) counts failures per derived address, so a new forged address per
password guess means no address ever reaches the threshold, and the ``ip=`` field of the access
log is forged too.

Secure behaviour asserted here (the requests are built with the production addresses; the TCP
peer, the listener's own address and the headers are what a real request carries):

* a request whose TCP peer is the listener's own address is attributed to that address, whatever
  ``X-Real-IP`` / ``X-Forwarded-For`` say, so rotating the forged address cannot evade the limiter;
* a request from the real proxy (172.17.0.2, a different address than the listener's) still has
  its ``X-Real-IP`` honoured (regression guard, passes today).

More of the same rule, failing without the fix: it holds for IPv6, a link-local address and an IPv4
peer of a dual-stack listener (``::ffff:a.b.c.d``), each connection is judged against the address
it arrived at, ``limiter_key`` (what the one-at-a-time turn of the limiter waits on) and the access
record of both sign-in paths follow the real address too, and a host process cannot get its forged
header back by hanging up: aiohttp runs the handler on without a transport, so the local address is
read from what the protocol keeps (the transport only where it keeps nothing).

Controls, passing with and without the fix (they pin what must NOT change): any other address of
the trusted range is still a proxy and the limiter counts what it forwards against the client; a
loopback proxy is believed although peer and listener are one address; a transport that cannot say
which address was connected to leaves a trusted peer believed (the mocked requests of the suite);
and a premise test, on a real server, of the hang-up behaviour of aiohttp that the fix relies on.

Note for the fix: ``tests/server/test_http_auth_limit.py`` and the other trusted-proxy tests use a
loopback peer that IS the listener's address and expect the header to be believed, so a fix that
distrusts "peer == own address" must leave loopback alone (as ``SmtpGuard.is_exempt`` does for its
own-address rule), or those tests change.
"""

from __future__ import annotations

import asyncio
import socket
from contextlib import suppress
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from pyexchangeserver.accesslog import AccessRecord
from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.eas.auth import AuthError
from pyexchangeserver.httpguard import HttpAuthGuard, parse_trusted_proxies

#: ``PYEXCHANGE_TRUSTED_PROXIES`` on the box.
TRUSTED = parse_trusted_proxies(("172.17.0.0/16",))
#: ``docker0``: where 8443 / 8444 listen, and the source of any host process connecting there.
LISTENER = "172.17.0.1"
#: The BunkerWeb container, the one peer that is meant to be believed.
BUNKERWEB = "172.17.0.2"
REAL_CLIENT = "203.0.113.9"
FORGED = "198.51.100.77"


def _sock(address: str, port: int) -> tuple[str, int] | tuple[str, int, int, int]:
    """A socket address as ``getpeername`` / ``getsockname`` return it (IPv6: four fields)."""
    return (address, port, 0, 0) if ":" in address else (address, port)


def _request(peer: str, headers: dict[str, str], listener: str | None = LISTENER) -> web.Request:
    """A request as aiohttp sees it on the production listener: TCP peer ``peer``, arriving at
    ``listener``:8443 (``None``: a transport that does not report its local address)."""
    extra: dict[str, object] = {"peername": _sock(peer, 40000)}
    if listener is not None:
        extra["sockname"] = _sock(listener, 8443)
    transport = mock.Mock()
    transport.get_extra_info.side_effect = lambda name, default=None: extra.get(name, default)
    return make_mocked_request(
        "POST", "/Microsoft-Server-ActiveSync", headers=headers, transport=transport
    )


def _basic(user: str, password: str) -> str:
    import base64

    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest.mark.parametrize("header", ["X-Real-IP", "X-Forwarded-For"])
def test_ops7_a_request_from_the_listeners_own_address_cannot_choose_its_client_ip(
    header: str,
) -> None:
    guard = HttpAuthGuard(AuthRateLimiter(), TRUSTED)
    derived = {
        guard.client_address(_request(LISTENER, {header: f"198.51.100.{n}"})) for n in range(1, 9)
    }
    assert derived == {LISTENER}, (
        f"a process on the host (TCP peer {LISTENER}, the listener's own address) sent 8 requests "
        f"with a different {header} each and was attributed to {sorted(map(str, derived))}: it "
        f"chooses its own client address"
    )


def test_ops7_password_guessing_from_the_host_trips_the_failure_limiter() -> None:
    """The same host process guessing passwords with a fresh forged address per guess: after the
    limiter's threshold of distinct wrong credentials its real address is blocked."""
    limiter = AuthRateLimiter(clock=lambda: 1000.0)
    guard = HttpAuthGuard(limiter, TRUSTED)
    for guess in range(20):
        request = _request(LISTENER, {"X-Real-IP": f"198.51.100.{guess + 1}"})
        header = _basic("alice@example.com", f"wrong-{guess}")
        with suppress(AuthError), guard.attempt(request, AccessRecord(proto="eas"), header):
            raise AuthError("wrong password")
    assert limiter.blocked_for(LISTENER) > 0, (
        "20 distinct wrong passwords from one host process, each sent with a different forged "
        f"X-Real-IP, never blocked its real address {LISTENER}: the limiter counted one failure "
        "for each forged address instead"
    )


def test_ops7_guard_the_real_proxy_still_reports_the_client_it_saw() -> None:
    """Regression guard (passes today): BunkerWeb (172.17.0.2) connecting to the listener on
    172.17.0.1 is believed, so the limiter still keys on the real client."""
    guard = HttpAuthGuard(AuthRateLimiter(), TRUSTED)
    assert guard.client_address(_request(BUNKERWEB, {"X-Real-IP": REAL_CLIENT})) == REAL_CLIENT
    forwarded = {"X-Forwarded-For": f"{FORGED}, {REAL_CLIENT}"}
    assert guard.client_address(_request(BUNKERWEB, forwarded)) == REAL_CLIENT


# -- the same rule where the cases above do not look (these fail without the fix) --------------


@pytest.mark.parametrize(
    ("trusted", "own", "proxy", "client"),
    [
        ("172.17.0.0/16", "172.17.0.1", "172.17.0.2", "203.0.113.9"),
        ("fd5c:b4e7:6e7::/64", "fd5c:b4e7:6e7::1", "fd5c:b4e7:6e7::2", "2001:db8::5"),
        ("fe80::/10", "fe80::1%eth0", "fe80::2%eth0", "2001:db8::5"),
    ],
    ids=["ipv4", "ipv6", "link-local"],
)
def test_ops7_the_rule_holds_in_each_address_family(
    trusted: str, own: str, proxy: str, client: str
) -> None:
    """The listener's own address is no proxy and a neighbour in the same range is, whichever the
    family (``fd5c:b4e7:6e7::/64`` is the box's IPv6 network for BunkerWeb)."""
    guard = HttpAuthGuard(AuthRateLimiter(), parse_trusted_proxies((trusted,)))
    forged = guard.client_address(_request(own, {"X-Real-IP": FORGED}, listener=own))
    assert forged == own.split("%")[0]
    assert guard.client_address(_request(proxy, {"X-Real-IP": client}, listener=own)) == client


def test_ops7_an_ipv4_peer_of_a_dual_stack_listener_is_recognised_in_its_mapped_form() -> None:
    """A listener bound to ``::`` reports an IPv4 peer, and the IPv4 address it was reached at, as
    ``::ffff:a.b.c.d``: the same address as the plain form, for the host process and the proxy."""
    guard = HttpAuthGuard(AuthRateLimiter(), TRUSTED)
    mapped = f"::ffff:{LISTENER}"
    host = _request(mapped, {"X-Real-IP": FORGED}, listener=mapped)
    assert guard.client_address(host) == LISTENER
    proxy = _request(f"::ffff:{BUNKERWEB}", {"X-Real-IP": REAL_CLIENT}, listener=mapped)
    assert guard.client_address(proxy) == REAL_CLIENT


def test_ops7_each_connection_is_judged_against_the_address_it_arrived_at() -> None:
    """The server may listen on more than one address (``PYEXCHANGE_HTTP_HOST`` takes several): a
    host process is the listener's own address on whichever it uses, and a proxy is no one's."""
    guard = HttpAuthGuard(AuthRateLimiter(), parse_trusted_proxies(("172.17.0.0/16", "10.0.0.0/8")))
    for own in ("172.17.0.1", "10.0.0.5", "172.17.0.1"):  # the first again: nothing is remembered
        assert guard.client_address(_request(own, {"X-Real-IP": FORGED}, listener=own)) == own
    for proxy, own in (
        ("172.17.0.2", "172.17.0.1"),
        ("10.0.0.9", "10.0.0.5"),
        ("10.0.0.9", LISTENER),
    ):
        request = _request(proxy, {"X-Real-IP": REAL_CLIENT}, listener=own)
        assert guard.client_address(request) == REAL_CLIENT


def test_ops7_the_limiter_key_from_the_host_does_not_follow_the_forged_address() -> None:
    """``limiter_key`` is what the one-at-a-time turn per key and the web sign-in queue
    wait on: from the host it must be one key, or a forged address per guess would also be a queue
    of its own."""
    limiter = AuthRateLimiter()
    guard = HttpAuthGuard(limiter, TRUSTED)
    keys = {
        guard.limiter_key(_request(LISTENER, {"X-Real-IP": f"198.51.100.{n}"})) for n in range(1, 9)
    }
    assert keys == {limiter.key_for(LISTENER)}


def test_ops7_the_access_record_names_the_hosts_own_address_on_both_sign_in_paths() -> None:
    """The ``ip=`` field of the access log, set by ``attempt`` (EAS, EWS, Autodiscover) and by
    ``attempt_credentials`` (the web sign-in form), is the real address too."""
    guard = HttpAuthGuard(AuthRateLimiter(), TRUSTED)
    request = _request(LISTENER, {"X-Real-IP": FORGED})
    record = AccessRecord(proto="eas")
    with guard.attempt(request, record, _basic("alice@example.com", "right")):
        pass
    assert record.ip == LISTENER
    record = AccessRecord(proto="WEB")
    with guard.attempt_credentials(
        request, record, "alice@example.com", "right", record_success=True
    ):
        pass
    assert record.ip == LISTENER


def test_ops7_a_host_process_that_hangs_up_still_cannot_choose_its_client_ip() -> None:
    """aiohttp runs the handler on after the client has hung up, and the request's transport is
    then ``None`` (``connection_lost`` clears it): a credential check that waits its turn
    (``HttpAuthGuard.turn``) reaches ``attempt`` after that. The verdict must not hang on the live
    transport, or sending the request and hanging up would bring the forged header back."""
    guard = HttpAuthGuard(AuthRateLimiter(), TRUSTED)
    request = _request(LISTENER, {"X-Real-IP": FORGED})
    request.protocol.transport = None  # what ``connection_lost`` does
    assert request.transport is None
    assert guard.client_address(request) == LISTENER


def test_ops7_the_transport_answers_when_the_protocol_keeps_no_local_address() -> None:
    """An aiohttp whose protocol keeps no ``sockname`` of its own is asked through the transport."""
    guard = HttpAuthGuard(AuthRateLimiter(), TRUSTED)
    request = _request(LISTENER, {"X-Real-IP": FORGED})
    with mock.patch.object(
        type(request.protocol), "sockname", new_callable=mock.PropertyMock, return_value=None
    ):
        assert guard.client_address(request) == LISTENER


# -- controls: what the fix must leave alone (these pass without it) ---------------------------


@pytest.mark.parametrize("proxy", ["172.17.0.2", "172.17.0.9", "172.17.255.254"])
def test_ops7_guard_any_other_address_of_the_range_is_still_a_proxy(proxy: str) -> None:
    """BunkerWeb's address changes when its container is recreated (hence the /16, not one
    address): whatever it becomes, it is not the listener's own, and the client it names counts."""
    guard = HttpAuthGuard(AuthRateLimiter(), TRUSTED)
    request = _request(proxy, {"X-Real-IP": REAL_CLIENT})
    assert guard.client_address(request) == REAL_CLIENT
    assert guard.limiter_key(request) == REAL_CLIENT


def test_ops7_guard_failures_forwarded_by_the_proxy_are_counted_against_the_client() -> None:
    """The limiter still works behind BunkerWeb: 20 distinct wrong passwords it forwards for one
    client block that client's address, and neither the proxy's nor the listener's own."""
    limiter = AuthRateLimiter(clock=lambda: 1000.0)
    guard = HttpAuthGuard(limiter, TRUSTED)
    for guess in range(20):
        request = _request(BUNKERWEB, {"X-Real-IP": REAL_CLIENT})
        header = _basic("alice@example.com", f"wrong-{guess}")
        with suppress(AuthError), guard.attempt(request, AccessRecord(proto="eas"), header):
            raise AuthError("wrong password")
    assert limiter.blocked_for(REAL_CLIENT) > 0
    assert limiter.blocked_for(BUNKERWEB) == 0
    assert limiter.blocked_for(LISTENER) == 0


@pytest.mark.parametrize(
    ("trusted", "address"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("127.0.0.0/8", "127.0.0.1"),
        ("::1", "::1"),
        ("127.0.0.1", "::ffff:127.0.0.1"),
    ],
)
def test_ops7_guard_a_loopback_proxy_is_believed_though_it_is_the_listeners_own_address(
    trusted: str, address: str
) -> None:
    """Loopback stays exempt, as in ``SmtpGuard.is_exempt``: a proxy on the same host reaches the
    listener over it, and the loopback-proxy tests of the suite
    (``tests/server/test_http_auth_limit.py``
    and the web sign-in ones) depend on it."""
    guard = HttpAuthGuard(AuthRateLimiter(), parse_trusted_proxies((trusted,)))
    request = _request(address, {"X-Real-IP": REAL_CLIENT}, listener=address)
    assert guard.client_address(request) == REAL_CLIENT


def test_ops7_guard_a_transport_that_reports_no_local_address_changes_nothing() -> None:
    """With no local address to compare (a test double, as in the mocked requests of the suite;
    a TCP connection always has one) a trusted peer is believed as before: the rule withdraws
    trust only on a match it can see."""
    guard = HttpAuthGuard(AuthRateLimiter(), TRUSTED)
    request = _request(LISTENER, {"X-Real-IP": REAL_CLIENT}, listener=None)
    assert guard.client_address(request) == REAL_CLIENT


async def test_ops7_premise_aiohttp_keeps_the_local_address_after_the_client_hangs_up() -> None:
    """What the two hang-up cases above assume, on a real server set up as ``web.run_app`` does
    (``TestServer`` cancels handlers on a hang-up, the listeners do not): the handler finds the
    transport gone once the client has closed, and the peer and the local address still there."""
    started, finished = asyncio.Event(), asyncio.Event()
    seen: dict[str, object] = {}

    async def handler(request: web.Request) -> web.Response:
        started.set()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        while request.transport is not None and loop.time() < deadline:
            await asyncio.sleep(0.01)
        seen.update(
            transport=request.transport, remote=request.remote, sockname=request.protocol.sockname
        )
        finished.set()
        return web.Response()

    app = web.Application()
    app.router.add_post("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        host, port = runner.addresses[0][:2]
        client = socket.create_connection((host, port))
        try:
            client.sendall(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 0\r\n\r\n")
            await asyncio.wait_for(started.wait(), 10)
        finally:
            client.close()
        await asyncio.wait_for(finished.wait(), 15)
    finally:
        await runner.cleanup()
    assert seen["transport"] is None
    assert seen["remote"] == "127.0.0.1"
    sockname = seen["sockname"]
    assert isinstance(sockname, tuple) and sockname[0] == "127.0.0.1"
