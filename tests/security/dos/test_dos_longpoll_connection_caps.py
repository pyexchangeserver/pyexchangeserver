"""One signed-in account can hold any number of long-poll connections.

Attacker: any account with valid credentials for its OWN mailbox (a test or family account),
through BunkerWeb. Every held long-poll is an open file of the ONE server process (the systemd
unit's soft ``LimitNOFILE`` is 1024, shared with the database, rspamd and every listener) and, for
EWS, a store read on the shared six-thread pool once a second.

* EWS: ``run_streaming_events`` / ``_serve_stream`` bound only a connection's DURATION (30 min);
  ``_open_streams`` is bookkeeping for the subscription pruner, never an admission check. The same
  subscription id (or none at all) can back any number of connections.
* EAS: ``PingRegistry.claim`` supersedes a Ping only within ONE device (user + DeviceId), and
  ``get_or_create_device`` mints a Device row for every new DeviceId, with no per-user quota. One
  FolderSync per fresh DeviceId makes it Ping-capable.
* The web's own live stream, by contrast, is capped (``LiveStreams._admit``: 5 per session, 10 per
  user, ``web_max_streams`` in all).

Secure behaviour asserted: of ``ATTACK_CONNECTIONS`` long-polls opened at once by one account, no
more than ``SANE_PER_USER_CAP`` are still held a moment later (the rest are refused -- ServerBusy /
503 / an immediate Status 1 -- or displace older ones). A Mac holds a handful of streams and an
iPhone one Ping per device, so the bound is generous.

The fix refuses the NEWEST long-poll over a cap and ends none: an EWS stream past
``MAX_STREAMS_PER_USER`` (one account) or ``MAX_STREAMS_TOTAL`` (all accounts) is answered 503 with
a ``Retry-After``, and so is the Ping of a device that holds none when its account's devices
already hold ``MAX_PINGS_PER_USER``. The tests after the two above hold what that must keep:
ordinary clients under the caps are admitted exactly as before; an account over its cap neither
takes a place from another account nor ends a stream or Ping of its own; a place is given back when
its holder ends, whichever way it ends. And what the fix adds beyond the caps (spec section 9.5,
"Found in Bundle 4"): an open stream checks its credentials again at every heartbeat, as a held
Ping does at each wake-up, and when they no longer sign in it ends with the ``Closed`` chunk -- the
client's ordinary reconnect, which draws the 401 -- while a stream whose credentials still pass
streams on.

The same function names a list: every pass of a stream derives the events of each subscription it
names (about 2 ms apiece), and each id was looked up with a query of its own. A request may now name
at most ``MAX_STREAMING_SUBSCRIPTION_IDS`` (repeats counted; the Mac names one): more is answered
with the one Error message ``ErrorExceededSubscriptionCount`` and nothing is served, on the long
poll and on the single-shot form alike; up to the cap the answers are as they were, and the named
subscriptions are read with one query per pass. ``GetEvents`` takes a single id and is untouched.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import Callable
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote
from xml.etree.ElementTree import Element as XmlElement
from xml.etree.ElementTree import fromstring
from xml.sax.saxutils import escape

import aiohttp
import pytest
from aiohttp.test_utils import TestClient
from sqlalchemy import event, select
from sqlalchemy.orm import Session

import schema_validation as sv
from inprocess_server import Account, InProcessServer
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas import ping as ping_module
from pyexchangeserver.eas.auth import AuthCache
from pyexchangeserver.eas.client import EasClient, EasClientError
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, WBXML_CONTENT_TYPE
from pyexchangeserver.eas.wbxml import Element, encode
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.errormessages import MESSAGE_TEXT
from pyexchangeserver.ews.operations import notification as notification_module
from pyexchangeserver.ews.soap import NS_M, NS_T, RequestHeader, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH
from pyexchangeserver.security import hash_password
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
    User,
    session_scope,
    user_by_address,
)

ATTACKER = "mallory@example.com"
PASSWORD = "pw"

#: How many long-polls the attacker opens at once (tens: the real limit is the 1024-file budget).
ATTACK_CONNECTIONS = 40
#: The most one account may hold. The web allows a user 10 live streams; a Mac keeps a handful.
SANE_PER_USER_CAP = 25


async def test_dos3_one_account_cannot_hold_unlimited_ews_streaming_connections(
    tmp_path: Path, monkeypatch
) -> None:
    """One account opens 40 ``GetStreamingEvents`` long-polls on one subscription: at most 25
    stay."""
    # A one-minute ConnectionTimeout lasts 8 s here, so nothing outlives the test by long.
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 8.0)
    async with InProcessServer(tmp_path, [Account(ATTACKER, PASSWORD)]) as server:
        client = server.http()
        ews = EwsClient(client, username=ATTACKER, password=PASSWORD)
        subscribed = await ews.call(
            '<m:Subscribe><m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
            "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"
            "</m:StreamingSubscriptionRequest></m:Subscribe>"
        )
        subscription = next(
            e.text for e in subscribed.iter() if e.tag.endswith("}SubscriptionId") and e.text
        )
        token = base64.b64encode(f"{ATTACKER}:{PASSWORD}".encode()).decode("ascii")
        request = build_request_envelope(
            "<m:GetStreamingEvents><m:SubscriptionIds>"
            f"<t:SubscriptionId>{subscription}</t:SubscriptionId>"
            "</m:SubscriptionIds><m:ConnectionTimeout>1</m:ConnectionTimeout></m:GetStreamingEvents>"
        ).encode("utf-8")
        headers = {"Authorization": f"Basic {token}", "Content-Type": "text/xml"}
        opened: list[aiohttp.ClientResponse] = []

        async def open_one() -> None:
            try:
                response = await client.post(EWS_PATH, data=request, headers=headers)
            except aiohttp.ClientError:
                return  # refused by hanging up
            if response.status != 200:
                response.close()
                return  # refused (503 and the like)
            try:
                first = await asyncio.wait_for(response.content.readany(), 10)
            except (aiohttp.ClientError, TimeoutError):
                response.close()
                return  # cut off before it began
            if b"<m:ConnectionStatus>OK</m:ConnectionStatus>" not in first:
                response.close()
                return  # refused with an error envelope (ServerBusy and the like)
            opened.append(response)

        attempts = [asyncio.create_task(open_one()) for _ in range(ATTACK_CONNECTIONS)]
        await asyncio.wait(attempts, timeout=20)
        for attempt in attempts:
            attempt.cancel()
        await asyncio.sleep(0.5)  # a cap that evicts the oldest stream has done so by now

        async def held(response: aiohttp.ClientResponse) -> bool:
            try:
                chunk = await asyncio.wait_for(response.content.readany(), 0.05)
            except TimeoutError:
                return True  # silent and not at EOF: still held open
            except aiohttp.ClientError:
                return False  # cut off (a cap that evicts the oldest stream)
            return bool(chunk) and b"Closed" not in chunk and b"Error" not in chunk

        still_held = sum([await held(response) for response in opened])
        for response in opened:
            response.close()

    assert still_held <= SANE_PER_USER_CAP, (
        f"{still_held} of {ATTACK_CONNECTIONS} concurrent GetStreamingEvents connections from ONE "
        f"signed-in account are held open (a sane per-user cap is {SANE_PER_USER_CAP}); every one "
        "is an open file of the single server process (soft limit 1024) and a store read per second"
    )


async def test_dos3_one_account_cannot_hold_unlimited_eas_pings(
    tmp_path: Path, monkeypatch
) -> None:
    """One account Pings under 40 fresh DeviceIds at once: at most 25 stay held."""
    # A Ping whose client has gone is noticed within this long (5 s in production).
    monkeypatch.setattr(ping_module, "CONNECTION_CHECK_INTERVAL", 0.2)
    async with InProcessServer(tmp_path, [Account(ATTACKER, PASSWORD)]) as server:
        client = server.http()
        with session_scope(server.factory) as session:
            mailbox = session.scalar(select(Mailbox))
            assert mailbox is not None
            inbox = session.scalar(
                select(Folder.fid).where(
                    Folder.mailbox_id == mailbox.id,
                    Folder.special_role == SpecialFolder.INBOX.value,
                )
            )
        assert inbox is not None

        devices: list[EasClient] = []
        for number in range(ATTACK_CONNECTIONS):
            device = EasClient(
                client, username=ATTACKER, password=PASSWORD, device_id=f"evil{number:03d}"
            )
            try:
                await device.folder_sync("0")  # mints the Device row and its hierarchy state
            except EasClientError:
                continue  # a per-user device quota would refuse here: that device cannot Ping
            devices.append(device)

        pings = [
            asyncio.create_task(device.ping((str(inbox), "Email"), heartbeat=30))
            for device in devices
        ]
        await asyncio.sleep(1.5)  # a Ping that is answered or refused at once is done by now
        still_held = sum(not ping.done() for ping in pings)
        for ping in pings:
            ping.cancel()
        await asyncio.gather(*pings, return_exceptions=True)

    assert still_held <= SANE_PER_USER_CAP, (
        f"{still_held} of {ATTACK_CONNECTIONS} concurrent EAS Pings from ONE signed-in account "
        f"(one fresh DeviceId each) are held open (a sane per-user cap is {SANE_PER_USER_CAP}); "
        "Ping supersedes only within a device, and no per-user device quota exists"
    )


# -- controls: what the caps keep, and the credential check at each heartbeat ----------------------

ALICE = "alice@example.com"
BOB = "bob@example.com"
CAROL = "carol@example.com"
NEW_PASSWORD = "a-brand-new-password"
OK = b"<m:ConnectionStatus>OK</m:ConnectionStatus>"
CLOSED = b"<m:ConnectionStatus>Closed</m:ConnectionStatus>"


async def _until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        assert loop.time() < deadline, "timed out waiting for the server to reach the state"
        await asyncio.sleep(0.02)


def _serve_like_run_app(http: TestClient) -> None:
    """``web.run_app`` does not cancel a handler whose client has gone; aiohttp's test server does,
    which would hide what a dropped connection does to a place in a cap. Put it back."""
    runner = http.server.runner
    assert runner is not None and runner.server is not None
    runner.server.handler_cancellation = False


def _auth(user: str, password: str) -> dict[str, str]:
    token = base64.b64encode(f"{user}:{password}".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}", "Content-Type": "text/xml"}


def _admission(server: InProcessServer) -> notification_module.StreamAdmission:
    return server.app[notification_module.STREAM_ADMISSION_KEY]


def _pings(server: InProcessServer) -> ping_module.PingRegistry:
    return server.app[ping_module.PINGS_KEY]


async def _subscribe(http: TestClient, user: str) -> str:
    ews = EwsClient(http, username=user, password=PASSWORD)
    subscribed = await ews.call(
        '<m:Subscribe><m:StreamingSubscriptionRequest SubscribeToAllFolders="true">'
        "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"
        "</m:StreamingSubscriptionRequest></m:Subscribe>"
    )
    for element in subscribed.iter():
        if element.tag.endswith("}SubscriptionId") and element.text:
            return element.text
    raise AssertionError("Subscribe answered no SubscriptionId")


async def _open_stream(
    http: TestClient, user: str, subscription: str, *, password: str = PASSWORD
) -> aiohttp.ClientResponse:
    """Ask for a stream (ConnectionTimeout of one minute); the answer as it begins, body unread."""
    request = build_request_envelope(
        "<m:GetStreamingEvents><m:SubscriptionIds>"
        f"<t:SubscriptionId>{subscription}</t:SubscriptionId>"
        "</m:SubscriptionIds><m:ConnectionTimeout>1</m:ConnectionTimeout></m:GetStreamingEvents>"
    )
    return await http.post(EWS_PATH, data=request.encode("utf-8"), headers=_auth(user, password))


async def _first_chunk(response: aiohttp.ClientResponse) -> bytes:
    return await asyncio.wait_for(response.content.readany(), 10)


async def _opens(response: aiohttp.ClientResponse) -> bool:
    """Whether the answer is a stream that has begun: 200, and its first envelope says ``OK``."""
    return response.status == 200 and OK in await _first_chunk(response)


async def _still_open(response: aiohttp.ClientResponse) -> bool:
    """Whether a stream that has begun is still held: not ended, not closed."""
    try:
        chunk = await asyncio.wait_for(response.content.readany(), 0.05)
    except TimeoutError:
        return True  # quiet and not at the end of its body
    except aiohttp.ClientError:
        return False
    return bool(chunk) and CLOSED not in chunk  # an empty read is the end of the body


def _mailbox_id(server: InProcessServer, address: str) -> int:
    with session_scope(server.factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        return mailbox.id


def _inbox(server: InProcessServer, address: str) -> str:
    mailbox_id = _mailbox_id(server, address)
    with session_scope(server.factory) as session:
        fid = session.scalar(
            select(Folder.fid).where(
                Folder.mailbox_id == mailbox_id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert fid is not None
        return str(fid)


def _deliver_mail(server: InProcessServer, address: str, subject: str) -> None:
    message = EmailMessage()
    message["From"] = "sender@example.net"
    message["To"] = address
    message["Subject"] = subject
    message["Message-ID"] = f"<{subject.replace(' ', '-')}@example.net>"
    message.set_content("body")
    mailbox_id = _mailbox_id(server, address)
    with session_scope(server.factory) as session:
        mailbox = session.get(Mailbox, mailbox_id)
        assert mailbox is not None
        deliver(session, mailbox, message.as_bytes())


def _set_password(server: InProcessServer, address: str, password: str) -> None:
    """What ``pyexchange-admin set-password`` does, from another process in production."""
    with session_scope(server.factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        user.password_hash = hash_password(password)


def _switch_off(server: InProcessServer, address: str) -> None:
    with session_scope(server.factory) as session:
        user = user_by_address(session, address)
        assert user is not None
        user.is_active = False


async def _synced_device(http: TestClient, user: str, device_id: str) -> EasClient:
    """A device of ``user`` that has done its FolderSync, which is what lets it Ping."""
    device = EasClient(http, username=user, password=PASSWORD, device_id=device_id)
    await device.folder_sync("0")
    return device


async def _prime(device: EasClient, fid: str) -> None:
    """Also prime the Inbox collection: from then on mail delivered to it is a change to report."""
    key = (await device.sync(fid, "0")).find("SyncKey")
    assert key is not None and key.text
    await device.sync_poll(fid, key.text, body_type=1)


async def _raw_ping(
    http: TestClient, user: str, device_id: str, fid: str
) -> aiohttp.ClientResponse:
    """A Ping with its response headers in reach (``EasClient`` keeps only the status)."""
    request = Element("Ping", "Ping")
    request.add(Element("Ping", "HeartbeatInterval", text="30"))
    folder = request.add(Element("Ping", "Folders")).add(Element("Ping", "Folder"))
    folder.add(Element("Ping", "Id", text=fid))
    folder.add(Element("Ping", "Class", text="Email"))
    query = build_base64_query(
        EasQuery(command="Ping", device_id=device_id, device_type="iPhone", protocol_version="16.1")
    )
    return await http.post(
        f"{EAS_PATH}?{quote(query, safe='')}",
        data=encode(request),
        headers={
            "Authorization": _auth(user, PASSWORD)["Authorization"],
            "Content-Type": WBXML_CONTENT_TYPE,
        },
    )


def _status(response: Element) -> str:
    node = response.find("Status")
    assert node is not None and node.text is not None
    return node.text


async def _stop(tasks: list[asyncio.Task[Element]]) -> None:
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# -- EWS streams: the caps -------------------------------------------------------------------------


async def test_dos3_a_stream_over_the_accounts_cap_gets_503_and_no_open_stream_is_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(notification_module, "MAX_STREAMS_PER_USER", 3)
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 8.0)
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        subscription = await _subscribe(http, ALICE)
        unused = await _subscribe(http, ALICE)  # asked for only by the refused streams
        held = [await _open_stream(http, ALICE, subscription) for _ in range(3)]
        assert [await _opens(response) for response in held] == [True] * 3

        with caplog.at_level(logging.INFO, logger="pyexchangeserver.access"):
            refused = [await _open_stream(http, ALICE, unused) for _ in range(2)]
            wrong = await _open_stream(http, ALICE, subscription, password="not-the-password")
            for response in (*refused, wrong):
                await response.read()

        assert [response.status for response in refused] == [503, 503]
        retry_after = str(notification_module.STREAMING_RETRY_AFTER_SECONDS)
        assert [response.headers["Retry-After"] for response in refused] == [retry_after] * 2
        assert wrong.status == 401, "the credentials are checked first, whatever the count"
        await asyncio.sleep(0.3)  # time enough for a refusal to have ended an older stream
        assert [await _still_open(response) for response in held] == [True] * 3
        assert _admission(server).open_streams == 3
        assert unused not in notification_module.open_streaming_subscription_ids()
        lines = [record.getMessage() for record in caplog.records]
        assert any(
            "op=GetStreamingEvents" in line and "status=503" in line and "ErrorServerBusy" in line
            for line in lines
        ), lines
        for response in held:
            response.close()


async def test_dos3_an_ordinary_household_is_admitted_exactly_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three Macs on one account with three streams each (Mail and ExchangeSync both stream), a
    Mac of another account, and five phones and tablets of the first account holding a Ping each:
    under the default caps nobody is refused, nothing is ended, and each stream still ends at its
    own deadline with the ``Closed`` chunk."""
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 3.0)
    async with InProcessServer(
        tmp_path, [Account(ALICE, PASSWORD), Account(BOB, PASSWORD)]
    ) as server:
        http = server.http()
        alices, bobs = await _subscribe(http, ALICE), await _subscribe(http, BOB)
        streams = [await _open_stream(http, ALICE, alices) for _ in range(9)]
        streams.append(await _open_stream(http, BOB, bobs))
        assert [await _opens(response) for response in streams] == [True] * 10

        fid = _inbox(server, ALICE)
        devices = [await _synced_device(http, ALICE, f"device{n}") for n in range(5)]
        pings = [asyncio.create_task(d.ping((fid, "Email"), heartbeat=30)) for d in devices]
        await _until(lambda: len(_pings(server)) == 5)
        await asyncio.sleep(0.3)  # time for a refused or ended Ping to be answered
        assert not any(ping.done() for ping in pings)
        assert [await _still_open(response) for response in streams] == [True] * 10
        for response in streams:
            assert CLOSED in await asyncio.wait_for(response.content.read(), 10)
        await _until(lambda: _admission(server).open_streams == 0)
        await _stop(pings)


