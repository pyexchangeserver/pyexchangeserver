"""A service shutdown wakes every long-poll instead of waiting them out.

On SIGTERM aiohttp stops listening, runs the app's ``on_shutdown`` hooks and then
waits ``shutdown_timeout`` for in-flight handlers before cancelling them. An EAS
Ping (up to an hour) and an EWS GetStreamingEvents (up to 30 minutes) never finish
by themselves, so the service used to sit out the whole window until systemd
SIGKILLed it, and the clients saw 502s. The ``on_shutdown`` hooks now answer them
the way their own timeout would: Ping with its heartbeat-expired Status 1, streaming
with its ``ConnectionStatus`` Closed chunk.

These tests drive the exact app ``main()`` hands to ``web.run_app`` and trigger the
shutdown the way the runner does (``TestServer.close`` -> ``runner.cleanup``).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from xml.etree.ElementTree import Element, fromstring

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.notify import NotificationBus
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations import notification as notif_ops
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    session_scope,
)

#: The budget the task sets: both long-polls must be answered well inside it.
PROMPT = 5.0

Served = tuple[sessionmaker[Session], TestClient, TestServer, web.Application, dict[str, Any]]


def _lname(element: Element) -> str:
    return element.tag.rsplit("}", 1)[-1]


def _find(element: Element, name: str) -> Element | None:
    return next((e for e in element.iter() if _lname(e) == name), None)


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[Served]:
    """The app ``main()`` serves (EAS + Autodiscover + EWS), plus ``run_app``'s kwargs."""
    url = f"sqlite+pysqlite:///{tmp_path / 'main.db'}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    captured: list[tuple[web.Application, dict[str, Any]]] = []
    monkeypatch.setattr(server_main.web, "run_app", lambda app, **kw: captured.append((app, kw)))
    assert server_main.main([]) == 0
    ((app, run_kwargs),) = captured
    app.on_startup.clear()  # nothing binds the SMTP listeners here
    factory = create_session_factory(create_db_engine(url))
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    server = TestServer(app)
    client = TestClient(server)
    await client.start_server()
    try:
        yield factory, client, server, app, run_kwargs
    finally:
        await client.close()


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert fid is not None
        return str(fid)


async def _primed_eas(client: TestClient, fid: str) -> EasClient:
    eas = EasClient(client, username="alice@example.com", password="pw")
    await eas.folder_sync("0")
    sync = await eas.sync(fid, "0")
    key = sync.find("SyncKey")
    assert key is not None and key.text
    await eas.sync_poll(fid, key.text, body_type=1)
    return eas


async def _open_stream(client: TestClient, ews: EwsClient) -> Any:
    """Subscribe (streaming) and open a 30-minute GetStreamingEvents connection."""
    subscribed = await ews.call(
        "<m:Subscribe>"
        '<m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
        "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"
        "</m:StreamingSubscriptionRequest>"
        "</m:Subscribe>"
    )
    node = _find(subscribed, "SubscriptionId")
    assert node is not None and node.text
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    body = (
        "<m:GetStreamingEvents>"
        f"<m:SubscriptionIds><t:SubscriptionId>{node.text}</t:SubscriptionId></m:SubscriptionIds>"
        "<m:ConnectionTimeout>30</m:ConnectionTimeout>"
        "</m:GetStreamingEvents>"
    )
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope(body).encode("utf-8"),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )
    assert response.status == 200  # headers in: the long-poll is open
    return response


def _envelopes(payload: bytes) -> list[Element]:
    text = payload.decode("utf-8")
    parts = [p for p in text.split('<?xml version="1.0" encoding="utf-8"?>') if p.strip()]
    return [fromstring(p) for p in parts]


