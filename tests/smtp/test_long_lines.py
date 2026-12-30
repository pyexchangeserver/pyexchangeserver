"""A line of a message may be as long as the message, on ports 25, 587 and 465.

Programs write their HTML in one line, and classic Outlook leaves the ``References`` of a long
thread in one piece of up to 1,012 characters. Such mail was refused for good after it had been
read, which only its sender could learn. RFC 5321 section 4.5.3.1 makes 1,000 characters the length
a server must take, and asks for no limit where that is possible.
"""

from __future__ import annotations

import asyncio
import smtplib
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import select

from inprocess_server import Account, InProcessServer
from pyexchangeserver.__main__ import _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.store import Item, session_scope

from .test_smtp_msa import _client, msa  # noqa: F401 - a fixture

ME = "alice@example.org"
SENDER = "news@shop.example"


@pytest_asyncio.fixture
async def mx(tmp_path: Path) -> AsyncIterator[tuple[int, InProcessServer]]:
    """The server's port 25 on loopback."""
    async with InProcessServer(tmp_path / "server", [Account(ME)]) as server:
        handler = InboundHandler(
            server.factory,
            bus=server.bus,
            config=Config(inbound_auth_enabled=False),
            read_factory=server.read_factory,
        )
        factory = _inbound_smtp_factory(handler, None, None, hostname="mx.example.org")
        listener = await asyncio.get_running_loop().create_server(factory, "127.0.0.1", 0)
        yield listener.sockets[0].getsockname()[1], server
        listener.close()


def _mail(html: str, *extra: str, sender: str = f"Shop <{SENDER}>") -> bytes:
    lines = [
        f"From: {sender}",
        f"To: {ME}",
        "Subject: Our winter programme",
        "Date: Mon, 21 Dec 2026 11:00:00 +0000",
        "Message-ID: <winter@shop.example>",
        *extra,
        "MIME-Version: 1.0",
        "Content-Type: text/html; charset=utf-8",
        "",
        html,
        "",
    ]
    return "\r\n".join(lines).encode()


def _one_line(length: int) -> str:
    """An HTML page without a line end, with a dot at the start of every sentence."""
    text = "<p>Programme</p>" + "<p>.offer of the day</p>" * (length // 24) + "<p>The end</p>"
    assert "\n" not in text and len(text) >= length
    return text


async def _send(port: int, raw: bytes) -> None:
    def send() -> None:
        with smtplib.SMTP("127.0.0.1", port, local_hostname="mail.shop.example") as smtp:
            smtp.sendmail(SENDER, [ME], raw)

    await asyncio.to_thread(send)


@pytest.mark.parametrize("length", [900, 1_500, 70_000])
async def test_a_page_in_one_line_arrives_whole(
    mx: tuple[int, InProcessServer], length: int
) -> None:
    port, server = mx
    page = _one_line(length)
    await _send(port, _mail(page))
    with session_scope(server.factory) as session:
        (item,) = session.scalars(select(Item).where(Item.message_class == "IPM.Note"))
        assert item.subject == "Our winter programme"
        assert item.body is not None and item.body.strip() == page
        assert item.mime_blob is not None and page.encode() in bytes(item.mime_blob)


async def test_the_references_of_a_long_thread_in_one_line(
    mx: tuple[int, InProcessServer],
) -> None:
    port, server = mx
    ids = [f"<{n:04d}.{'x' * 60}@mail.example.net>" for n in range(12)]
    references = "References: " + " ".join(ids)
    assert len(references) > 1000
    await _send(port, _mail("<p>Yes</p>", references, f"In-Reply-To: {ids[-1]}"))
    with session_scope(server.factory) as session:
        (item,) = session.scalars(select(Item).where(Item.message_class == "IPM.Note"))
        assert item.mime_blob is not None and references.encode() in bytes(item.mime_blob)
        assert item.body is not None and "Yes" in item.body


@pytest.mark.parametrize("implicit", [False, True], ids=["587", "465"])
async def test_a_program_that_signs_in_can_send_it(msa, implicit: bool) -> None:  # noqa: ANN001, F811
    raw = _mail(_one_line(5_000), sender="alice@example.com")
    async with _client(msa, implicit=implicit) as client:
        await client.login("alice@example.com", "pw")
        refused, _answer = await client.sendmail("alice@example.com", ["bob@example.com"], raw)
    assert refused == {}