async def test_dos3_one_account_over_its_stream_cap_takes_nothing_from_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notification_module, "MAX_STREAMS_PER_USER", 2)
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 8.0)
    async with InProcessServer(
        tmp_path, [Account(ATTACKER, PASSWORD), Account(BOB, PASSWORD)]
    ) as server:
        http = server.http()
        mine, bobs = await _subscribe(http, ATTACKER), await _subscribe(http, BOB)
        first_of_bob = await _open_stream(http, BOB, bobs)
        assert await _opens(first_of_bob)

        flood = [await _open_stream(http, ATTACKER, mine) for _ in range(6)]
        admitted = [response for response in flood if response.status == 200]
        assert [response.status for response in flood if response.status != 200] == [503] * 4
        assert len(admitted) == 2

        second_of_bob = await _open_stream(http, BOB, bobs)  # his own cap is his own
        assert await _opens(second_of_bob)
        third_of_bob = await _open_stream(http, BOB, bobs)
        assert third_of_bob.status == 503, "and it is a cap: his third is over it"
        for response in admitted:
            assert await _opens(response)
        await asyncio.sleep(0.3)
        assert [await _still_open(r) for r in (first_of_bob, second_of_bob, *admitted)] == [
            True
        ] * 4
        for response in (first_of_bob, second_of_bob, *admitted):
            response.close()


