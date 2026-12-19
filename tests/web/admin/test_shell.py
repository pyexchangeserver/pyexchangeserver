"""The admin shell: sidebar, panels, account-menu entry, dashboard stub, seed."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from lxml import html as lxml_html

from pyexchangeserver.adminops import audit
from pyexchangeserver.store import session_scope
from pyexchangeserver.web.apps.admin.views import PANELS
from pyexchangeserver.web.core.static import STATIC_ROOT, static_url

from ..harness import WebFactory
from ..helpers import assert_clean_markup, parse
from .support import Admin, make_admin, open_window

#: The panels a bundle has filled in; every other one answers "not built yet".
BUILT = {
    "dashboard",
    "users",
    "domains",
    "admins",
    "audit",
    "health",
    "queue",
    "forwarding",
    "settings",
    "antispam",
    "backups",
    "logs",
}


async def _elevated(make_web: WebFactory) -> Admin:
    admin = await make_admin(make_web)
    open_window(admin.harness, admin.id_hash)
    return admin


def test_the_sidebar_lists_the_panels_of_the_spec_in_order() -> None:
    assert [p.title for p in PANELS] == [
        "Dashboard",
        "Users",
        "Domains",
        "Mail queue",
        "Forwarding",
        "Anti-spam",
        "Health",
        "Backups",
        "Logs",
        "Settings",
        "Admins",
        "Audit log",
    ]
    assert len({p.path for p in PANELS}) == len(PANELS)
    assert all(p.path == "/admin" or p.path.startswith("/admin/") for p in PANELS)


async def test_every_panel_has_a_page_inside_the_shell_with_itself_marked(
    make_web: WebFactory,
) -> None:
    admin = await _elevated(make_web)
    for panel in PANELS:
        response = await admin.browser.get(panel.path)
        assert response.status == 200, panel.path
        text = await response.text()
        assert_clean_markup(text)
        tree = parse(text)
        links = tree.xpath("//nav[@aria-label='Admin sections']//a")
        assert [a.get("href") for a in links] == [p.path for p in PANELS], panel.path
        current = tree.xpath("//nav[@aria-label='Admin sections']//a[@aria-current='page']")
        assert [a.get("href") for a in current] == [panel.path]
        if panel.slug not in BUILT:
            assert "Not built yet" in text, panel.path


async def test_a_panel_not_built_yet_says_so_plainly_and_leaves_the_way_back(
    make_web: WebFactory,
) -> None:
    unbuilt = [panel for panel in PANELS if panel.slug not in BUILT]
    if not unbuilt:
        pytest.skip("every panel is built: no placeholder is left to see")
    admin = await _elevated(make_web)
    text = await (await admin.browser.get(unbuilt[0].path)).text()
    assert "Not built yet" in text and "Nothing is wrong" in text
    assert 'href="/admin"' in text


async def test_the_admin_loads_its_own_css_and_js_and_nobody_elses(make_web: WebFactory) -> None:
    admin = await _elevated(make_web)
    text = await (await admin.browser.get("/admin")).text()
    assert static_url("css/admin.css") in text and static_url("js/admin.js") in text
    for other in ("mail", "calendar", "contacts", "reminders", "notes"):
        assert static_url(f"css/{other}.css") not in text
        assert static_url(f"js/{other}.js") not in text
    assert "sse-connect" not in text  # no live stream for the admin
    sheets = parse(text).xpath("//link/@href")
    assert sheets.index(static_url("css/admin.css")) > sheets.index(static_url("css/shell.css"))
    assert (await admin.browser.get(static_url("css/admin.css"))).status == 200
    assert (await admin.browser.get(static_url("js/admin.js"))).status == 200


async def test_the_elevation_form_gets_the_admin_look_too(make_web: WebFactory) -> None:
    admin = await make_admin(make_web)
    text = await (await admin.browser.get("/admin/elevate")).text()
    assert static_url("css/admin.css") in text
    assert "admin-step-card" in text


def test_the_stylesheet_uses_tokens_and_has_a_phone_layout() -> None:
    css = (STATIC_ROOT / "css" / "admin.css").read_text(encoding="utf-8")
    # light and dark come from the tokens: no colour literal of its own
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(", css)
    assert "var(--bg-sidebar)" in css and "var(--separator)" in css
    assert "@media (max-width: 760px)" in css
    assert "style=" not in css


def test_the_script_is_plain_and_does_not_reach_the_network() -> None:
    js = (STATIC_ROOT / "js" / "admin.js").read_text(encoding="utf-8")
    for banned in ("fetch(", "XMLHttpRequest", "innerHTML", "eval(", "document.write"):
        assert banned not in js


async def test_an_admin_sees_admin_in_the_account_menu_everywhere(make_web: WebFactory) -> None:
    admin = await make_admin(make_web)  # not elevated: it is the way in
    for path in ("/", "/settings", "/mail"):
        tree = parse(await (await admin.browser.get(path)).text())
        links = tree.xpath("//header//a[@href='/admin']")
        assert [a.text_content().strip() for a in links] == ["Admin"], path
        if path == "/settings":
            assert tree.xpath('//main//nav[@aria-label="Settings"]/a[@href="/admin"]')


async def test_a_non_admin_has_no_admin_entry(make_web: WebFactory) -> None:
    harness = await make_web()
    for path in ("/", "/settings", "/mail"):
        text = await (await harness.client.get(path)).text()
        assert 'href="/admin"' not in text, path


async def test_an_admin_who_lost_the_role_loses_the_entry(make_web: WebFactory) -> None:
    from pyexchangeserver.store import User

    admin = await make_admin(make_web)
    with session_scope(admin.harness.factory) as session:
        row = session.get(User, admin.user.user_id)
        assert row is not None
        row.is_admin = False
    assert 'href="/admin"' not in await (await admin.browser.get("/settings")).text()


async def test_the_dashboard_greets_and_shows_recent_activity(make_web: WebFactory) -> None:
    admin = await _elevated(make_web)
    text = await (await admin.browser.get("/admin")).text()
    assert "Welcome" in text and "Getting started" in text
    assert "admin-grant" in text  # the grant that made this admin is the recent activity
    assert "Leave the admin" in text and 'action="/admin/leave"' in text


async def test_text_from_outside_is_escaped_on_the_dashboard(make_web: WebFactory) -> None:
    admin = await _elevated(make_web)
    with session_scope(admin.harness.factory) as session:
        audit.record(
            session,
            action="x<script>alert(1)</script>",
            actor="<img src=x onerror=alert(2)>@evil.example",
            target="</li><script>alert(3)</script>",
        )
    from sqlalchemy import update

    from pyexchangeserver.store import User

    with session_scope(admin.harness.factory) as session:
        session.execute(
            update(User)
            .where(User.id == admin.user.user_id)
            .values(display_name="<b onmouseover=alert(4)>Eve</b>")
        )
    text = await (await admin.browser.get("/admin")).text()
    for raw in ("<script>alert", "<img src=x", "<b onmouseover"):
        assert raw not in text, raw
    assert "&lt;script&gt;alert(1)" in text
    assert_clean_markup(text)
    tree = lxml_html.fromstring(text)
    assert not tree.xpath("//main//script") and not tree.xpath("//main//img[@onerror]")


async def test_an_htmx_request_gets_the_fragment_not_a_document(make_web: WebFactory) -> None:
    admin = await _elevated(make_web)
    unbuilt = [panel for panel in PANELS if panel.slug not in BUILT]
    path = unbuilt[0].path if unbuilt else "/admin/health"
    response = await admin.browser.get(path, headers={"HX-Request": "true"})
    text = await response.text()
    assert response.status == 200 and "<html" not in text
    assert not unbuilt or "Not built yet" in text
    assert response.headers["Cache-Control"] == "no-store"
    assert "frame-src 'none'" in response.headers["Content-Security-Policy"]


async def test_a_page_in_the_shell_is_still_behind_the_gate(make_web: WebFactory) -> None:
    harness = await make_web()
    for panel in PANELS:
        assert (await harness.client.get(panel.path)).status == 404
    admin = await make_admin(make_web)
    for panel in PANELS:
        response = await admin.browser.get(panel.path, allow_redirects=False)
        assert response.status == 303 and "elevate" in response.headers["Location"]


# -- the dev seed -----------------------------------------------------------------------------


def test_the_dev_seed_makes_the_first_account_the_admin_only(tmp_path: Path) -> None:
    from pyexchangeserver.adminops import roles
    from pyexchangeserver.store import (
        create_db_engine,
        create_session_factory,
        create_user,
        init_schema,
    )
    from pyexchangeserver.web import dev as web_dev

    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'seed.db'}")
    try:
        init_schema(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            for address, peer in (
                ("alice@example.invalid", "bob@example.invalid"),
                ("bob@example.invalid", "alice@example.invalid"),
            ):
                user = create_user(session, address, "pw")
                session.flush()
                assert user.mailbox is not None
                web_dev.seed_all(session, user.mailbox, address=address, peer=peer)
        with session_scope(factory) as session:
            assert [u.primary_address for u in roles.list_admins(session)] == [
                "alice@example.invalid"
            ]
    finally:
        engine.dispose()


def test_the_dev_script_names_the_admin_account() -> None:
    script = (Path(__file__).resolve().parents[3] / "scripts" / "web_dev_instance.py").read_text(
        encoding="utf-8"
    )
    assert "is the admin" in script and "web_dev_totp.py enable" in script


@pytest.mark.parametrize("name", ["admin.css", "admin.js"])
def test_the_static_files_exist(name: str) -> None:
    folder = "css" if name.endswith(".css") else "js"
    assert (STATIC_ROOT / folder / name).is_file()
