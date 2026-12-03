"""``GET /live``: the Server-Sent Events stream of one tab."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from email.message import EmailMessage
from pathlib import Path

import pytest
from aiohttp import ClientResponse, ClientSession
from sqlalchemy import select

from inprocess_server import Account, InProcessServer
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.items import encode_item_id
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
    WebSession,
    current_watermark,
    session_scope,
)
from pyexchangeserver.web.core.app import LIVE_KEY
from pyexchangeserver.web.core.live import (
    HEARTBEAT_SECONDS,
    MAX_STREAMS_PER_SESSION,
    MAX_STREAMS_PER_USER,
    SESSION_CHECK_SECONDS,
    THROTTLE_SECONDS,
    LiveStreams,
)

from .harness import WebFactory, WebHarness

FAST = {"throttle": 0.4, "heartbeat": 5.0, "session_check": 5.0}


class StreamEndedError(Exception):
    """The server ended the stream."""


async def frame(response: ClientResponse, timeout: float = 3.0) -> tuple[str, str]:
    """The next frame as ``(event, data)``; a comment line (heartbeat) is ``("heartbeat", "")``."""
    lines: list[str] = []
    while True:
        raw = await asyncio.wait_for(response.content.readline(), timeout)
        if raw == b"":
            raise StreamEndedError
        line = raw.decode().rstrip("\n")
        if line == "":
            break
        lines.append(line)
    if all(line.startswith(":") for line in lines):
        return "heartbeat", ""
    event = next(line[7:] for line in lines if line.startswith("event: "))
    data = next(line[6:] for line in lines if line.startswith("data: "))
    return event, data


async def ended(response: ClientResponse, timeout: float = 3.0) -> list[tuple[str, str]]:
    """Every frame until the stream ends."""
    seen: list[tuple[str, str]] = []
    try:
        while True:
            seen.append(await frame(response, timeout))
    except StreamEndedError:
        return seen


def tune(harness: WebHarness, **timings: float) -> LiveStreams:
    live = harness.app[LIVE_KEY]
    for name, value in {**FAST, **timings}.items():
        setattr(live, name, value)
    return live


def mail(subject: str = "hello") -> bytes:
    message = EmailMessage()
    message["From"] = "bob@example.net"
    message["To"] = "alice@example.invalid"
    message["Subject"] = subject
    message.set_content("hi")
    return message.as_bytes()


def write_to(harness: WebHarness, *, subject: str = "hello") -> int:
    """What another front end does: a committed change to the mailbox. Returns its mid."""
    assert harness.user is not None
    with session_scope(harness.factory) as session:
        mailbox = session.get(Mailbox, harness.user.mailbox_id)
        assert mailbox is not None
        return deliver(session, mailbox, mail(subject)).mid


def watermark(harness: WebHarness) -> int:
    assert harness.user is not None
    with session_scope(harness.factory) as session:
        return current_watermark(session, harness.user.mailbox_id)


async def open_stream(browser: ClientSession | WebHarness) -> ClientResponse:
    client = browser.client if isinstance(browser, WebHarness) else browser
    response = await client.get("/live", headers={"Accept": "text/event-stream"})
    assert response.status == 200
    return response


# --------------------------------------------------------------------------------------------
# What a stream says
# --------------------------------------------------------------------------------------------


async def test_a_stream_opens_with_the_watermark_and_the_event_stream_headers(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    tune(harness)
    response = await open_stream(harness)
    assert response.headers["Content-Type"].startswith("text/event-stream")
    assert response.headers["X-Accel-Buffering"] == "no"
    assert response.headers["Cache-Control"] == "no-store"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    assert await frame(response) == ("watermark", str(watermark(harness)))
    response.close()


async def test_a_write_in_another_session_wakes_the_stream_within_a_second(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    tune(harness)
    response = await open_stream(harness)
    first = await frame(response)
    started = time.monotonic()
    await asyncio.to_thread(write_to, harness)
    event, data = await frame(response, timeout=1.0)
    assert event == "changed"
    assert int(data) > int(first[1]) and int(data) == watermark(harness)
    assert time.monotonic() - started < 1.0
    response.close()


async def test_a_change_to_another_mailbox_does_not_wake_the_stream(make_web: WebFactory) -> None:
    harness = await make_web()
    tune(harness)
    bob = harness.add_user("bob@example.invalid")
    response = await open_stream(harness)
    await frame(response)

    def write_to_bob() -> None:
        with session_scope(harness.factory) as session:
            mailbox = session.get(Mailbox, bob.mailbox_id)
            assert mailbox is not None
            deliver(session, mailbox, mail("for bob"))

    await asyncio.to_thread(write_to_bob)
    with pytest.raises(TimeoutError):
        await frame(response, timeout=0.6)
    response.close()


async def test_a_change_between_subscribing_and_the_first_wait_is_not_lost(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subscription opens BEFORE the watermark is read: a commit in between still wakes it."""
    harness = await make_web()
    live = tune(harness)
    real_read = live.dbwork.read
    calls = 0

    async def read_after_a_commit(fn, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        nonlocal calls
        result = await real_read(fn, *args, **kwargs)
        if fn is current_watermark:
            calls += 1
            if calls == 1:  # the new stream's watermark read: a commit lands right after it
                await asyncio.to_thread(write_to, harness)
        return result

    monkeypatch.setattr(live.dbwork, "read", read_after_a_commit)
    response = await open_stream(harness)
    start = await frame(response)
    changed = await frame(response, timeout=1.0)
    assert start[0] == "watermark" and changed[0] == "changed"
    assert int(changed[1]) > int(start[1])
    response.close()


# --------------------------------------------------------------------------------------------
# Throttling and the heartbeat
# --------------------------------------------------------------------------------------------


async def test_events_are_throttled_leading_and_trailing(make_web: WebFactory) -> None:
    harness = await make_web()
    tune(harness, throttle=1.0)
    response = await open_stream(harness)
    await frame(response)

    await asyncio.to_thread(write_to, harness, subject="one")
    leading = await frame(response, timeout=0.5)  # the first change goes out at once
    assert leading[0] == "changed"

    await asyncio.to_thread(write_to, harness, subject="two")
    await asyncio.to_thread(write_to, harness, subject="three")
    with pytest.raises(TimeoutError):
        await frame(response, timeout=0.4)  # still inside the window: held
    trailing = await frame(response, timeout=1.5)  # ... then ONE event for both
    assert trailing == ("changed", str(watermark(harness)))
    with pytest.raises(TimeoutError):
        await frame(response, timeout=1.3)  # nothing more to say
    response.close()


async def test_a_quiet_stream_gets_a_heartbeat_comment(make_web: WebFactory) -> None:
    harness = await make_web()
    tune(harness, heartbeat=0.25)
    response = await open_stream(harness)
    await frame(response)
    assert await frame(response, timeout=1.0) == ("heartbeat", "")
    assert await frame(response, timeout=1.0) == ("heartbeat", "")
    response.close()


def test_the_production_timings_are_the_specs() -> None:
    assert THROTTLE_SECONDS == 3.0
    assert HEARTBEAT_SECONDS == 25.0  # under BunkerWeb's 300 s read timeout
    assert MAX_STREAMS_PER_SESSION == 5
    assert MAX_STREAMS_PER_USER == 10
    assert SESSION_CHECK_SECONDS > 0


# --------------------------------------------------------------------------------------------
# Shutdown
# --------------------------------------------------------------------------------------------


async def test_bus_shutdown_ends_open_streams_and_refuses_new_ones(make_web: WebFactory) -> None:
    harness = await make_web()
    tune(harness)
    response = await open_stream(harness)
    await frame(response)
    harness.bus.shutdown()  # wakes waiters once; the loop checks ``closing`` before waiting again
    assert await ended(response) == []
    refused = await harness.client.get("/live")
    assert refused.status == 503
    assert refused.headers["Retry-After"] == "60"


async def test_the_web_apps_own_shutdown_ends_open_streams(make_web: WebFactory) -> None:
    harness = await make_web()
    live = tune(harness)
    response = await open_stream(harness)
    await frame(response)
    await harness.app.shutdown()  # the on_shutdown hooks, as the main app's shutdown runs them
    assert await ended(response) == []
    assert live.open_streams == 0
    assert (await harness.client.get("/live")).status == 503


async def test_a_closed_tab_frees_its_slot(make_web: WebFactory) -> None:
    harness = await make_web()
    live = tune(harness, heartbeat=0.1)
    response = await open_stream(harness)
    await frame(response)
    assert live.open_streams == 1
    response.close()
    deadline = time.monotonic() + 3
    while live.open_streams and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert live.open_streams == 0


# --------------------------------------------------------------------------------------------
# Limits
# --------------------------------------------------------------------------------------------


async def test_a_sixth_stream_of_one_session_ends_the_oldest(make_web: WebFactory) -> None:
    harness = await make_web()
    live = tune(harness)
    streams = [await open_stream(harness) for _ in range(5)]
    for stream in streams:
        await frame(stream)
    assert live.open_streams == 5
    sixth = await open_stream(harness)
    assert await frame(sixth) == ("watermark", str(watermark(harness)))
    # the oldest is told it was pushed out, then ends; the other four carry on
    assert await ended(streams[0]) == [("superseded", "")]
    assert live.open_streams == 5
    await asyncio.to_thread(write_to, harness)
    for stream in (*streams[1:], sixth):
        assert (await frame(stream, timeout=1.0))[0] == "changed"
    for stream in (*streams[1:], sixth):
        stream.close()


async def test_another_sessions_streams_are_not_counted_against_the_limit(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    live = tune(harness)
    other = harness.browser(harness.user)
    mine = [await open_stream(harness) for _ in range(5)]
    theirs = await open_stream(other)
    for stream in mine:
        await frame(stream)
    assert live.open_streams == 6
    with pytest.raises(TimeoutError):
        await frame(mine[0], timeout=0.3)  # nobody was pushed out
    for stream in (*mine, theirs):
        stream.close()


async def test_over_the_global_cap_a_stream_is_refused_with_503(make_web: WebFactory) -> None:
    harness = await make_web()
    live = tune(harness)
    live.max_streams = 2
    first = await open_stream(harness)
    second = await open_stream(harness)
    refused = await harness.client.get("/live")
    assert refused.status == 503
    assert refused.headers["Retry-After"] == "60"
    assert live.open_streams == 2
    await frame(first)
    with pytest.raises(TimeoutError):
        await frame(first, timeout=0.3)  # a refused request ended nobody's stream
    first.close()
    second.close()
    deadline = time.monotonic() + 3
    while live.open_streams and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    assert (await harness.client.get("/live")).status == 200  # room again


async def test_a_users_streams_across_sessions_are_capped_and_the_oldest_goes(
    make_web: WebFactory,
) -> None:
    """Audit A6: forty sessions of one user must not take the global slots."""
    harness = await make_web()
    live = tune(harness)
    assert harness.user is not None
    browsers = [harness.browser(harness.user) for _ in range(40)]
    streams = [await open_stream(browser) for browser in browsers]
    assert live.open_streams == MAX_STREAMS_PER_USER == live.streams_of_user(harness.user.user_id)
    # the first thirty were told they were pushed out and ended; the last ten carry on
    for old in streams[: 40 - MAX_STREAMS_PER_USER]:
        assert (await ended(old))[-1] == ("superseded", "")
    with pytest.raises(TimeoutError):
        await frame(streams[-1], timeout=0.3)
        await frame(streams[-1], timeout=0.3)  # (the first frame is the watermark)
    for stream in streams[40 - MAX_STREAMS_PER_USER :]:
        stream.close()


async def test_one_users_streams_do_not_push_out_another_users(make_web: WebFactory) -> None:
    harness = await make_web()
    live = tune(harness)
    bob = harness.add_user("bob@example.invalid")
    mine = [await open_stream(harness.browser(harness.user)) for _ in range(MAX_STREAMS_PER_USER)]
    his = [await open_stream(harness.browser(bob)) for _ in range(MAX_STREAMS_PER_USER)]
    assert live.open_streams == 2 * MAX_STREAMS_PER_USER
    assert live.streams_of_user(bob.user_id) == MAX_STREAMS_PER_USER
    with pytest.raises(TimeoutError):
        await frame(mine[0], timeout=0.3)
        await frame(mine[0], timeout=0.3)  # nobody was pushed out
    for stream in (*mine, *his):
        stream.close()


async def test_the_per_user_eviction_counts_against_the_global_cap_like_the_per_session_one(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    live = tune(harness)
    live.per_user = 2
    live.max_streams = 2
    first = await open_stream(harness.browser(harness.user))
    second = await open_stream(harness.browser(harness.user))
    third = await open_stream(harness.browser(harness.user))  # evicts the user's oldest: still 2
    assert live.open_streams == 2
    assert (await ended(first))[-1] == ("superseded", "")
    bob = harness.add_user("bob@example.invalid")
    refused = await harness.browser(bob).get("/live")  # a different user: the global cap is full
    assert refused.status == 503
    for stream in (second, third):
        stream.close()


async def test_a_sixth_stream_replaces_the_oldest_even_at_the_global_cap(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    live = tune(harness)
    live.max_streams = 5
    streams = [await open_stream(harness) for _ in range(5)]
    sixth = await open_stream(harness)  # evicts the oldest, so the cap still holds
    assert live.open_streams == 5
    assert await ended(streams[0]) == [("watermark", str(watermark(harness))), ("superseded", "")]
    for stream in (*streams[1:], sixth):
        stream.close()


# --------------------------------------------------------------------------------------------
# The session
# --------------------------------------------------------------------------------------------


async def test_a_stream_ends_when_its_session_does_and_the_next_connect_gets_401(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    tune(harness, session_check=0.2)
    browser = harness.browser(harness.user)
    response = await open_stream(browser)
    await frame(response)

    def sign_out_elsewhere() -> None:  # e.g. Settings -> Signed-in browsers, or the admin CLI
        with session_scope(harness.factory) as session:
            for row in session.scalars(select(WebSession)).all():
                session.delete(row)

    await asyncio.to_thread(sign_out_elsewhere)
    assert await ended(response) == []
    again = await browser.get("/live", headers={"Accept": "text/event-stream"})
    assert again.status == 401
    assert "Location" not in again.headers


async def test_a_stream_ends_when_the_password_changes(make_web: WebFactory) -> None:
    harness = await make_web()
    tune(harness, session_check=0.2)
    response = await open_stream(harness)
    await frame(response)
    assert harness.user is not None
    user_id = harness.user.user_id

    def change_password() -> None:
        from pyexchangeserver.store import User

        with session_scope(harness.factory) as session:
            user = session.get(User, user_id)
            assert user is not None
            user.password_hash = user.password_hash + "x"

    await asyncio.to_thread(change_password)
    assert await ended(response) == []


async def test_without_a_session_the_stream_answers_401_not_a_redirect(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    anonymous = harness.browser()
    for headers in ({"Accept": "text/event-stream"}, {"HX-Request": "true"}, {}):
        response = await anonymous.get("/live", headers=headers, allow_redirects=False)
        assert response.status == 401, headers
        assert "Location" not in response.headers


async def test_a_stale_cookie_is_cleared_with_the_401(make_web: WebFactory) -> None:
    harness = await make_web(signed_in=False)
    stale = ClientSession(
        base_url=str(harness.client.make_url("/")), cookies={harness.names.session: "x" * 43}
    )
    try:
        response = await stale.get("/live", allow_redirects=False)
        assert response.status == 401
        assert harness.names.session in response.cookies
    finally:
        await stale.close()


async def test_head_does_not_open_a_stream(make_web: WebFactory) -> None:
    harness = await make_web()
    live = tune(harness)
    response = await harness.client.head("/live")
    assert response.status == 405
    assert live.open_streams == 0
    routes = [
        r for r in harness.app.router.routes() if r.resource and r.resource.canonical == "/live"
    ]
    assert [r.method for r in routes] == ["GET"]


async def test_the_access_log_line_names_the_route_not_the_user_agent(
    make_web: WebFactory, access_lines: Callable[[], list[str]]
) -> None:
    harness = await make_web()
    tune(harness)
    response = await open_stream(harness)
    await frame(response)
    response.close()
    await asyncio.sleep(0.1)
    harness.bus.shutdown()
    deadline = time.monotonic() + 3
    while not any("route=/live " in line for line in access_lines()) and (
        time.monotonic() < deadline
    ):
        await asyncio.sleep(0.05)
    lines = [line for line in access_lines() if "route=/live " in line]
    assert lines and "proto=WEB" in lines[0] and "method=GET" in lines[0]


# --------------------------------------------------------------------------------------------
# Writes by the EAS and EWS test clients wake it
# --------------------------------------------------------------------------------------------

ALICE = Account("alice@example.com")


async def _sign_in(client, server: InProcessServer) -> None:  # noqa: ANN001
    assert server.web_origin is not None
    form = await (await client.get("/signin")).text()
    token = re.search(r'name="csrf_token" value="([0-9a-f]+)"', form)
    assert token
    response = await client.post(
        "/signin",
        data={"csrf_token": token.group(1), "username": ALICE.address, "password": ALICE.password},
        headers={"Origin": server.web_origin},
        allow_redirects=False,
    )
    assert response.status == 303


def _alice_inbox(server: InProcessServer) -> tuple[int, int, int]:
    """``(mailbox id, inbox fid, mid)`` after one message was delivered to alice's Inbox."""
    with session_scope(server.factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        message = EmailMessage()
        message["From"] = "bob@example.net"
        message["To"] = ALICE.address
        message["Subject"] = "hello"
        message.set_content("hi")
        mid = deliver(session, mailbox, message.as_bytes()).mid
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert fid is not None
        return mailbox.id, fid, mid


async def test_an_eas_sync_change_and_an_ews_update_item_wake_the_stream(tmp_path: Path) -> None:
    async with InProcessServer(tmp_path, [ALICE], web=True) as server:
        mailbox_id, fid, mid = _alice_inbox(server)
        web = server.web_http()
        await _sign_in(web, server)
        assert server.web_app is not None
        live = server.web_app[LIVE_KEY]
        live.throttle = 0.3

        eas = EasClient(server.http(), username=ALICE.address, password=ALICE.password)
        await eas.folder_sync("0")
        key = _text(await eas.sync(str(fid), "0"), "SyncKey")
        synced = await eas.sync(str(fid), key, body_type=1)
        key = _text(synced, "SyncKey")

        response = await web.get("/live", headers={"Accept": "text/event-stream"})
        assert response.status == 200
        assert (await frame(response))[0] == "watermark"

        # the phone marks the message read (EAS Sync Change) ...
        change = Element("AirSync", "Commands")
        command = change.add(Element("AirSync", "Change"))
        command.add(Element("AirSync", "ServerId", text=str(mid)))
        command.add(Element("AirSync", "ApplicationData")).add(Element("Email", "Read", text="1"))
        await eas.sync(str(fid), key, commands=change, body_type=1)
        event, data = await frame(response, timeout=1.0)
        assert event == "changed"
        after_eas = int(data)

        # ... and the Mac marks it unread again (EWS UpdateItem)
        ews = EwsClient(server.http(), username=ALICE.address, password=ALICE.password)
        messages = await ews.update_item(
            encode_item_id(mailbox_id, mid), {"message:IsRead": "false"}
        )
        assert messages and messages[0].get("ResponseClass") == "Success"
        event, data = await frame(response, timeout=1.5)
        assert event == "changed" and int(data) > after_eas
        response.close()


def _text(element: Element, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


async def test_a_live_stream_does_not_hold_up_the_server_shutdown(tmp_path: Path) -> None:
    server = InProcessServer(tmp_path, [ALICE], web=True)
    async with server:
        _alice_inbox(server)
        web = server.web_http()
        await _sign_in(web, server)
        response = await web.get("/live")
        assert response.status == 200
        await frame(response)
        started = time.monotonic()
        assert server.web_app is not None
        await server.web_app.shutdown()
        assert time.monotonic() - started < 2
        assert await ended(response) == []
