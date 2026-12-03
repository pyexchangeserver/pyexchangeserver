"""Full page vs HTMX fragment, history restore, relative redirects, the htmx configuration."""

from __future__ import annotations

import json

import pytest
from aiohttp.test_utils import make_mocked_request

from pyexchangeserver.web.core.components.shell import HTMX_CONFIG
from pyexchangeserver.web.core.render import (
    is_relative_location,
    redirect,
    render_page,
    wants_fragment,
)

from .harness import WebFactory
from .helpers import assert_clean_markup, parse

HX = {"HX-Request": "true"}


async def test_a_plain_request_gets_the_whole_document(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await harness.client.get("/mail")
    text = await response.text()
    assert response.content_type == "text/html"
    assert text.startswith('<!doctype html><html lang="en">')
    assert "<title>Mail - Webmail</title>" in text
    assert 'id="main"' in text and "topbar" in text
    assert response.headers["Vary"] == "HX-Request, HX-History-Restore-Request"


async def test_an_htmx_request_gets_only_the_fragment(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await harness.client.get("/mail", headers=HX)
    text = await response.text()
    assert response.status == 200
    assert "<html" not in text and "<head" not in text and "topbar" not in text
    assert text.startswith("<title>Mail - Webmail</title>")  # htmx updates the tab title
    assert 'class="panes"' in text
    assert response.headers["Vary"] == "HX-Request, HX-History-Restore-Request"
    assert_clean_markup(f"<div>{text}</div>")


async def test_a_history_restore_request_gets_a_whole_page(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await harness.client.get(
        "/mail", headers={**HX, "HX-History-Restore-Request": "true"}
    )
    text = await response.text()
    assert "<!doctype html>" in text and "topbar" in text


@pytest.mark.parametrize(
    ("headers", "fragment"),
    [
        ({}, False),
        ({"HX-Request": "true"}, True),
        ({"HX-Request": "TRUE"}, True),
        ({"HX-Request": "false"}, False),
        ({"HX-Request": "true", "HX-History-Restore-Request": "true"}, False),
        ({"HX-Request": "true", "HX-History-Restore-Request": "false"}, True),
        ({"HX-History-Restore-Request": "true"}, False),
    ],
)
def test_wants_fragment(headers: dict[str, str], fragment: bool) -> None:
    request = make_mocked_request("GET", "/", headers=headers)
    assert wants_fragment(request) is fragment


@pytest.mark.parametrize(
    "location",
    ["/", "/mail", "/mail/folder/3?x=1", "/calendar#today"],
)
def test_relative_locations_are_accepted(location: str) -> None:
    assert is_relative_location(location)


@pytest.mark.parametrize(
    "location",
    [
        "",
        "mail",
        "//evil.example",
        "///evil.example",
        "/\\evil.example",
        "\\\\evil.example",
        "/mail\\..\\x",
        "http://evil.example/",
        "https://webmail.example.org/",
        "javascript:alert(1)",
        "/mail\r\nSet-Cookie: x=1",
        "/mail\x00",
        "//",
    ],
)
def test_anything_else_is_not_a_redirect_target(location: str) -> None:
    assert not is_relative_location(location)
    with pytest.raises(ValueError):
        redirect(make_mocked_request("GET", "/"), location)


def test_a_redirect_is_303_for_a_page_and_hx_redirect_for_htmx() -> None:
    plain = redirect(make_mocked_request("GET", "/"), "/signin")
    assert plain.status == 303 and plain.headers["Location"] == "/signin"
    htmx = redirect(make_mocked_request("GET", "/", headers=HX), "/signin")
    assert htmx.status == 204
    assert htmx.headers["HX-Redirect"] == "/signin" and "Location" not in htmx.headers


def test_a_redirect_never_reads_the_host_header() -> None:
    request = make_mocked_request("GET", "/", headers={"Host": "evil.example"})
    assert "evil.example" not in redirect(request, "/x").headers["Location"]


async def test_the_htmx_config_meta_is_exactly_the_spec(make_web: WebFactory) -> None:
    harness = await make_web()
    text = await (await harness.client.get("/")).text()
    (meta,) = parse(text).xpath('//meta[@name="htmx-config"]')
    config = json.loads(meta.get("content"))
    assert config == HTMX_CONFIG
    assert config["includeIndicatorStyles"] is False  # else htmx injects a <style> the CSP blocks
    assert config["allowEval"] is False
    assert config["allowScriptTags"] is False
    assert config["selfRequestsOnly"] is True
    assert config["historyCacheSize"] == 0
    rules = {rule["code"]: rule for rule in config["responseHandling"]}
    assert rules["[23].."]["swap"] is True  # 2xx fragments swap
    assert rules["409|422"]["swap"] is True  # form conflicts and validation errors swap
    assert rules["204"]["swap"] is False
    assert rules["[45].."] == {"code": "[45]..", "swap": False, "error": True}
    assert [r["code"] for r in config["responseHandling"]][-1] == "[45].."  # first match wins


async def test_the_csrf_meta_appears_only_when_a_token_is_set(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    assert not parse(await (await harness.client.get("/signin")).text()).xpath(
        '//meta[@name="csrf-token"]'
    )
    signed_in = await make_web()
    assert parse(await (await signed_in.client.get("/")).text()).xpath('//meta[@name="csrf-token"]')
    from pyexchangeserver.web.core.render import CSRF_TOKEN_KEY

    request = make_mocked_request("GET", "/")
    request[CSRF_TOKEN_KEY] = "abc123"
    from pyexchangeserver.web.core.render import Page

    response = render_page(request, Page(title="t", content="x"))
    (meta,) = parse(response.text or "").xpath('//meta[@name="csrf-token"]')
    assert meta.get("content") == "abc123"
