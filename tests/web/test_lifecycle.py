"""The web listener's life inside ``__main__``: off/on, binding, shutdown order, lazy import."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.config import Config
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.httpguard import HttpAuthGuard
from pyexchangeserver.web import build_web_app

from .harness import WebFactory, add_session, dev_config

REPO = Path(__file__).resolve().parents[2]


def _run_main(tmp_path: Path, env: dict[str, str]) -> set[str]:
    """Run ``main()`` in a fresh interpreter (``run_app`` stubbed) and return the imported
    ``pyexchangeserver.web*`` modules."""
    script = textwrap.dedent(
        """
        import sys
        from pyexchangeserver import __main__ as m
        m.web.run_app = lambda *a, **k: None
        assert m.main([]) == 0
        print("\\n".join(sorted(n for n in sys.modules if n.startswith("pyexchangeserver.web"))))
        """
    )
    base = {
        "PATH": "/usr/bin:/bin",
        **({"SYSTEMROOT": os.environ["SYSTEMROOT"]} if "SYSTEMROOT" in os.environ else {}),
        "PYEXCHANGE_DATABASE_URL": f"sqlite+pysqlite:///{tmp_path / 'm.db'}",
    }
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        env={**base, **env},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return {line for line in result.stdout.splitlines() if line}


def test_no_web_module_is_imported_while_the_port_is_unset(tmp_path: Path) -> None:
    assert _run_main(tmp_path, {}) == set()


def test_the_web_package_is_imported_when_the_port_is_set(tmp_path: Path) -> None:
    modules = _run_main(
        tmp_path,
        {
            "PYEXCHANGE_WEB_PORT": "18444",
            "PYEXCHANGE_WEB_HOST": "127.0.0.1",
            "PYEXCHANGE_WEB_ORIGIN": "http://127.0.0.1:18444",
            "PYEXCHANGE_WEB_DEV": "1",
        },
    )
    assert "pyexchangeserver.web" in modules and "pyexchangeserver.web.core.app" in modules


def _main_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **env: str) -> web.Application:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", f"sqlite+pysqlite:///{tmp_path / 'm.db'}")
    for name, value in env.items():
        monkeypatch.setenv(f"PYEXCHANGE_{name}", value)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[web.Application] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **_kw: captured.append(app))
    assert server_main.main([]) == 0
    return captured[0]


def test_main_logs_that_the_web_ui_is_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver")
    app = _main_app(monkeypatch, tmp_path)
    assert [m for m in (r.getMessage() for r in caplog.records) if m.startswith("web UI")] == [
        "web UI off (PYEXCHANGE_WEB_PORT unset)"
    ]
    assert not any("web_runner" in str(k) for k in app)


def test_main_logs_the_web_ui_address_and_hooks_it_into_the_lifecycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver")
    plain = _main_app(monkeypatch, tmp_path)
    app = _main_app(
        monkeypatch,
        tmp_path,
        WEB_PORT="18444",
        WEB_HOST="127.0.0.1",
        WEB_ORIGIN="http://127.0.0.1:18444",
        WEB_DEV="1",
    )
    lines = [m for m in (r.getMessage() for r in caplog.records) if m.startswith("web UI on")]
    assert lines == ["web UI on: http://127.0.0.1:18444, origin http://127.0.0.1:18444"]
    assert len(app.on_startup) == len(plain.on_startup) + 1
    assert len(app.on_shutdown) == len(plain.on_shutdown) + 1
    # The web UI adds its listener's cleanup. The read engine's is there with the web UI off too
    # (EAS reads through it as well), and it runs last, after the listener's.
    assert len(app.on_cleanup) == len(plain.on_cleanup) + 1
    assert [getattr(c, "__qualname__", "") for c in app.on_cleanup][-2:] == [
        "_attach_web_listener.<locals>.on_cleanup",
        "main.<locals>.dispose_read_engine",
    ]
    assert getattr(plain.on_cleanup[-1], "__qualname__", "") == "main.<locals>.dispose_read_engine"


async def _served(
    make_web: WebFactory, config: Config
) -> tuple[web.Application, web.Application, dict[str, str]]:
    """The web app, an empty main app, and the headers of a signed-in browser."""
    harness = await make_web()
    assert harness.user is not None
    cookie = add_session(harness.factory, harness.user).cookie_value
    web_app = build_web_app(
        harness.factory,
        harness.read_factory,
        bus=NotificationBus(),
        guard=HttpAuthGuard(),
        rspamd=None,
        config=config,
    )
    return web_app, web.Application(), {"Cookie": f"{harness.names.session}={cookie}"}


async def test_the_listener_starts_with_the_main_app_and_stops_with_it(
    make_web: WebFactory,
) -> None:
    config = dev_config(web_port=0)
    web_app, main_app, headers = await _served(make_web, config)
    server_main._attach_web_listener(main_app, web_app, config, None)
    runner = web.AppRunner(main_app)
    await runner.setup()  # runs the main app's on_startup: the web listener binds here
    address = main_app[server_main.WEB_RUNNER_KEY].addresses[0]
    base = f"http://127.0.0.1:{address[1]}"
    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.get(f"{base}/") as response:
            assert response.status == 200
            assert "Your apps" in await response.text()
        async with session.get(f"{base}/signin", allow_redirects=False) as response:
            assert response.status == 303  # signed in: on to the launcher
    await runner.cleanup()
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", address[1]), timeout=1).close()


async def test_a_bind_failure_aborts_startup(make_web: WebFactory) -> None:
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        config = dev_config(web_port=taken.getsockname()[1])
        web_app, main_app, _headers = await _served(make_web, config)
        server_main._attach_web_listener(main_app, web_app, config, None)
        runner = web.AppRunner(main_app)
        with pytest.raises(OSError):
            await runner.setup()
        await runner.cleanup()  # and what was half-built is still cleaned up


async def test_a_held_web_request_ends_before_the_main_shutdown_completes(
    make_web: WebFactory,
) -> None:
    """Shutdown order: the web listener closes and the web app's own shutdown hooks
    run (a live stream ends) in the main app's ``on_shutdown``, ahead of its drain."""
    config = dev_config(web_port=0)
    web_app, main_app, headers = await _served(make_web, config)
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold(_request: web.Request) -> web.Response:
        started.set()
        await asyncio.wait_for(release.wait(), 30)
        return web.Response(text="finished")

    async def end_holds(_app: web.Application) -> None:
        release.set()

    web_app.router.add_get("/hold", hold)
    web_app.on_shutdown.append(end_holds)
    server_main._attach_web_listener(main_app, web_app, config, None)
    order: list[str] = []
    web_port: list[int] = []

    async def after_web_shutdown(_app: web.Application) -> None:
        # Appended after the web hook: by now the web listener must be closed.
        try:
            socket.create_connection(("127.0.0.1", web_port[0]), timeout=1).close()
            order.append("web listener still open")
        except OSError:
            order.append("web listener closed")

    main_app.on_shutdown.append(after_web_shutdown)
    runner = web.AppRunner(main_app)
    await runner.setup()
    web_port.append(main_app[server_main.WEB_RUNNER_KEY].addresses[0][1])
    async with aiohttp.ClientSession(headers=headers) as session:

        async def get_held() -> str:
            async with session.get(f"http://127.0.0.1:{web_port[0]}/hold") as response:
                return await response.text()

        held = asyncio.create_task(get_held())
        await asyncio.wait_for(started.wait(), 5)
        assert not held.done()
        await asyncio.wait_for(runner.cleanup(), 20)
        assert held.done(), "the held request must have ended by the time shutdown completed"
        assert await held == "finished"
    assert order == ["web listener closed"]