async def test_dos3_the_global_stream_cap_refuses_the_newest_and_ends_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notification_module, "MAX_STREAMS_PER_USER", 10)
    monkeypatch.setattr(notification_module, "MAX_STREAMS_TOTAL", 4)
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 8.0)
    accounts = [Account(name, PASSWORD) for name in (ALICE, BOB, CAROL)]
    async with InProcessServer(tmp_path, accounts) as server:
        http = server.http()
        subscriptions = {name: await _subscribe(http, name) for name in (ALICE, BOB, CAROL)}
        held = [await _open_stream(http, ALICE, subscriptions[ALICE]) for _ in range(2)]
        held += [await _open_stream(http, BOB, subscriptions[BOB]) for _ in range(2)]
        assert [await _opens(response) for response in held] == [True] * 4

        carol = await _open_stream(http, CAROL, subscriptions[CAROL])
        alice_again = await _open_stream(http, ALICE, subscriptions[ALICE])  # under her own cap
        assert (carol.status, alice_again.status) == (503, 503)
        await asyncio.sleep(0.3)
        assert [await _still_open(response) for response in held] == [True] * 4

        held[0].close()  # a place is free again, for whoever asks next
        await _until(lambda: _admission(server).open_streams == 3)
        carol = await _open_stream(http, CAROL, subscriptions[CAROL])
        assert await _opens(carol)
        for response in (*held[1:], carol):
            response.close()


