"""The EAS query line.

* A base64 query with a byte outside ASCII in a text field used to escape as a
  ``UnicodeDecodeError`` and answer HTTP 500; it is a malformed query: HTTP 400.
* The plain-text query form carries the protocol version only in the
  ``MS-ASProtocolVersion`` header, which the server never read: such a client was served 16.1
  shapes whatever it said, and an unsupported version was not refused.
"""

from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote, unquote

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.commands import REGISTRY, EasContext
from pyexchangeserver.eas.protocol import version_at_least
from pyexchangeserver.eas.query import EasQuery, EasQueryError, build_base64_query, parse_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.store import (
    Device,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient]
AUTH = {"Authorization": "Basic " + base64.b64encode(b"alice@example.com:pw").decode("ascii")}


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _raw_query(
    *, device_id: bytes = b"Dev1", device_type: bytes = b"Phone", param: bytes | None = None
) -> str:
    """A base64 FolderSync query built byte by byte (so bytes outside ASCII can be put in)."""
    out = bytearray([161, 9]) + (0).to_bytes(2, "little")
    out += bytes([len(device_id)]) + device_id
    out += bytes([0])  # no policy key
    out += bytes([len(device_type)]) + device_type
    if param is not None:
        out += bytes([7, len(param)]) + param  # tag 7: Options
    return quote(base64.b64encode(bytes(out)).decode("ascii"), safe="")


def _folder_sync_body() -> bytes:
    request = Element("FolderHierarchy", "FolderSync")
    request.add(Element("FolderHierarchy", "SyncKey", text="0"))
    return encode(request)


# --------------------------------------------------------------------------- #
# A byte outside ASCII in a base64 query
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "kwargs",
    [
        {"device_id": b"Dev\xff1"},
        {"device_type": b"Ph\xc3\xb6ne"},  # UTF-8, not ASCII
        {"param": b"o\xe9"},
    ],
)
def test_non_ascii_text_in_a_base64_query_is_a_query_error(kwargs: dict[str, bytes]) -> None:
    with pytest.raises(EasQueryError):
        parse_query(unquote(_raw_query(**kwargs)))


@pytest.mark.parametrize(
    "kwargs",
    [{"device_id": b"Dev\xff1"}, {"device_type": b"Ph\xc3\xb6ne"}, {"param": b"o\xe9"}],
)
async def test_non_ascii_text_in_a_base64_query_answers_400_not_500(
    eas: Fixture, kwargs: dict[str, bytes]
) -> None:
    _factory, client = eas
    response = await client.post(
        f"{EAS_PATH}?{_raw_query(**kwargs)}", data=_folder_sync_body(), headers=AUTH
    )
    assert response.status == 400


async def test_an_ascii_raw_query_is_still_served(eas: Fixture) -> None:
    _factory, client = eas
    response = await client.post(
        f"{EAS_PATH}?{_raw_query()}", data=_folder_sync_body(), headers=AUTH
    )
    assert response.status == 200
    assert decode(await response.read()).find("Status") is not None


# --------------------------------------------------------------------------- #
# The protocol version in the plain-text query form
# --------------------------------------------------------------------------- #


def _plain_url(device_id: str = "PlainDev") -> str:
    return f"{EAS_PATH}?Cmd=FolderSync&User=alice&DeviceId={device_id}&DeviceType=Test"


async def test_plain_query_header_version_is_validated(eas: Fixture) -> None:
    _factory, client = eas
    for refused in ("14.1", "12.1", "2.5", "99.9", "sixteen"):
        response = await client.post(
            _plain_url(),
            data=_folder_sync_body(),
            headers={**AUTH, "MS-ASProtocolVersion": refused},
        )
        assert response.status == 400, refused
    for accepted in ("16.0", "16.1", " 16.1 "):
        response = await client.post(
            _plain_url(),
            data=_folder_sync_body(),
            headers={**AUTH, "MS-ASProtocolVersion": accepted},
        )
        assert response.status == 200, accepted


async def test_plain_query_header_version_reaches_the_device_record(eas: Fixture) -> None:
    factory, client = eas
    response = await client.post(
        _plain_url("VersionDev"),
        data=_folder_sync_body(),
        headers={**AUTH, "MS-ASProtocolVersion": "16.0"},
    )
    assert response.status == 200
    with session_scope(factory) as session:
        device = session.scalar(select(Device).where(Device.device_id == "VersionDev"))
        assert device is not None and device.protocol_version == "16.0"


async def test_plain_query_without_a_version_header_stays_accepted(eas: Fixture) -> None:
    _factory, client = eas
    response = await client.post(_plain_url(), data=_folder_sync_body(), headers=AUTH)
    assert response.status == 200


async def test_the_base64_version_byte_wins_over_the_header(eas: Fixture) -> None:
    _factory, client = eas
    query = EasQuery(
        command="FolderSync", device_id="B64", device_type="Test", protocol_version="16.1"
    )
    response = await client.post(
        f"{EAS_PATH}?{quote(build_base64_query(query), safe='')}",
        data=_folder_sync_body(),
        headers={**AUTH, "MS-ASProtocolVersion": "14.1"},
    )
    assert response.status == 200


async def test_the_header_version_gates_version_dependent_behaviour(
    eas: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The query's protocol_version is what ``version_at_least`` reads: a 16.0 plain-text client
    is a 16.0 client (before, it was the server's 16.1 whatever it said)."""
    seen: list[str | None] = []
    real = REGISTRY["FolderSync"]

    def spy(ctx: EasContext) -> Element | None:
        seen.append(ctx.query.protocol_version)
        return real(ctx)

    monkeypatch.setitem(REGISTRY, "FolderSync", spy)
    _factory, client = eas
    await client.post(
        _plain_url("GateDev"),
        data=_folder_sync_body(),
        headers={**AUTH, "MS-ASProtocolVersion": "16.0"},
    )
    assert seen == ["16.0"]
    assert version_at_least(seen[0], "16.0") and not version_at_least(seen[0], "16.1")
