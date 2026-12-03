"""Pages need a session (a visitor is sent to /signin); the spike page is WEB_DEV only."""

from __future__ import annotations

from urllib.parse import quote

import pytest

from pyexchangeserver.web.core.components.shell import APPS
from pyexchangeserver.web.core.static import static_url

from .harness import WebFactory
from .helpers import assert_clean_markup, parse

PAGES = ["/", *(app.href for app in APPS)]


@pytest.mark.parametrize("path", PAGES)
async def test_an_anonymous_visitor_is_sent_to_the_sign_in_page(
    make_web: WebFactory, path: str
) -> None:
    harness = await make_web(dev=False, signed_in=False)
    response = await harness.client.get(path, allow_redirects=False)
    assert response.status == 303
    expected = "/signin" if path == "/" else f"/signin?next={quote(path, safe='')}"
    assert response.headers["Location"] == expected
    text = await response.text()
    assert "Your apps" not in text and "coming soon" not in text


async def test_an_anonymous_htmx_request_gets_401_and_hx_redirect(make_web: WebFactory) -> None:
    harness = await make_web(dev=False, signed_in=False)
    response = await harness.client.get(
        "/mail", headers={"HX-Request": "true"}, allow_redirects=False
    )
    assert response.status == 401
    assert response.headers["HX-Redirect"] == "/signin"
    assert "<html" not in await response.text()


async def test_without_dev_static_files_still_answer(make_web: WebFactory) -> None:
    harness = await make_web(dev=False, signed_in=False)
    assert (await harness.client.get(static_url("css/tokens.css"))).status == 200
    assert (await harness.client.get(static_url("js/app.js"))).status == 200


async def test_without_dev_an_unknown_path_is_a_plain_404(make_web: WebFactory) -> None:
    harness = await make_web(dev=False, signed_in=False)
    assert (await harness.client.get("/anything-else")).status == 404


@pytest.mark.parametrize("path", PAGES)
async def test_a_signed_in_user_gets_the_pages(make_web: WebFactory, path: str) -> None:
    harness = await make_web(dev=True)
    assert (await harness.client.get(path)).status == 200


@pytest.mark.parametrize("path", PAGES)
async def test_dev_mode_does_not_open_the_pages_to_anonymous_visitors(
    make_web: WebFactory, path: str
) -> None:
    """``PYEXCHANGE_WEB_DEV`` only changes the cookie names and the origin rules."""
    harness = await make_web(dev=True, signed_in=False)
    assert (await harness.client.get(path, allow_redirects=False)).status == 303


async def test_the_spike_page_does_not_exist_without_dev(make_web: WebFactory) -> None:
    harness = await make_web(dev=False)
    for path in ("/dev/spike", "/dev/spike/ping", "/dev/spike/"):
        assert (await harness.client.get(path)).status == 404, path
    assert not any(
        (route.resource.canonical if route.resource else "").startswith("/dev")
        for route in harness.app.router.routes()
    )
    assert (await harness.client.get(static_url("js/spike.js"))).status == 200  # a plain file


async def test_the_spike_page_loads_htmx_dompurify_and_squire_with_a_local_editor(
    make_web: WebFactory,
) -> None:
    harness = await make_web(dev=True)
    response = await harness.client.get("/dev/spike")
    text = await response.text()
    assert response.status == 200
    tree = parse(text)
    sources = tree.xpath("//script/@src")
    for needed in (
        "vendor/htmx-2.0.11.min.js",
        "vendor/htmx-ext-sse-2.2.4.js",
        "vendor/purify-3.4.17.min.js",
        "vendor/squire-2.4.9.js",
        "js/spike.js",
    ):
        assert static_url(needed) in sources, needed
    # DOMPurify before Squire, both before the page's own script
    order = [sources.index(static_url(p)) for p in (
        "vendor/purify-3.4.17.min.js", "vendor/squire-2.4.9.js", "js/spike.js")]  # fmt: skip
    assert order == sorted(order)
    assert tree.xpath('//div[@id="spike-editor"]') and tree.xpath('//output[@id="spike-status"]')
    assert tree.xpath('//button[@hx-get="/dev/spike/ping"]')
    assert_clean_markup(text)  # no style=, no inline script: the sample HTML is in spike.js


async def test_the_spike_ping_answers_a_fragment(make_web: WebFactory) -> None:
    harness = await make_web(dev=True)
    response = await harness.client.get("/dev/spike/ping", headers={"HX-Request": "true"})
    assert response.status == 200 and "pong" in await response.text()


async def test_the_spike_sample_html_has_what_the_spike_must_show() -> None:
    from pyexchangeserver.web.core.static import STATIC_ROOT

    script = (STATIC_ROOT / "js" / "spike.js").read_text(encoding="utf-8")
    for needed in ("<b>", "<span style=", "<ul><li>", "<a href=", "new Squire(", "setHTML("):
        assert needed in script, needed