def test_dos3_one_account_cannot_fill_the_servers_stream_cap() -> None:
    assert notification_module.MAX_STREAMS_PER_USER < notification_module.MAX_STREAMS_TOTAL


# -- EWS streams: a place is given back, whichever way its holder ends -----------------------------


async def test_dos3_a_stream_that_runs_out_its_connection_timeout_gives_its_place_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notification_module, "MAX_STREAMS_PER_USER", 2)
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 0.5)
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        subscription = await _subscribe(http, ALICE)
        first = [await _open_stream(http, ALICE, subscription) for _ in range(2)]
        assert (await _open_stream(http, ALICE, subscription)).status == 503
        for response in first:
            assert CLOSED in await asyncio.wait_for(response.content.read(), 10)
        await _until(lambda: _admission(server).open_streams == 0)

        again = [await _open_stream(http, ALICE, subscription) for _ in range(2)]
        assert [await _opens(response) for response in again] == [True, True]


async def test_dos3_a_stream_whose_client_has_gone_gives_its_place_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As in production a handler is not cancelled when its client goes: the stream finds out at
    its next write, and the place comes back then."""
    monkeypatch.setattr(notification_module, "MAX_STREAMS_PER_USER", 2)
    monkeypatch.setattr(notification_module, "STREAMING_KEEPALIVE_INTERVAL", 0.2)
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 30.0)
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        _serve_like_run_app(http)
        subscription = await _subscribe(http, ALICE)
        first = [await _open_stream(http, ALICE, subscription) for _ in range(2)]
        assert [await _opens(response) for response in first] == [True, True]
        for response in first:
            response.close()
        await _until(lambda: _admission(server).open_streams == 0)

        again = [await _open_stream(http, ALICE, subscription) for _ in range(2)]
        assert [await _opens(response) for response in again] == [True, True]
        for response in again:
            response.close()


async def test_dos3_a_stream_the_server_ends_at_once_gives_its_place_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A subscription that does not exist ends the stream with an error envelope, before the
    deadline and before any keep-alive."""
    monkeypatch.setattr(notification_module, "MAX_STREAMS_PER_USER", 2)
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 8.0)
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        real = await _subscribe(http, ALICE)
        for _ in range(3):  # more than the cap, one after another
            response = await _open_stream(http, ALICE, "no-such-subscription")
            assert response.status == 200
            assert b"ErrorSubscriptionNotFound" in await asyncio.wait_for(response.read(), 10)
        await _until(lambda: _admission(server).open_streams == 0)

        both = [await _open_stream(http, ALICE, real) for _ in range(2)]
        assert [await _opens(response) for response in both] == [True, True]