async def test_shutdown_answers_an_open_ping_and_an_open_stream_promptly(
    served: Served,
) -> None:
    factory, client, server, _app, _kw = served
    fid = _inbox_fid(factory)
    eas = await _primed_eas(client, fid)
    ews = EwsClient(client, username="alice@example.com", password="pw")

    ping = asyncio.create_task(eas.ping((fid, "Email"), heartbeat=3000))
    stream_response = await _open_stream(client, ews)
    stream = asyncio.create_task(stream_response.read())
    await asyncio.sleep(0.5)  # let the Ping reach its wait and the stream its first poll
    assert not ping.done() and not stream.done(), "both long-polls must be holding open"

    loop = asyncio.get_running_loop()
    started = loop.time()
    await asyncio.wait_for(server.close(), PROMPT)  # runner.cleanup(): what SIGTERM triggers
    ping_response = await asyncio.wait_for(ping, PROMPT)
    stream_body = await asyncio.wait_for(stream, PROMPT)
    assert loop.time() - started < PROMPT

    # Ping: the normal heartbeat-expired answer ([MS-ASCMD] 2.2.3.177.11 Status 1).
    status = ping_response.find("Status")
    assert status is not None and status.text == "1"
    # Streaming: the ConnectionTimeout close chunk ([MS-OXWSNTIF] ConnectionStatusType).
    docs = _envelopes(stream_body)
    assert docs, "the stream must end with a well-formed envelope"
    last = docs[-1]
    closing = _find(last, "ConnectionStatus")
    assert closing is not None and closing.text == "Closed"
    assert _find(last, "Notification") is None
    for doc in docs[:-1]:  # everything before it is an ordinary keep-alive
        status_node = _find(doc, "ConnectionStatus")
        assert status_node is not None and status_node.text == "OK"


async def test_requests_arriving_during_shutdown_do_not_hold_open(
    served: Served,
) -> None:
    """A long-poll that starts after the shutdown hooks ran (a request already
    accepted on a kept-alive connection) must answer at once, not wait."""
    factory, client, _server, app, _kw = served
    fid = _inbox_fid(factory)
    eas = await _primed_eas(client, fid)
    ews = EwsClient(client, username="alice@example.com", password="pw")
    await app.shutdown()  # runs the on_shutdown hooks only; the server keeps serving

    ping = await asyncio.wait_for(eas.ping((fid, "Email"), heartbeat=3000), PROMPT)
    status = ping.find("Status")
    assert status is not None and status.text == "1"

    response = await asyncio.wait_for(_open_stream(client, ews), PROMPT)
    docs = _envelopes(await asyncio.wait_for(response.read(), PROMPT))
    closing = _find(docs[-1], "ConnectionStatus")
    assert closing is not None and closing.text == "Closed"


async def test_run_app_backstop_is_shorter_than_systemd_kill(served: Served) -> None:
    """Whatever handler is still running (a long upload, a stuck DB call) is waited
    for only briefly: the aiohttp default (60 s, twice) outlasts systemd's 90 s."""
    _factory, _client, _server, _app, run_kwargs = served
    assert 0 < run_kwargs["shutdown_timeout"] <= 15


def test_bus_shutdown_wakes_current_waiters_and_flags_closing() -> None:
    async def scenario() -> tuple[bool, bool, bool]:
        bus = NotificationBus()
        assert not bus.closing
        waiter = asyncio.create_task(bus.wait([(1, 2)], timeout=60))
        await asyncio.sleep(0)  # let it subscribe
        bus.shutdown()
        woken = await asyncio.wait_for(waiter, 1)
        return woken, bus.closing, not bus._waiters  # noqa: SLF001

    woken, closing, cleaned_up = asyncio.run(scenario())
    assert woken and closing and cleaned_up


def test_streaming_shutdown_event_is_registered_on_the_app() -> None:
    # The hook lives on the app, so one shutdown reaches every open stream.
    app = web.Application()
    from pyexchangeserver.ews.transport import add_ews_routes

    add_ews_routes(app, sessionmaker())
    assert notif_ops.STREAMING_SHUTDOWN_KEY in app
    assert len(app.on_shutdown) == 1
