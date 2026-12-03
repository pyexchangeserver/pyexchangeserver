"""Per-app hooks: one package, one stylesheet, one script and one seed function per app,
registered once, loaded only on the app's own pages."""

from __future__ import annotations

import ast
import importlib
import importlib.util
import sys
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest

from pyexchangeserver.store import (
    Item,
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.web import dev as web_dev
from pyexchangeserver.web.apps import ROUTE_BUILDERS, app_routes
from pyexchangeserver.web.apps.context import AppContext
from pyexchangeserver.web.core.app import ADMIN_GATE_KEY, DBWORK_KEY
from pyexchangeserver.web.core.components.shell import APPS
from pyexchangeserver.web.core.static import STATIC_ROOT, static_url

from .harness import WebFactory
from .helpers import parse

WEB_ROOT = Path(__file__).resolve().parents[2] / "src" / "pyexchangeserver" / "web"
SLUGS = [app.slug for app in APPS]


def _hrefs(text: str, tag: str, attribute: str) -> list[str]:
    tree = parse(text)
    return [str(v) for v in tree.xpath(f"//{tag}/@{attribute}")]


def test_the_registry_is_one_fixed_list_in_one_place() -> None:
    assert [name for name, _ in ROUTE_BUILDERS] == [
        "launcher",
        "mail",
        "calendar",
        "contacts",
        "reminders",
        "notes",
        "settings",
        "admin",
    ]


async def test_every_app_registers_its_routes_through_the_registry(make_web: WebFactory) -> None:
    harness = await make_web()
    context = AppContext(
        harness.app[DBWORK_KEY], harness.bus, harness.config, None, harness.app[ADMIN_GATE_KEY]
    )
    routes = app_routes(context)
    assert len({(r.method, r.path) for r in routes}) == len(routes), "a route is registered twice"
    paths = {r.path for r in routes if r.method == "GET"}
    assert {"/", *(app.href for app in APPS), "/settings"} <= paths
    # the app's own builder is where its routes come from
    for name, build in ROUTE_BUILDERS:
        built = build(context)
        assert built, name
        assert {(r.method, r.path) for r in built} <= {(r.method, r.path) for r in routes}


@pytest.mark.parametrize("slug", SLUGS)
def test_each_app_has_the_package_files_and_one_stylesheet_and_script(slug: str) -> None:
    package = WEB_ROOT / "apps" / slug
    for name in ("__init__.py", "routes.py", "views.py", "model.py"):
        assert (package / name).is_file(), f"{slug}/{name}"
    assert (STATIC_ROOT / "css" / f"{slug}.css").is_file()
    assert (STATIC_ROOT / "js" / f"{slug}.js").is_file()
    assert (WEB_ROOT / "dev" / f"{slug}.py").is_file()
    module = importlib.import_module(f"pyexchangeserver.web.apps.{slug}.routes")
    assert callable(module.routes)


@pytest.mark.parametrize("slug", SLUGS)
async def test_an_app_page_loads_its_own_css_and_js_and_nobody_elses(
    make_web: WebFactory, slug: str
) -> None:
    harness = await make_web()
    text = await (await harness.client.get(f"/{slug}")).text()
    sheets = _hrefs(text, "link", "href")
    scripts = _hrefs(text, "script", "src")
    assert static_url(f"css/{slug}.css") in sheets
    assert static_url(f"js/{slug}.js") in scripts
    for other in SLUGS:
        if other != slug:
            assert static_url(f"css/{other}.css") not in sheets
            assert static_url(f"js/{other}.js") not in scripts
    # the app's files come after the shared ones
    assert sheets.index(static_url(f"css/{slug}.css")) > sheets.index(static_url("css/shell.css"))
    assert scripts.index(static_url(f"js/{slug}.js")) > scripts.index(static_url("js/live.js"))


async def test_no_other_page_loads_an_apps_files(make_web: WebFactory) -> None:
    harness = await make_web()
    for path in ["/", "/settings", "/does-not-exist"]:
        text = await (await harness.client.get(path)).text()
        for slug in SLUGS:
            assert f"css/{slug}.css" not in text.replace(static_url(f"css/{slug}.css"), "")
            assert static_url(f"css/{slug}.css") not in text, (path, slug)
            assert static_url(f"js/{slug}.js") not in text, (path, slug)
    # an htmx fragment carries no stylesheet or script at all
    fragment = await (await harness.client.get("/mail", headers={"HX-Request": "true"})).text()
    assert "<link" not in fragment and "<script" not in fragment


async def test_only_an_app_page_connects_to_the_live_stream(make_web: WebFactory) -> None:
    harness = await make_web()
    for slug in SLUGS:
        body = parse(await (await harness.client.get(f"/{slug}")).text()).xpath("//body")[0]
        assert body.get("hx-ext") == "sse" and body.get("sse-connect") == "/live", slug
    for path in ("/", "/settings", "/does-not-exist"):
        body = parse(await (await harness.client.get(path)).text()).xpath("//body")[0]
        assert body.get("sse-connect") is None, path
    signin = await harness.browser().get("/signin")
    assert "sse-connect" not in await signin.text()


async def test_the_calendar_alone_loads_the_grid(make_web: WebFactory) -> None:
    harness = await make_web()
    for slug in SLUGS:
        text = await (await harness.client.get(f"/{slug}")).text()
        assert (static_url("css/grid.css") in text) is (slug == "calendar")


@pytest.mark.parametrize("slug", SLUGS)
def test_an_app_package_imports_nothing_from_another_app(slug: str) -> None:
    """So three lanes can work in parallel without touching one another's files."""
    package = WEB_ROOT / "apps" / slug
    others = {s for s in [*SLUGS, "settings"] if s != slug}
    for path in package.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [a.name for a in node.names]
                names = [("." * node.level) + n for n in names]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            for name in names:
                parts = name.lstrip(".").split(".")
                assert not (
                    "apps" in parts and any(p in others for p in parts[parts.index("apps") + 1 :])
                ), f"{path.name} imports another app: {name}"
                if name.startswith("..") and not name.startswith("..."):
                    assert parts[0] not in others, f"{path.name} imports another app: {name}"


# --------------------------------------------------------------------------------------------
# Dev-instance seeds
# --------------------------------------------------------------------------------------------


def test_one_seed_function_per_app_in_a_fixed_list() -> None:
    # the admin is no app tile but has a seed: it comes last
    assert [name for name, _ in web_dev.SEEDERS] == [*SLUGS, "admin"]
    for slug, seed in web_dev.SEEDERS:
        module = importlib.import_module(f"pyexchangeserver.web.dev.{slug}")
        assert seed is module.seed


def test_every_seed_function_runs_on_a_fresh_mailbox(tmp_path: Path) -> None:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'seed.db'}")
    try:
        init_schema(engine)
        factory = create_session_factory(engine)
        with session_scope(factory) as session:
            user = create_user(session, "alice@example.invalid", "pw")
            session.flush()
            assert user.mailbox is not None
            web_dev.seed_all(
                session, user.mailbox, address="alice@example.invalid", peer="bob@example.invalid"
            )
        with session_scope(factory) as session:
            subjects = {i.subject for i in session.query(Item).all()}
            # every lane seeds its own app; the two original mail messages are still there
            assert {"A second message", "Welcome to the dev instance"} <= subjects
            assert session.query(Mailbox).count() == 1
    finally:
        engine.dispose()


def _load_dev_script() -> ModuleType:
    script = Path(__file__).resolve().parents[2] / "scripts" / "web_dev_instance.py"
    spec = importlib.util.spec_from_file_location("web_dev_instance_for_seeds", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_dev_instance_calls_every_apps_seed_once_per_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _load_dev_script()
    calls: list[tuple[str, str, str]] = []

    def recorder(name: str):  # noqa: ANN202
        def seed(session, mailbox, *, address: str, peer: str) -> None:  # noqa: ANN001
            calls.append((name, address, peer))

        return seed

    monkeypatch.setattr(web_dev, "SEEDERS", tuple((slug, recorder(slug)) for slug in SLUGS))
    settings = script.Settings(directory=tmp_path / "dev")
    script.prepare_directory(settings.directory)
    script.seed(settings)
    first, second = script.USERS
    assert Counter(calls) == Counter(
        (slug, address, peer)
        for slug in SLUGS
        for address, peer in ((first, second), (second, first))
    )