def test_dos3_the_admission_counts_per_account_and_in_all() -> None:
    admission = notification_module.StreamAdmission(per_user=2, total=3)
    assert [admission.admit(1), admission.admit(1), admission.admit(1)] == [True, True, False]
    assert admission.admit(2)  # another account: its own count...
    assert not admission.admit(3)  # ...until the total is reached
    assert (admission.open_streams, admission.streams_of(1), admission.streams_of(2)) == (3, 2, 1)
    admission.release(1)
    assert admission.admit(3)  # a place came back
    assert not admission.admit(1)  # (the total again)
    for user in (1, 2, 3):
        while admission.streams_of(user):
            admission.release(user)
    assert admission.open_streams == 0
    assert admission.admit(1)


# -- EWS streams: the credentials are checked again at each heartbeat ------------------------------


@pytest.fixture
def quick_heartbeat(monkeypatch: pytest.MonkeyPatch) -> None:
    """A heartbeat of 0.4 s and a poll of 50 ms, on a stream that would last 20 s."""
    monkeypatch.setattr(notification_module, "STREAMING_KEEPALIVE_INTERVAL", 0.4)
    monkeypatch.setattr(notification_module, "STREAMING_POLL_INTERVAL", 0.05)
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 20.0)


@pytest.mark.parametrize("change", ["the password is changed", "the account is switched off"])
async def test_dos3_a_stream_ends_cleanly_within_a_heartbeat_once_its_credentials_stop_passing(
    tmp_path: Path, quick_heartbeat: None, caplog: pytest.LogCaptureFixture, change: str
) -> None:
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        subscription = await _subscribe(http, ALICE)
        response = await _open_stream(http, ALICE, subscription)
        assert await _opens(response)
        assert await _still_open(response)

        with caplog.at_level(logging.INFO, logger=notification_module.logger.name):
            if change == "the password is changed":
                _set_password(server, ALICE, NEW_PASSWORD)
            else:
                _switch_off(server, ALICE)
            loop = asyncio.get_running_loop()
            changed_at = loop.time()
            rest = await asyncio.wait_for(response.content.read(), 10)
            ended_after = loop.time() - changed_at

        assert CLOSED in rest, "the stream must end with the Closed chunk, the ordinary end"
        assert b'ResponseClass="Error"' not in rest, "an orderly end, not an error envelope"
        assert ended_after < 5.0, (
            f"{ended_after:.1f} s: one heartbeat is 0.4 s, the stream's life 20 s"
        )
        assert any("no longer sign in" in record.getMessage() for record in caplog.records)
        await _until(lambda: _admission(server).open_streams == 0)


async def test_dos3_a_stream_whose_credentials_still_pass_streams_on_through_the_heartbeats(
    tmp_path: Path, quick_heartbeat: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks: list[str] = []
    real = notification_module.authenticate

    def counting(
        session: Session, credentials: tuple[str, str] | None, cache: AuthCache, **kwargs: float
    ) -> User:
        checks.append("authenticate")
        return real(session, credentials, cache, **kwargs)

    monkeypatch.setattr(notification_module, "authenticate", counting)
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        subscription = await _subscribe(http, ALICE)
        response = await _open_stream(http, ALICE, subscription)
        assert await _opens(response)
        received: list[bytes] = []

        async def read_on() -> None:
            async for chunk in response.content.iter_any():
                received.append(chunk)

        reader = asyncio.create_task(read_on())
        await asyncio.sleep(2.0)  # five heartbeats
        assert not reader.done(), "the stream must still be open"
        body = b"".join(received)
        assert body.count(OK) >= 2 and CLOSED not in body, body
        # one check when it opened and one per heartbeat -- not one per 50 ms poll (about 40)
        assert 2 <= len(checks) <= 12, f"{len(checks)} credential checks in 2 s"
        response.close()
        await asyncio.gather(reader, return_exceptions=True)


async def test_dos3_a_stream_that_keeps_receiving_events_is_checked_too(
    tmp_path: Path, quick_heartbeat: None
) -> None:
    """With an event about every 0.1 s the idle keep-alive (0.4 s) never falls due: the check runs
    on the heartbeat's own clock, not on the time since the last write."""
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        subscription = await _subscribe(http, ALICE)
        response = await _open_stream(http, ALICE, subscription)
        assert await _opens(response)
        received: list[bytes] = []

        async def read_on() -> None:
            async for chunk in response.content.iter_any():
                received.append(chunk)

        feeding = True

        async def feed() -> None:
            number = 0
            while feeding:
                await asyncio.to_thread(_deliver_mail, server, ALICE, f"busy {number}")
                number += 1
                await asyncio.sleep(0.05)

        reader, feeder = asyncio.create_task(read_on()), asyncio.create_task(feed())
        try:
            await _until(lambda: b"CreatedEvent" in b"".join(received))  # events are flowing
            _set_password(server, ALICE, NEW_PASSWORD)
            loop = asyncio.get_running_loop()
            changed_at = loop.time()
            await asyncio.wait_for(reader, 10)
            ended_after = loop.time() - changed_at
        finally:
            feeding = False
            await feeder

        assert CLOSED in b"".join(received)
        assert ended_after < 5.0, f"{ended_after:.1f} s: still streaming events on the old password"


async def test_dos3_after_such_an_end_the_old_password_draws_the_401_and_the_new_one_a_stream(
    tmp_path: Path, quick_heartbeat: None
) -> None:
    """The client's ordinary reconnect: refused with the old password, and with the new one served
    from where the old stream stopped (an event delivered after it ended is not lost)."""
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        subscription = await _subscribe(http, ALICE)
        response = await _open_stream(http, ALICE, subscription)
        assert await _opens(response)
        _set_password(server, ALICE, NEW_PASSWORD)
        assert CLOSED in await asyncio.wait_for(response.content.read(), 10)
        await asyncio.to_thread(_deliver_mail, server, ALICE, "after the end")

        old = await _open_stream(http, ALICE, subscription)
        assert old.status == 401
        reconnect = await _open_stream(http, ALICE, subscription, password=NEW_PASSWORD)
        assert reconnect.status == 200
        assert b"CreatedEvent" in await _first_chunk(reconnect)
        reconnect.close()


# -- EAS Pings: the cap per account ----------------------------------------------------------------


async def test_dos3_a_ping_past_the_accounts_cap_gets_503_and_no_held_ping_is_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ping_module, "MAX_PINGS_PER_USER", 3)
    monkeypatch.setattr(ping_module, "CONNECTION_CHECK_INTERVAL", 0.2)
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        fid = _inbox(server, ALICE)
        devices = [await _synced_device(http, ALICE, f"phone{n}") for n in range(4)]
        held = [asyncio.create_task(d.ping((fid, "Email"), heartbeat=30)) for d in devices[:3]]
        await _until(lambda: len(_pings(server)) == 3)

        with pytest.raises(EasClientError) as refused:
            await devices[3].ping((fid, "Email"), heartbeat=30)
        assert refused.value.status == 503
        busy = await _raw_ping(http, ALICE, "phone3", fid)
        assert busy.status == 503
        assert busy.headers["Retry-After"] == str(ping_module.PING_RETRY_AFTER_SECONDS)
        await asyncio.sleep(0.5)  # time for a Ping wrongly ended to have answered
        assert not any(ping.done() for ping in held)
        assert len(_pings(server)) == 3
        await _stop(held)


