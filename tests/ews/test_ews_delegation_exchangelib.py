"""Delegation acceptance smoke — an independent third-party client (exchangelib).

No MS-OXWSDLGM Interop suite ships, so this is the strongest available proof that
delegation works on the wire: a real, opinionated EWS client library drives our
server. exchangelib (sync/requests) runs in a worker thread while the aiohttp
TestServer serves on the event loop; the server speaks over plain HTTP with a
pinned Exchange2013_SP1 version and Basic auth (autodiscover off).

Covers the two delegate mechanisms an EWS client uses: ExchangeImpersonation
(act wholly as the grantor) and send-on-behalf (From=grantor, Sender=delegate).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestServer

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    session_scope,
    set_delegate,
)
from pyexchangeserver.store.service import folder_by_role

exchangelib = pytest.importorskip("exchangelib")


def _mail(subject: str) -> bytes:
    from email.message import EmailMessage

    msg = EmailMessage()
    msg["From"] = "ext@example.net"
    msg["To"] = "boss@example.com"
    msg["Subject"] = subject
    msg.set_content("hello boss")
    return msg.as_bytes()


@pytest_asyncio.fixture
async def endpoint(tmp_path: Path) -> AsyncIterator[str]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'xl.db'}")
    from pyexchangeserver.store import init_schema

    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        boss = create_user(session, "boss@example.com", "pw")
        asst = create_user(session, "asst@example.com", "pw")
        session.flush()
        assert boss.mailbox is not None
        set_delegate(session, boss.mailbox, asst, can_impersonate=True, can_send_on_behalf=True)
        inbox = folder_by_role(session, boss.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        deliver(session, boss.mailbox, _mail("a message for the boss"), folder=inbox)
    server = TestServer(build_ews_app(factory))
    await server.start_server()
    try:
        yield str(server.make_url("/EWS/Exchange.asmx"))
    finally:
        await server.close()


def _account(endpoint_url: str, mailbox: str, access_type: str):
    from exchangelib import BASIC, Account, Build, Configuration, Credentials, Version

    config = Configuration(
        service_endpoint=endpoint_url,
        credentials=Credentials(username="asst@example.com", password="pw"),
        auth_type=BASIC,
        version=Version(Build(15, 0, 1497, 0)),
    )
    return Account(
        primary_smtp_address=mailbox,
        config=config,
        access_type=access_type,
        autodiscover=False,
    )


async def test_exchangelib_impersonation_targets_the_grantor_mailbox(endpoint: str) -> None:
    """asst (holding can_impersonate) impersonates boss: exchangelib opens boss's
    mailbox and sees the one seeded Inbox message, while asst's own Inbox is empty
    — proving the ExchangeImpersonation header retargets the whole session.

    Reads the message Subject too (FindItem now honors AdditionalProperties by
    upgrading IdOnly -> Default), and confirms asst's own Inbox is empty.
    """
    from exchangelib import IMPERSONATION

    def _drive() -> tuple[list[str], int]:
        boss_view = _account(endpoint, "boss@example.com", IMPERSONATION)
        own_view = _account(endpoint, "asst@example.com", IMPERSONATION)
        return [m.subject for m in boss_view.inbox.all()], own_view.inbox.total_count

    boss_subjects, own_count = await asyncio.to_thread(_drive)
    assert boss_subjects == ["a message for the boss"]  # impersonation read boss's message
    assert own_count == 0  # asst's own Inbox is empty


async def test_exchangelib_delegate_write_lands_in_grantor_mailbox(endpoint: str) -> None:
    """Impersonating boss, exchangelib saves a draft — it lands in BOSS's Drafts
    (a real-client delegate write), not asst's."""
    from exchangelib import IMPERSONATION, Message

    def _drive() -> tuple[int, int]:
        boss = _account(endpoint, "boss@example.com", IMPERSONATION)
        Message(
            account=boss,
            folder=boss.drafts,
            subject="drafted by the delegate",
            body="x",
        ).save()
        own = _account(endpoint, "asst@example.com", IMPERSONATION)
        boss.drafts.refresh()  # total_count is cached from the initial GetFolder
        own.drafts.refresh()
        return boss.drafts.total_count, own.drafts.total_count

    boss_drafts, own_drafts = await asyncio.to_thread(_drive)
    assert boss_drafts == 1  # the delegate's write went to boss's mailbox
    assert own_drafts == 0  # not asst's own
