"""One ``proto=WEB`` access-log line per request: route pattern, never path values or query."""

from __future__ import annotations

import re
from collections.abc import Callable

from aiohttp import web

from pyexchangeserver.authlimit import AuthRateLimiter
from pyexchangeserver.config import Config
from pyexchangeserver.httpguard import HttpAuthGuard
from pyexchangeserver.web.core.static import static_url

from .harness import WebFactory

LINE = re.compile(
    r"^proto=WEB method=(?P<method>[A-Z]+) route=(?P<route>\S+) user=(?P<user>\S+) "
    r"(?:ip=(?P<ip>\S+) )?status=(?P<status>\d+) ms=(?P<ms>\d+) out=(?P<out>\d+)$"
)


async def item(request: web.Request) -> web.Response:
    return web.Response(text=f"item {request.match_info['id']}")


async def boom(_request: web.Request) -> web.Response:
    raise RuntimeError("x")


async def test_one_line_per_request_with_the_documented_shape(
    make_web: WebFactory, access_lines: Callable[[], list[str]]
) -> None:
    harness = await make_web()
    await harness.client.get("/")
    await harness.client.get("/mail?q=secret-search-term&page=3")
    await harness.client.get("/nope")
    lines = access_lines()
    assert len(lines) == 3
    matches = [LINE.match(line) for line in lines]
    assert all(matches), lines
    parsed = [m.groupdict() for m in matches if m]
    assert [(p["method"], p["route"], p["status"], p["user"]) for p in parsed] == [
        ("GET", "/", "200", "alice@example.invalid"),
        ("GET", "/mail", "200", "alice@example.invalid"),
        ("GET", "-", "404", "alice@example.invalid"),
    ]
    assert all(p["ip"] is None for p in parsed)  # no trusted proxy: no ip= field
    assert int(parsed[0]["out"]) > 0


async def test_the_route_pattern_is_logged_never_the_path_values_or_query(
    make_web: WebFactory, access_lines: Callable[[], list[str]]
) -> None:
    harness = await make_web(routes=[("GET", "/probe/{id}/body", item)])
    await harness.client.get("/probe/12345/body?token=hunter2&q=secret-term")
    await harness.client.get("/this/path/is/typed/by/an/attacker?x=1")
    first, second = access_lines()
    assert "route=/probe/{id}/body " in first
    for line in (first, second):
        for leaked in ("12345", "hunter2", "secret-term", "token", "attacker", "typed", "x=1", "?"):
            assert leaked not in line, (leaked, line)
    assert "route=- " in second  # no route matched: nothing of the path


async def test_static_requests_show_the_pattern_not_the_digest(
    make_web: WebFactory, access_lines: Callable[[], list[str]]
) -> None:
    harness = await make_web()
    url = static_url("css/tokens.css")
    await harness.client.get(url)
    (line,) = access_lines()
    assert "route=/static/{digest}/{path} " in line
    assert url.split("/")[2] not in line and "tokens" not in line


async def test_a_failing_handler_still_logs_its_line(
    make_web: WebFactory, access_lines: Callable[[], list[str]]
) -> None:
    harness = await make_web(routes=[("GET", "/boom", boom)])
    response = await harness.client.get("/boom")
    assert response.status == 500
    (line,) = access_lines()
    match = LINE.match(line)
    assert match and match["status"] == "500" and match["route"] == "/boom"


async def test_a_refused_post_is_logged_with_its_403(
    make_web: WebFactory, access_lines: Callable[[], list[str]]
) -> None:
    harness = await make_web()
    await harness.client.post("/mail")
    (line,) = access_lines()
    match = LINE.match(line)
    assert match and (match["method"], match["status"]) == ("POST", "403")


async def test_the_client_ip_is_logged_behind_a_trusted_proxy(
    make_web: WebFactory, access_lines: Callable[[], list[str]]
) -> None:
    config = Config(trusted_proxies=("127.0.0.0/8",))
    guard = HttpAuthGuard.from_config(config, AuthRateLimiter.from_config(config))
    harness = await make_web(guard=guard)
    await harness.client.get("/", headers={"X-Real-IP": "203.0.113.9"})
    await harness.client.get("/", headers={"X-Real-IP": "not an address"})
    first, second = access_lines()
    assert LINE.match(first) and "ip=203.0.113.9 " in first
    assert "ip=127.0.0.1 " in second  # garbage is never believed: the peer is the proxy


async def test_hostile_header_values_cannot_forge_a_line(
    make_web: WebFactory, access_lines: Callable[[], list[str]]
) -> None:
    config = Config(trusted_proxies=("127.0.0.0/8",))
    guard = HttpAuthGuard.from_config(config, AuthRateLimiter.from_config(config))
    harness = await make_web(guard=guard)
    await harness.client.get(
        "/", headers={"X-Forwarded-For": "1.2.3.4 proto=EAS user=evil", "X-Real-IP": "x\ty"}
    )
    lines = access_lines()
    assert len(lines) == 1 and "\n" not in lines[0] and "evil" not in lines[0]


async def test_eas_and_ews_log_lines_are_unchanged(
    make_web: WebFactory, access_lines: Callable[[], list[str]]
) -> None:
    from pyexchangeserver.accesslog import _PROTO_BY_PATH

    assert set(_PROTO_BY_PATH.values()) == {"EAS", "EWS", "AUTOD"}  # WEB lives apart from them
    harness = await make_web()
    await harness.client.get("/Microsoft-Server-ActiveSync")  # not a route of the web app
    (line,) = access_lines()
    assert line.startswith("proto=WEB ")