async def test_dos3_the_ping_a_device_already_holds_is_replaced_not_counted_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At the cap, a phone that re-issues its Ping (as an iPhone does whenever it has something to
    send) still ends its own older Ping with Status 1, as before, and is not refused."""
    monkeypatch.setattr(ping_module, "MAX_PINGS_PER_USER", 2)
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        fid = _inbox(server, ALICE)
        phone, tablet = [await _synced_device(http, ALICE, name) for name in ("phone", "tablet")]
        older = asyncio.create_task(phone.ping((fid, "Email"), heartbeat=30))
        other = asyncio.create_task(tablet.ping((fid, "Email"), heartbeat=30))
        await _until(lambda: len(_pings(server)) == 2)

        newer = asyncio.create_task(phone.ping((fid, "Email"), heartbeat=30))
        assert _status(await asyncio.wait_for(older, 5)) == "1"
        await asyncio.sleep(0.3)
        assert not newer.done() and not other.done()
        assert len(_pings(server)) == 2
        await _stop([newer, other])


async def test_dos3_one_account_over_its_ping_cap_takes_nothing_from_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ping_module, "MAX_PINGS_PER_USER", 2)
    async with InProcessServer(
        tmp_path, [Account(ATTACKER, PASSWORD), Account(BOB, PASSWORD)]
    ) as server:
        http = server.http()
        mine, bobs = _inbox(server, ATTACKER), _inbox(server, BOB)
        flood = [await _synced_device(http, ATTACKER, f"evil{n}") for n in range(5)]
        held = [asyncio.create_task(d.ping((mine, "Email"), heartbeat=30)) for d in flood[:2]]
        await _until(lambda: len(_pings(server)) == 2)
        for device in flood[2:]:
            with pytest.raises(EasClientError) as refused:
                await device.ping((mine, "Email"), heartbeat=30)
            assert refused.value.status == 503

        bob = await _synced_device(http, BOB, "bobs-phone")
        bobs_ping = asyncio.create_task(bob.ping((bobs, "Email"), heartbeat=30))
        await _until(lambda: len(_pings(server)) == 3)
        await asyncio.sleep(0.3)
        assert not any(task.done() for task in (*held, bobs_ping))
        await _stop([*held, bobs_ping])


async def test_dos3_a_ping_with_changes_to_report_is_answered_even_at_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Ping answered at once holds nothing, so there is nothing to refuse; the same device asking
    when nothing has changed would be held, and is refused. When a held Ping ends, its place is
    free for the next."""
    monkeypatch.setattr(ping_module, "MAX_PINGS_PER_USER", 2)
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        fid = _inbox(server, ALICE)
        waiting = await _synced_device(http, ALICE, "waiting")
        await _prime(waiting, fid)
        quiet = [await _synced_device(http, ALICE, f"quiet{n}") for n in range(2)]
        held = [asyncio.create_task(d.ping((fid, "Email"), heartbeat=30)) for d in quiet]
        await _until(lambda: len(_pings(server)) == 2)

        await asyncio.to_thread(_deliver_mail, server, ALICE, "waiting for the device")
        assert _status(await waiting.ping((fid, "Email"), heartbeat=30)) == "2"
        assert len(_pings(server)) == 2

        late = await _synced_device(http, ALICE, "late")
        with pytest.raises(EasClientError) as refused:
            await late.ping((fid, "Email"), heartbeat=30)
        assert refused.value.status == 503

        held[0].cancel()  # one device goes away
        await asyncio.gather(held[0], return_exceptions=True)
        await _until(lambda: len(_pings(server)) == 1)
        retry = asyncio.create_task(late.ping((fid, "Email"), heartbeat=30))
        await _until(lambda: len(_pings(server)) == 2)
        await _stop([held[1], retry])


