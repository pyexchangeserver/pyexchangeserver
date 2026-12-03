"""A DistinguishedFolderId that does not resolve is named in the log.

The access log says only ``err=ErrorFolderNotFound`` -- it never carries a request body -- so
when macOS Mail's batch GetFolder failed on launch nobody could tell which name it asked for.
``folder_for_distinguished_name`` now writes one INFO line per (user, operation, name), capped
per minute, holding the name (plain letters only) and the requester, and nothing else from the
request.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews import folders as ews_folders
from pyexchangeserver.ews.folders import folder_for_distinguished_name, reset_unresolved_log
from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    Mailbox,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]

LOGGER = "pyexchangeserver.ews.folders"
MAC_MAIL_UA = "AppleExchangeWebServices/844_Mail/3901.100.1.1.12"
AUTH = "Basic " + base64.b64encode(b"alice@example.com:pw").decode("ascii")


@pytest.fixture(autouse=True)
def _fresh_log_state() -> Iterator[None]:
    reset_unresolved_log()
    yield
    reset_unresolved_log()


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


async def _post(client: TestClient, body_xml: str, *, ua: str | None = MAC_MAIL_UA) -> int:
    headers = {"Authorization": AUTH, "Content-Type": "text/xml; charset=utf-8"}
    if ua is not None:
        headers["User-Agent"] = ua
    response = await client.post(
        EWS_PATH, data=build_request_envelope(body_xml).encode("utf-8"), headers=headers
    )
    await response.read()
    return response.status


def _get_folder(*refs: str) -> str:
    return (
        "<m:GetFolder><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape></m:FolderShape>"
        f"<m:FolderIds>{''.join(refs)}</m:FolderIds></m:GetFolder>"
    )


def _dist(name: str, extra: str = "") -> str:
    return f'<t:DistinguishedFolderId Id="{name}"{extra}/>'


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


async def test_unknown_name_is_logged_with_name_operation_user_and_agent(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = ews
    caplog.set_level(logging.INFO, logger=LOGGER)
    assert await _post(client, _get_folder(_dist("inbox"), _dist("archive"))) == 200
    assert _lines(caplog) == [
        "distinguished folder not found: name=archive op=GetFolder user=alice@example.com "
        f"ua={MAC_MAIL_UA}"
    ]
    assert all(r.levelno == logging.INFO for r in caplog.records if r.name == LOGGER)


async def test_known_names_log_nothing(ews: Fixture, caplog: pytest.LogCaptureFixture) -> None:
    _factory, client = ews
    caplog.set_level(logging.INFO, logger=LOGGER)
    names = ("inbox", "calendar", "contacts", "msgfolderroot", "root", "searchfolders", "INBOX")
    assert await _post(client, _get_folder(*(_dist(n) for n in names))) == 200
    assert _lines(caplog) == []


@pytest.mark.parametrize(
    "bad",
    [
        "in-box",
        "inbox2",
        "a" * 41,
        "&lt;script&gt;",
        "&#10;forged line",
        "",
        "archive root",
    ],
)
async def test_a_name_that_is_not_plain_letters_is_logged_as_invalid(
    ews: Fixture, caplog: pytest.LogCaptureFixture, bad: str
) -> None:
    _factory, client = ews
    caplog.set_level(logging.INFO, logger=LOGGER)
    assert await _post(client, _get_folder(_dist(bad))) == 200
    (line,) = _lines(caplog)
    assert line.startswith("distinguished folder not found: name=<invalid> op=GetFolder ")
    assert "\n" not in line and "script" not in line and "forged" not in line


async def test_a_forty_letter_name_is_still_a_name(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = ews
    caplog.set_level(logging.INFO, logger=LOGGER)
    await _post(client, _get_folder(_dist("a" * 40)))
    (line,) = _lines(caplog)
    assert f"name={'a' * 40} " in line


async def test_nothing_from_the_request_but_the_name_reaches_the_log(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = ews
    caplog.set_level(logging.DEBUG, logger="pyexchangeserver")
    extra = (
        ' ChangeKey="SECRET-CHANGEKEY-123"'
        "><t:Mailbox><t:EmailAddress>alice@example.com</t:EmailAddress></t:Mailbox"
        '></t:DistinguishedFolderId><!-- SECRET-COMMENT-456 --><t:DistinguishedFolderId Id="x"'
    )
    body = _get_folder(_dist("archive", extra))
    await _post(client, body)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "name=archive" in text
    for secret in ("SECRET-CHANGEKEY-123", "SECRET-COMMENT-456", "EmailAddress", "BaseShape"):
        assert secret not in text
    # Credentials never appear either.
    assert "pw" not in text
    assert AUTH not in text and AUTH.split()[1] not in text


async def test_a_repeat_is_logged_once_until_the_window_passes(
    ews: Fixture, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    _factory, client = ews
    caplog.set_level(logging.INFO, logger=LOGGER)
    now = [1000.0]
    monkeypatch.setattr(ews_folders, "_clock", lambda: now[0])

    for _ in range(5):  # a client stuck in a retry loop
        await _post(client, _get_folder(_dist("archive")))
    assert len(_lines(caplog)) == 1

    await _post(client, _get_folder(_dist("journalx")))  # another name: its own line
    assert len(_lines(caplog)) == 2

    now[0] += ews_folders._UNRESOLVED_REPEAT_SECONDS + 1
    await _post(client, _get_folder(_dist("archive")))  # long enough later: again
    assert len(_lines(caplog)) == 3


async def test_the_same_name_in_another_operation_is_its_own_line(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = ews
    caplog.set_level(logging.INFO, logger=LOGGER)
    await _post(client, _get_folder(_dist("archive")))
    await _post(
        client,
        '<m:FindFolder Traversal="Shallow"><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape>'
        f"</m:FolderShape><m:ParentFolderIds>{_dist('archive')}</m:ParentFolderIds></m:FindFolder>",
    )
    await _post(
        client,
        "<m:SyncFolderItems><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
        f"<m:SyncFolderId>{_dist('archive')}</m:SyncFolderId>"
        "<m:MaxChangesReturned>10</m:MaxChangesReturned></m:SyncFolderItems>",
    )
    await _post(
        client,
        "<m:Subscribe><m:PullSubscriptionRequest>"
        f"<t:FolderIds>{_dist('archive')}</t:FolderIds>"
        "<t:EventTypes><t:EventType>NewMailEvent</t:EventType></t:EventTypes>"
        "<t:Timeout>5</t:Timeout></m:PullSubscriptionRequest></m:Subscribe>",
    )
    ops = [line.split(" op=")[1].split(" ")[0] for line in _lines(caplog)]
    assert ops == ["GetFolder", "FindFolder", "SyncFolderItems", "Subscribe"]


async def test_the_whole_process_is_capped_per_window(
    ews: Fixture, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Crafted distinct names cannot flood the log: at most a burst per window."""
    _factory, client = ews
    caplog.set_level(logging.INFO, logger=LOGGER)
    now = [50.0]
    monkeypatch.setattr(ews_folders, "_clock", lambda: now[0])
    letters = "abcdefghijklmnopqrstuvwxyz"
    names = [a + b + c for a in letters[:4] for b in letters[:4] for c in letters[:4]]  # 64
    await _post(client, _get_folder(*(_dist(n) for n in names)))
    assert len(_lines(caplog)) == ews_folders._UNRESOLVED_BURST

    now[0] += ews_folders._UNRESOLVED_WINDOW_SECONDS + 1  # a new window admits more
    await _post(client, _get_folder(*(_dist(n) for n in names)))
    assert len(_lines(caplog)) == 2 * ews_folders._UNRESOLVED_BURST


async def test_a_lookup_outside_a_request_still_logs_without_a_requester(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    factory, _client = ews
    caplog.set_level(logging.INFO, logger=LOGGER)
    with session_scope(factory) as session:
        mailbox = session.scalars(select(Mailbox)).one()
        assert folder_for_distinguished_name(session, mailbox, "archive") is None
        assert folder_for_distinguished_name(session, mailbox, "inbox") is not None
    assert _lines(caplog) == ["distinguished folder not found: name=archive op=- user=- ua=-"]


async def test_nothing_is_logged_when_info_is_off(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    _factory, client = ews
    caplog.set_level(logging.WARNING, logger=LOGGER)
    await _post(client, _get_folder(_dist("archive")))
    assert _lines(caplog) == []
    assert ews_folders._logged_at == {}  # and the dedup memory is not touched either
