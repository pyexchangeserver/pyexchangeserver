"""The launcher, the top bar, the app switcher, the three-pane layout and the app shells."""

from __future__ import annotations

import pytest
from lxml.html import HtmlElement

from pyexchangeserver.web.core.components.layout import empty_state, three_pane
from pyexchangeserver.web.core.components.shell import APPS, document, top_bar
from pyexchangeserver.web.core.render import render_to_string
from pyexchangeserver.web.core.static import default_static, static_url

from .harness import WebFactory
from .helpers import assert_clean_markup, parse

APP_PATHS = [app.href for app in APPS]


def test_the_five_apps() -> None:
    assert [(a.slug, a.title) for a in APPS] == [
        ("mail", "Mail"),
        ("calendar", "Calendar"),
        ("contacts", "Contacts"),
        ("reminders", "Reminders"),
        ("notes", "Notes"),
    ]
    assert APP_PATHS == ["/mail", "/calendar", "/contacts", "/reminders", "/notes"]


async def test_the_launcher_has_a_tile_for_each_app(make_web: WebFactory) -> None:
    harness = await make_web()
    response = await harness.client.get("/")
    tree = parse(await response.text())
    tiles = tree.xpath('//ul[@class="tiles"]//a')
    assert [(t.get("href"), t.text_content().strip()) for t in tiles] == [
        (a.href, a.title) for a in APPS
    ]
    assert tree.xpath("//body")[0].get("class") == "app-launcher"
    assert [h.text for h in tree.xpath("//main//h1")] == ["Your apps"]
    actions = tree.xpath('//nav[@aria-label="Quick actions"]//a/@href')
    assert actions == ["/mail/compose", "/calendar/event/new", "/contacts/new"]
    for href in actions:
        assert (await harness.client.get(href)).status == 200, href