def test_dos3_the_registry_counts_held_pings_per_account() -> None:
    registry = ping_module.PingRegistry(per_user=2)
    first = registry.claim(1, registry.arrive(), 10)
    second = registry.claim(2, registry.arrive(), 10)
    third = registry.claim(3, registry.arrive(), 10)  # a third device of account 10
    assert third.refused and not third.superseded
    assert len(registry) == 2

    again = registry.claim(1, registry.arrive(), 10)  # a device replacing its own: no new place
    assert first.superseded and not again.refused
    other_account = registry.claim(4, registry.arrive(), 11)  # another account: its own count
    assert not other_account.refused
    assert len(registry) == 3

    third.release()  # a refused Ping holds nothing, so there is nothing to give back
    assert len(registry) == 3
    second.release()
    retry = registry.claim(3, registry.arrive(), 10)  # ...until a place is free
    assert not retry.refused
    assert len(registry) == 3
    unknown = registry.claim(5, registry.arrive())  # no account named: never refused
    assert not unknown.refused


# -- GetStreamingEvents: a bounded list of ids, read with one query --------------------------------

END_OF_ENVELOPE = b"</soap:Envelope>"


async def _post_ids(
    http: TestClient, user: str, ids: list[str], *, minutes: int
) -> aiohttp.ClientResponse:
    """A GetStreamingEvents naming ``ids``; ``minutes`` 0 is the single-shot form (no long poll)."""
    named = "".join(f"<t:SubscriptionId>{escape(sid)}</t:SubscriptionId>" for sid in ids)
    request = build_request_envelope(
        f"<m:GetStreamingEvents><m:SubscriptionIds>{named}</m:SubscriptionIds>"
        f"<m:ConnectionTimeout>{minutes}</m:ConnectionTimeout></m:GetStreamingEvents>"
    )
    return await http.post(EWS_PATH, data=request.encode("utf-8"), headers=_auth(user, PASSWORD))


async def _subscribe_many(http: TestClient, user: str, count: int) -> list[str]:
    return [await _subscribe(http, user) for _ in range(count)]


async def _first_envelope(response: aiohttp.ClientResponse) -> bytes:
    """The first complete envelope of a stream, exactly as it went out."""
    received = b""
    while END_OF_ENVELOPE not in received:
        chunk = await _first_chunk(response)
        assert chunk, "the stream ended before its first envelope was complete"
        received += chunk
    head, end, _rest = received.partition(END_OF_ENVELOPE)
    return head + end


def _message(payload: bytes) -> XmlElement:
    """The one ``GetStreamingEventsResponseMessage`` of an answer that holds a single envelope."""
    found = [
        e
        for e in fromstring(payload).iter()
        if e.tag == f"{{{NS_M}}}GetStreamingEventsResponseMessage"
    ]
    assert len(found) == 1, payload.decode("utf-8")
    return found[0]


def _code(message: XmlElement) -> str | None:
    return message.findtext(f"{{{NS_M}}}ResponseCode")


def _listed(message: XmlElement) -> list[str | None]:
    return [
        e.text for e in message.findall(f"{{{NS_M}}}ErrorSubscriptionIds/{{{NS_T}}}SubscriptionId")
    ]


@pytest.mark.parametrize("naming", ["distinct subscriptions", "unknown ids", "one subscription"])
async def test_dos3_a_pass_reads_the_named_subscriptions_with_one_query(
    tmp_path: Path, naming: str
) -> None:
    cap = notification_module.MAX_STREAMING_SUBSCRIPTION_IDS
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        if naming == "distinct subscriptions":
            ids = await _subscribe_many(http, ALICE, cap)
        elif naming == "unknown ids":
            ids = [f"unknown-{number}" for number in range(cap)]
        else:
            ids = await _subscribe_many(http, ALICE, 1)
        mailbox_id = _mailbox_id(server, ALICE)
        reads: list[str] = []

        def count(
            conn: object,
            cursor: object,
            statement: str,
            parameters: object,
            context: object,
            executemany: bool,
        ) -> None:
            if "FROM notification_subscription" in statement:
                reads.append(statement)

        event.listen(server.engine, "before_cursor_execute", count)
        try:
            result = await asyncio.to_thread(
                notification_module._stream_drain,
                server.factory,
                mailbox_id,
                RequestHeader(),
                XmlElement("GetStreamingEvents"),
                ids,
                {},
            )
        finally:
            event.remove(server.engine, "before_cursor_execute", count)

        assert len(reads) == 1, f"{len(reads)} reads of the subscriptions for {len(ids)} ids"
        if naming == "unknown ids":
            assert result.error_code == "ErrorSubscriptionNotFound"
            assert result.invalid_ids == ids  # every one, in the order named
        else:
            assert result.error_code is None
            assert list(result.positions) == ids


