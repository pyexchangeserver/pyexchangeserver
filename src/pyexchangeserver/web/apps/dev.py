"""``/dev/spike``: exists only on a ``PYEXCHANGE_WEB_DEV`` instance.

Loads htmx, its SSE extension, DOMPurify and Squire and puts a Squire editor on the page, pre-filled
with formatted HTML, so the page's Content-Security-Policy can be checked in a real browser (the
console must show no violations). Never registered when the web UI runs for real.
"""

from __future__ import annotations

from aiohttp import web
from htpy import Element, button, div, h1, output, p

from ..core.components.icons import icon
from ..core.render import Page, html_response, render_page


def spike_content() -> Element:
    return div(".spike")[
        h1["Front-end spike"],
        p["htmx, DOMPurify and Squire under the page's Content-Security-Policy."],
        div(
            "#spike-editor.spike-editor",
            role="textbox",
            aria_label="Rich text editor",
            aria_multiline="true",
        ),
        div[
            button("#spike-bold", type="button")["Bold"],
            " ",
            button("#spike-italic", type="button")["Italic"],
            " ",
            button("#spike-html", type="button")["Show HTML"],
            " ",
            button(
                type="button",
                hx_get="/dev/spike/ping",
                hx_target="#spike-ping",
                hx_swap="innerHTML",
            )[icon("check"), " htmx request"],
        ],
        div("#spike-ping"),
        output("#spike-status", role="status", aria_live="polite")[""],
    ]


async def handle_spike(request: web.Request) -> web.Response:
    page = Page(
        title="Spike - Webmail",
        content=spike_content(),
        scripts=(
            "vendor/purify-3.4.17.min.js",
            "vendor/squire-2.4.9.js",
            "js/spike.js",
        ),
    )
    return render_page(request, page)


async def handle_ping(_request: web.Request) -> web.Response:
    return html_response(p["pong: htmx swapped this in"])


def routes() -> list[web.RouteDef]:
    return [web.get("/dev/spike", handle_spike), web.get("/dev/spike/ping", handle_ping)]