async def test_every_page_has_the_top_bar_with_switcher_and_user_menu(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    for path in ["/", *APP_PATHS]:
        tree = parse(await (await harness.client.get(path)).text())
        (bar,) = tree.xpath('//header[@class="topbar"]')
        assert bar.xpath('.//a[@class="topbar-home"]/@href') == ["/"]
        links = bar.xpath('.//details[contains(@class,"switcher")]//ul//a/@href')
        assert links == APP_PATHS
        (summary,) = bar.xpath('.//details[contains(@class,"user-menu")]/summary')
        assert summary.get("aria-label") == "Account"
        assert tree.xpath('//a[@class="skip-link"]/@href') == ["#main"]
        assert len(tree.xpath('//main[@id="main"]')) == 1


async def test_each_app_page_carries_the_shared_shell(
    make_web: WebFactory,
) -> None:
    """Every app page has the shared shell (body class, switcher, top-bar app name). The apps are
    built now (the lanes own their own panes), so the old "coming soon" / three fixed panes check
    no longer applies (changed at the lane merge, 2026-10-18)."""
    harness = await make_web()
    for app in APPS:
        text = await (await harness.client.get(app.href)).text()
        tree = parse(text)
        assert tree.xpath("//body")[0].get("class") == f"app-{app.slug}"
        assert tree.xpath('//main[@id="main"]'), app.slug  # each app lays out its own panes
        current = tree.xpath('//details[contains(@class,"switcher")]//a[@aria-current="page"]')
        assert [c.get("href") for c in current] == [app.href]
        nav = tree.xpath('//nav[@aria-label="Apps"]')[0]
        assert nav.xpath(".//a/@href") == APP_PATHS
        assert nav.xpath('.//a[@aria-current="page"]/@href') == [app.href]
        # Compact app navigation links directly back to the current app.
        assert [
            (a.get("href"), a.text) for a in tree.xpath('//header//a[@class="topbar-app"]')
        ] == [(app.href, app.title)]


async def test_only_the_calendar_loads_the_grid_stylesheet(make_web: WebFactory) -> None:
    harness = await make_web()
    grid = static_url("css/grid.css")
    for app in APPS:
        text = await (await harness.client.get(app.href)).text()
        assert (grid in text) is (app.slug == "calendar")


def test_three_pane_makes_labelled_landmarks() -> None:
    html = render_to_string(
        three_pane(
            sidebar="s",
            list_pane="l",
            detail="d",
            sidebar_label="Folders",
            list_label="Messages",
            detail_label="Message",
        )
    )
    tree = parse(html)
    (sidebar,) = tree.xpath('//nav[@id="pane-sidebar"]')
    assert sidebar.get("aria-label") == "Folders"
    assert tree.xpath('//section[@id="pane-list"]/@aria-label') == ["Messages"]
    assert tree.xpath('//section[@id="pane-detail"]/@aria-label') == ["Message"]
    assert_clean_markup(html)


def test_empty_state_escapes_its_text() -> None:
    html = render_to_string(empty_state("mail", "<b>Hi</b>", "a & b"))
    assert "&lt;b&gt;Hi&lt;/b&gt;" in html and "a &amp; b" in html
    assert "<b>" not in html


def test_the_document_loads_scripts_in_order_and_stylesheets_first() -> None:
    tree = parse(render_to_string(document("T", "x", styles=("css/grid.css",))))
    sheets = tree.xpath('//link[@rel="stylesheet"]/@href')
    assert sheets == [static_url(p) for p in ("css/tokens.css", "css/shell.css", "css/grid.css")]
    scripts = tree.xpath("//script")
    assert [s.get("src") for s in scripts] == [
        static_url("vendor/htmx-2.0.11.min.js"),
        static_url("vendor/htmx-ext-sse-2.2.4.js"),
        static_url("js/app.js"),
        static_url("js/components.js"),
        static_url("js/live.js"),
    ]
    assert all(s.get("defer") is not None and not s.text for s in scripts)


def test_a_title_is_escaped() -> None:
    html = render_to_string(document("<script>x</script>", "y"))
    assert "<title>&lt;script&gt;x&lt;/script&gt;</title>" in html


def test_icons_point_into_the_hashed_sprite_and_exist_in_it() -> None:
    html = render_to_string(top_bar(None))
    tree = parse(html)
    hrefs = tree.xpath("//svg/use/@href")
    assert hrefs
    sprite_text = (default_static().root / "vendor/lucide-sprite-1.59.0.svg").read_text(
        encoding="utf-8"
    )
    for href in hrefs:
        path, _, symbol = href.partition("#")
        assert path == static_url("vendor/lucide-sprite-1.59.0.svg")
        assert f'id="{symbol}"' in sprite_text, symbol
    for svg in tree.xpath("//svg"):
        assert isinstance(svg, HtmlElement)
        assert svg.get("aria-hidden") == "true"


def test_an_icon_name_cannot_inject_markup() -> None:
    from pyexchangeserver.web.core.components.icons import icon

    with pytest.raises(ValueError):
        icon('x"><script>')


async def test_no_page_has_inline_style_script_or_handlers(make_web: WebFactory) -> None:
    harness = await make_web()
    for path in ["/", *APP_PATHS, "/dev/spike", "/does-not-exist"]:
        for headers in ({}, {"HX-Request": "true"}):
            text = await (await harness.client.get(path, headers=headers)).text()
            assert_clean_markup(f"<div>{text}</div>" if headers else text)


async def test_every_page_is_clean_with_the_web_off_too(make_web: WebFactory) -> None:
    harness = await make_web(dev=False)
    text = await (await harness.client.get("/")).text()
    assert_clean_markup(text)


@pytest.mark.parametrize(
    ("markup", "expected"),
    [
        ('<p style="color:red">x</p>', "style="),
        ("<style>p{}</style>", "<style>"),
        ("<script>alert(1)</script>", "inline <script>"),
        ('<button onclick="x()">b</button>', "onclick="),
        ('<div hx-on:click="x()">b</div>', "hx-on"),
        ('<a href="javascript:x()">b</a>', "javascript:"),
        ('<script src="/a.js"></script><p>fine</p>', None),
    ],
)
def test_the_markup_checker_catches_what_it_should(markup: str, expected: str | None) -> None:
    from .helpers import problems_in_markup

    found = problems_in_markup(f"<div>{markup}</div>")
    if expected is None:
        assert found == []
    else:
        assert any(expected in problem for problem in found), found