@pytest.mark.parametrize("shape", ["long poll", "single shot"])
@pytest.mark.parametrize(
    "naming", ["distinct subscriptions", "one subscription named again and again", "unknown ids"]
)
async def test_dos3_a_request_naming_more_ids_than_the_cap_is_refused_whole_with_one_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    shape: str,
    naming: str,
) -> None:
    # (a stream opened by mistake would end in 2 s, not hang the test)
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 2.0)
    cap = notification_module.MAX_STREAMING_SUBSCRIPTION_IDS
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        if naming == "distinct subscriptions":
            ids = await _subscribe_many(http, ALICE, cap + 1)
        elif naming == "unknown ids":
            ids = [f"unknown-{number}" for number in range(cap + 1)]
        else:
            ids = await _subscribe_many(http, ALICE, 1) * (cap + 1)  # repeats count
        with caplog.at_level(logging.INFO, logger="pyexchangeserver.access"):
            response = await _post_ids(http, ALICE, ids, minutes=1 if shape == "long poll" else 0)
            payload = await asyncio.wait_for(response.read(), 10)

        assert response.status == 200
        assert response.headers["Content-Type"].startswith("text/xml")
        assert "Content-Length" in response.headers, "an answer in one piece, not a stream"
        message = _message(payload)
        assert message.get("ResponseClass") == "Error"
        assert _code(message) == "ErrorExceededSubscriptionCount"
        for member in ("Notifications", "ErrorSubscriptionIds", "ConnectionStatus"):
            assert message.find(f"{{{NS_M}}}{member}") is None, (
                f"{member}: nothing served or echoed"
            )
        assert sv.validate_ews(payload) == []
        assert _admission(server).open_streams == 0
        assert not set(ids) & notification_module.open_streaming_subscription_ids()
        lines = [record.getMessage() for record in caplog.records]
        assert any(
            "op=GetStreamingEvents" in line and "ErrorExceededSubscriptionCount" in line
            for line in lines
        ), lines


@pytest.mark.parametrize("shape", ["long poll", "single shot"])
async def test_dos3_a_request_naming_exactly_the_cap_is_served_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 2.0)
    cap = notification_module.MAX_STREAMING_SUBSCRIPTION_IDS
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        minutes = 1 if shape == "long poll" else 0
        live = await _subscribe_many(http, ALICE, cap)

        served = await _post_ids(http, ALICE, live, minutes=minutes)
        assert served.status == 200
        first = await _first_envelope(served) if shape == "long poll" else await served.read()
        message = _message(first)
        assert (message.get("ResponseClass"), _code(message)) == ("Success", "NoError")
        assert message.findtext(f"{{{NS_M}}}ConnectionStatus") == "OK"
        served.close()

        gone = ["gone<1", "gone2", "gone2"] + [f"gone-{n}" for n in range(cap - 4)]
        refused = await _post_ids(http, ALICE, [live[0], *gone], minutes=minutes)
        payload = await asyncio.wait_for(refused.read(), 10)
        message = _message(payload)
        assert (message.get("ResponseClass"), _code(message)) == (
            "Error",
            "ErrorSubscriptionNotFound",
        )
        assert _listed(message) == gone, "every unknown id, in the order named, repeats included"
        assert sv.validate_ews(payload) == []


async def test_dos3_a_stream_naming_one_id_is_answered_byte_for_byte_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the Mac sends: one id. The opening envelope, the closing one and the answer to an
    unknown id are exactly what the (unchanged) chunk builder makes of them."""
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 1.0)
    chunk = notification_module._streaming_chunk
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        subscription = await _subscribe(http, ALICE)
        stream = await _open_stream(http, ALICE, subscription)
        assert await _first_envelope(stream) == chunk([]).encode("utf-8")
        assert await asyncio.wait_for(stream.content.read(), 10) == chunk(
            [], connection_status="Closed"
        ).encode("utf-8")

        unknown = await _post_ids(http, ALICE, ["gone<1"], minutes=1)  # (escaped on the way out)
        assert await asyncio.wait_for(unknown.read(), 10) == chunk(
            [],
            response_class="Error",
            code="ErrorSubscriptionNotFound",
            error_subscription_ids=["gone<1"],
        ).encode("utf-8")


async def test_dos3_a_stream_naming_several_ids_delivers_each_subscriptions_events_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(notification_module, "CONNECTION_TIMEOUT_SECONDS_PER_MINUTE", 2.0)
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        http = server.http()
        ids = await _subscribe_many(http, ALICE, 3)
        await asyncio.to_thread(_deliver_mail, server, ALICE, "for all three")

        stream = await _post_ids(http, ALICE, ids, minutes=1)
        first = await _first_envelope(stream)
        notified = [
            e.findtext(f"{{{NS_T}}}SubscriptionId")
            for e in fromstring(first).iter(f"{{{NS_T}}}Notification")
        ]
        assert notified == ids, "one Notification per named subscription, in the order named"
        assert sv.validate_ews(first) == []
        stream.close()


async def test_dos3_get_events_takes_one_id_and_is_untouched(tmp_path: Path) -> None:
    async with InProcessServer(tmp_path, [Account(ALICE, PASSWORD)]) as server:
        ews = EwsClient(server.http(), username=ALICE, password=PASSWORD)
        subscribed = await ews.call(
            '<m:Subscribe><m:PullSubscriptionRequest SubscribeToAllFolders="true">'
            "<t:EventTypes><t:EventType>CreatedEvent</t:EventType></t:EventTypes>"
            "<t:Timeout>10</t:Timeout></m:PullSubscriptionRequest></m:Subscribe>"
        )
        subscription = next(
            e.text for e in subscribed.iter() if e.tag.endswith("}SubscriptionId") and e.text
        )
        watermark = next(
            e.text for e in subscribed.iter() if e.tag.endswith("}Watermark") and e.text
        )
        await asyncio.to_thread(_deliver_mail, server, ALICE, "pulled")

        async def get_events(subscription_id: str) -> XmlElement:
            return await ews.call(
                f"<m:GetEvents><m:SubscriptionId>{subscription_id}</m:SubscriptionId>"
                f"<m:Watermark>{watermark}</m:Watermark></m:GetEvents>"
            )

        events = await get_events(subscription)
        assert any(e.tag.endswith("}CreatedEvent") for e in events.iter())
        missing = await get_events("no-such-subscription")
        assert [e.text for e in missing.iter() if e.tag.endswith("}ResponseCode")] == [
            "ErrorSubscriptionNotFound"
        ]


def test_dos3_every_code_the_caps_and_ids_emit_has_its_message_text() -> None:
    for code in ("ErrorServerBusy", "ErrorExceededSubscriptionCount"):
        assert MESSAGE_TEXT.get(code), f"{code} has no MessageText"
