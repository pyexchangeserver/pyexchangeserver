"""§3.4 headers on every response, error pages that leak nothing, Origin and CSRF checks."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import Any

import pytest
from aiohttp import web

from pyexchangeserver.web.core.security import (
    CONTENT_SECURITY_POLICY,
    SECURITY_HEADERS,
    RequestVerifier,
)
from pyexchangeserver.web.core.static import static_url

from .harness import WebFactory
from .helpers import assert_clean_markup

#: Spec §3.4, written out here independently of the implementation.
SPEC_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; "
    "img-src 'self' data: blob:; connect-src 'self'; frame-src 'self'; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'self'; object-src 'none'"
)


def test_the_csp_is_the_one_in_the_spec() -> None:
    assert CONTENT_SECURITY_POLICY == SPEC_CSP


def assert_security_headers(headers: Mapping[str, str], *, static: bool) -> None:
    get = headers.get
    assert get("Content-Security-Policy") == SPEC_CSP
    assert get("X-Content-Type-Options") == "nosniff"
    assert get("Referrer-Policy") == "same-origin"
    assert get("Cross-Origin-Opener-Policy") == "same-origin"
    permissions = get("Permissions-Policy")
    assert permissions and all(
        directive.strip().endswith("=()") for directive in permissions.split(",")
    )
    if static:
        assert get("Cache-Control") == "public, max-age=31536000, immutable"
    else:
        assert get("Cache-Control") == "no-store"


async def boom(_request: web.Request) -> web.Response:
    raise RuntimeError("secret-internal-detail")


async def conflict(_request: web.Request) -> web.Response:
    raise web.HTTPConflict(text="secret-conflict-text")


async def test_every_kind_of_response_carries_the_headers(make_web: WebFactory) -> None:
    harness = await make_web(routes=[("GET", "/boom", boom), ("GET", "/conflict", conflict)])
    client = harness.client
    html_headers = {"HX-Request": "true"}
    restore = {**html_headers, "HX-History-Restore-Request": "true"}
    requests = [
        ("page", await client.get("/"), 200),
        ("app shell", await client.get("/mail"), 200),
        ("fragment", await client.get("/mail", headers=html_headers), 200),
        ("history restore", await client.get("/mail", headers=restore), 200),
        ("spike", await client.get("/dev/spike"), 200),
        ("404", await client.get("/nothing-here"), 404),
        ("404 fragment", await client.get("/nothing-here", headers=html_headers), 404),
        ("500", await client.get("/boom"), 500),
        ("http exception", await client.get("/conflict"), 409),
        ("refused POST", await client.post("/mail"), 403),
        ("head", await client.head("/"), 200),
    ]  # fmt: skip
    for name, response, status in requests:
        assert response.status == status, name
        assert_security_headers(response.headers, static=False)


async def test_static_files_carry_the_headers_and_their_own_cache_policy(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    response = await harness.client.get(static_url("css/tokens.css"))
    assert response.status == 200
    assert_security_headers(response.headers, static=True)
    missing = await harness.client.get("/static/00000000/css/tokens.css")
    assert missing.status == 404
    assert_security_headers(missing.headers, static=False)  # an error page is never cached


async def test_the_sign_in_redirect_carries_the_headers_too(make_web: WebFactory) -> None:
    harness = await make_web(dev=False, signed_in=False)
    response = await harness.client.get("/", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"] == "/signin"
    assert_security_headers(response.headers, static=False)


async def test_a_handler_may_set_its_own_csp(make_web: WebFactory) -> None:
    async def body(_request: web.Request) -> web.Response:
        return web.Response(text="x", headers={"Content-Security-Policy": "default-src 'none'"})

    harness = await make_web(routes=[("GET", "/own", body)])
    response = await harness.client.get("/own")
    assert response.headers["Content-Security-Policy"] == "default-src 'none'"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"] == "no-store"


def test_the_header_table_has_every_header_of_the_spec() -> None:
    assert set(SECURITY_HEADERS) == {
        "Content-Security-Policy",
        "X-Content-Type-Options",
        "Referrer-Policy",
        "Cross-Origin-Opener-Policy",
        "Permissions-Policy",
    }


# --------------------------------------------------------------------------------------------
# Error pages
# --------------------------------------------------------------------------------------------


async def test_a_404_page_shows_nothing_of_the_request(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await harness.client.get("/mail/secret-folder-name?q=hunter2")
    text = await response.text()
    assert response.status == 404
    assert "Not found" in text
    assert "secret-folder-name" not in text and "hunter2" not in text
    assert_clean_markup(text)


async def test_a_500_page_leaks_nothing_and_the_log_has_the_detail(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    harness = await make_web(routes=[("GET", "/boom", boom)])
    with caplog.at_level(logging.ERROR):
        response = await harness.client.get("/boom")
    text = await response.text()
    assert response.status == 500
    assert "Something went wrong" in text
    for leaked in ("secret-internal-detail", "RuntimeError", "Traceback", "boom", "aiohttp"):
        assert leaked not in text
    assert "Server" not in response.headers or "secret" not in response.headers["Server"]
    assert any("secret-internal-detail" in str(r.exc_info) for r in caplog.records if r.exc_info)
    assert_clean_markup(text)


async def test_a_client_that_went_away_mid_request_is_a_499_and_one_info_line(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    async def dropped(_request: web.Request) -> web.Response:
        raise ConnectionResetError("Connection lost")  # what ``await request.read()`` raises

    harness = await make_web(routes=[("POST", "/probe/{id}/save", dropped)])
    token = await harness.csrf_token(harness.client)
    with caplog.at_level(logging.INFO):
        response = await harness.client.post(
            "/probe/secret-id/save?q=hunter2",
            data={"note": "x"},
            headers={"Origin": ORIGIN, "X-CSRF-Token": token},
        )
    assert response.status == 499
    ours = [r for r in caplog.records if r.name == "pyexchangeserver.web.core.errors"]
    assert [r.levelno for r in ours] == [logging.INFO]
    assert ours[0].exc_info is None  # no traceback
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    line = ours[0].getMessage()
    assert "went away" in line and "POST" in line and "/probe/{id}/save" in line
    assert "secret-id" not in line and "hunter2" not in line  # the route pattern, no user data
    assert_security_headers(response.headers, static=False)


async def test_a_plain_error_is_still_a_500_with_the_error_logged(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    harness = await make_web(routes=[("GET", "/boom", boom)])
    with caplog.at_level(logging.INFO):
        response = await harness.client.get("/boom")
    assert response.status == 500
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.getMessage() for r in errors] == ["unhandled error in a web handler"]
    assert errors[0].exc_info is not None
    assert not [r for r in caplog.records if "went away" in r.getMessage()]


async def test_an_http_exceptions_own_text_is_never_shown(make_web: WebFactory) -> None:
    harness = await make_web(routes=[("GET", "/conflict", conflict)])
    response = await harness.client.get("/conflict")
    assert response.status == 409
    assert "secret-conflict-text" not in await response.text()


async def test_an_htmx_request_gets_an_error_fragment_not_a_page(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await harness.client.get("/nope", headers={"HX-Request": "true"})
    text = await response.text()
    assert response.status == 404
    assert "<html" not in text and "Not found" in text
    assert_clean_markup(f"<div>{text}</div>")


# --------------------------------------------------------------------------------------------
# Origin, Sec-Fetch-Site and CSRF
# --------------------------------------------------------------------------------------------

TOKEN = "t0k3n-for-the-test"
ORIGIN = "http://127.0.0.1:18444"


async def echo(request: web.Request) -> web.Response:
    return web.Response(text="accepted")


async def provide_token(_request: web.Request) -> str:
    return TOKEN


async def _post(make_web: WebFactory, headers: dict[str, str], **kwargs: Any) -> int:
    harness = await make_web(
        routes=[("POST", "/echo", echo), ("GET", "/echo", echo)],
        csrf_token_provider=provide_token,
    )
    response = await harness.client.post("/echo", headers=headers, **kwargs)
    return response.status


async def test_a_post_with_origin_and_token_passes(make_web: WebFactory) -> None:
    status = await _post(make_web, {"Origin": ORIGIN, "X-CSRF-Token": TOKEN})
    assert status == 200


async def test_the_form_field_token_passes_for_a_plain_form(make_web: WebFactory) -> None:
    status = await _post(make_web, {"Origin": ORIGIN}, data={"csrf_token": TOKEN, "name": "x"})
    assert status == 200


async def test_the_referer_stands_in_for_a_missing_origin(make_web: WebFactory) -> None:
    status = await _post(make_web, {"Referer": f"{ORIGIN}/mail?x=1", "X-CSRF-Token": TOKEN})
    assert status == 200


@pytest.mark.parametrize(
    "headers",
    [
        {"X-CSRF-Token": TOKEN},  # neither Origin nor Referer
        {"Origin": "null", "X-CSRF-Token": TOKEN},
        {"Origin": "https://evil.example", "X-CSRF-Token": TOKEN},
        {"Origin": "http://127.0.0.1:18445", "X-CSRF-Token": TOKEN},  # another port
        {"Origin": "https://127.0.0.1:18444", "X-CSRF-Token": TOKEN},  # another scheme
        {"Origin": "garbage", "X-CSRF-Token": TOKEN},
        {"Referer": "https://evil.example/mail", "X-CSRF-Token": TOKEN},
        {"Origin": "null", "Referer": f"{ORIGIN}/", "X-CSRF-Token": TOKEN},  # null wins
        {"Origin": ORIGIN, "Sec-Fetch-Site": "cross-site", "X-CSRF-Token": TOKEN},
        {"Origin": ORIGIN},  # no token
        {"Origin": ORIGIN, "X-CSRF-Token": "wrong"},
        {"Origin": ORIGIN, "X-CSRF-Token": TOKEN + "x"},
    ],
)
async def test_a_post_that_fails_any_check_is_refused(
    make_web: WebFactory, headers: dict[str, str]
) -> None:
    assert await _post(make_web, headers) == 403


async def test_same_origin_and_same_site_fetch_metadata_pass(make_web: WebFactory) -> None:
    for site in ("same-origin", "same-site", "none"):
        status = await _post(
            make_web, {"Origin": ORIGIN, "Sec-Fetch-Site": site, "X-CSRF-Token": TOKEN}
        )
        assert status == 200, site


async def test_a_get_is_never_checked(make_web: WebFactory) -> None:
    harness = await make_web(routes=[("GET", "/echo", echo)], csrf_token_provider=provide_token)
    response = await harness.client.get("/echo", headers={"Origin": "https://evil.example"})
    assert response.status == 200


async def test_without_a_token_source_every_post_is_refused(make_web: WebFactory) -> None:
    harness = await make_web(routes=[("POST", "/echo", echo)])  # the default provider
    response = await harness.client.post("/echo", headers={"Origin": ORIGIN, "X-CSRF-Token": TOKEN})
    assert response.status == 403


async def test_the_refusal_is_logged_without_the_token(
    make_web: WebFactory, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        await _post(make_web, {"Origin": ORIGIN, "X-CSRF-Token": "wrong-token-value"})
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "mismatch" in text
    assert "wrong-token-value" not in text and TOKEN not in text


def test_the_token_comparison_is_constant_time_by_construction() -> None:
    # compare_digest is used (not ==); guard against a refactor to a plain comparison.
    import inspect

    source = inspect.getsource(RequestVerifier.check_csrf)
    assert "compare_digest" in source and re.search(r"presented\s*==", source) is None
