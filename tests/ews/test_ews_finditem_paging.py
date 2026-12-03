"""FindItem paging views ([MS-OXWSSRCH] 2.2.4.14 / 2.2.4.16): the fractional view is
honoured, a number no view can use is the view's own error (it used to be an HTTP 500), and a
seek-to-condition view -- a Restriction the server does not evaluate -- is refused rather than
answered with a page from the wrong place.

The page arithmetic is :mod:`pyexchangeserver.ews.paging`, shared with FindFolder.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    SpecialFolder,
    User,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]
ALICE = "alice@example.com"
_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'paging.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _seed(factory: sessionmaker[Session], count: int) -> None:
    """``count`` inbox messages s0..s{n-1}, received in that order."""
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == ALICE))
        assert user is not None and user.mailbox is not None
        inbox = folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        for index in range(count):
            create_item(
                session,
                folder=inbox,
                message_class="IPM.Note",
                subject=f"s{index}",
                date_received=_EPOCH + timedelta(minutes=index),
            )


async def _find(client: TestClient, view: str, extra: str = "") -> Element:
    response = await EwsClient(client, username=ALICE, password="pw").call(
        '<m:FindItem Traversal="Shallow"><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape>'
        '<t:AdditionalProperties><t:FieldURI FieldURI="item:Subject"/></t:AdditionalProperties>'
        f"</m:ItemShape>{view}{extra}"
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds></m:FindItem>'
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('FindItemResponseMessage')}")
    return message


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _subjects(message: Element) -> list[str]:
    root = message.find(_m("RootFolder"))
    assert root is not None
    return [node.findtext(_t("Subject")) or "" for node in root.iter(_t("Message"))]


def _root(message: Element) -> Element:
    root = message.find(_m("RootFolder"))
    assert root is not None
    return root


# --------------------------------------------------------------------------- #
# FractionalPageItemView
# --------------------------------------------------------------------------- #


async def test_a_fractional_view_starts_at_its_fraction_of_the_result(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, 10)

    message = await _find(
        client, '<m:FractionalPageItemView Numerator="1" Denominator="2" MaxEntriesReturned="3"/>'
    )
    assert message.get("ResponseClass") == "Success"
    # (the folder is listed newest first: s9 .. s0, and half way down is s4)
    assert _subjects(message) == ["s4", "s3", "s2"]
    root = _root(message)
    assert root.get("NumeratorOffset") == "8"
    assert root.get("AbsoluteDenominator") == "10"
    assert root.get("TotalItemsInView") == "10"
    assert root.get("IncludesLastItemInRange") == "false"
    assert root.get("IndexedPagingOffset") is None  # that is the indexed view's answer


async def test_a_fractional_view_without_a_maximum_runs_to_the_end(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, 4)

    message = await _find(client, '<m:FractionalPageItemView Numerator="3" Denominator="4"/>')
    assert _subjects(message) == ["s0"]  # (s3 s2 s1 s0: three quarters down is the last)
    assert _root(message).get("IncludesLastItemInRange") == "true"


async def test_a_fractional_view_pages_over_a_sorted_result(ews: Fixture) -> None:
    """The fraction is a position in the ORDERED result, so the sort comes first."""
    factory, client = ews
    _seed(factory, 4)

    message = await _find(
        client,
        '<m:FractionalPageItemView Numerator="1" Denominator="2" MaxEntriesReturned="2"/>',
        '<m:SortOrder><t:FieldOrder Order="Descending"><t:FieldURI FieldURI="item:Subject"/>'
        "</t:FieldOrder></m:SortOrder>",
    )
    assert _subjects(message) == ["s1", "s0"]  # descending: s3 s2 | s1 s0


@pytest.mark.parametrize(
    "attributes",
    [
        'Numerator="3" Denominator="2"',  # a numerator past the denominator
        'Numerator="-1" Denominator="2"',
        'Numerator="1" Denominator="0"',
        'Numerator="1" Denominator="-4"',
        'Numerator="x" Denominator="2"',
        'Numerator="1" Denominator="99999999999999999999"',
    ],
)
async def test_an_unusable_fractional_view_is_its_own_error(ews: Fixture, attributes: str) -> None:
    factory, client = ews
    _seed(factory, 2)

    message = await _find(client, f"<m:FractionalPageItemView {attributes}/>")
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorInvalidFractionalPagingParameters"


async def test_a_fractional_view_with_a_bad_maximum_is_the_paging_maxrows_error(
    ews: Fixture,
) -> None:
    factory, client = ews
    _seed(factory, 2)

    message = await _find(
        client, '<m:FractionalPageItemView Numerator="0" Denominator="2" MaxEntriesReturned="0"/>'
    )
    assert _code(message) == "ErrorInvalidPagingMaxRows"


# --------------------------------------------------------------------------- #
# A number outside xs:int was an HTTP 500
# --------------------------------------------------------------------------- #


async def test_an_offset_beyond_xs_int_is_the_indexed_paging_error_not_a_500(
    ews: Fixture,
) -> None:
    factory, client = ews
    _seed(factory, 2)

    for offset in ("99999999999999999999", "2147483648", "9223372036854775808"):
        message = await _find(
            client,
            f'<m:IndexedPageItemView MaxEntriesReturned="5" Offset="{offset}" '
            'BasePoint="Beginning"/>',
        )
        assert message.get("ResponseClass") == "Error", offset
        assert _code(message) == "ErrorInvalidIndexedPagingParameters", offset


async def test_the_largest_offset_xs_int_allows_is_an_empty_page(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, 2)

    message = await _find(
        client,
        '<m:IndexedPageItemView MaxEntriesReturned="5" Offset="2147483647" BasePoint="Beginning"/>',
    )
    assert message.get("ResponseClass") == "Success"
    assert _subjects(message) == []
    assert _root(message).get("TotalItemsInView") == "2"
    assert _root(message).get("IncludesLastItemInRange") == "true"


async def test_a_maximum_beyond_xs_int_is_the_maxrows_error(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, 2)

    message = await _find(
        client,
        '<m:IndexedPageItemView MaxEntriesReturned="99999999999999999999" Offset="0" '
        'BasePoint="Beginning"/>',
    )
    assert _code(message) == "ErrorInvalidPagingMaxRows"


# --------------------------------------------------------------------------- #
# The views that cannot be combined, and the one that cannot be evaluated
# --------------------------------------------------------------------------- #


async def test_two_paging_views_are_refused(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, 2)

    message = await _find(
        client,
        '<m:IndexedPageItemView Offset="0" BasePoint="Beginning"/>'
        '<m:FractionalPageItemView Numerator="0" Denominator="1"/>',
    )
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorInvalidArgument"


async def test_a_seek_to_condition_view_is_refused_not_answered_from_the_top(
    ews: Fixture,
) -> None:
    factory, client = ews
    _seed(factory, 3)

    message = await _find(
        client,
        '<m:SeekToConditionPageItemView MaxEntriesReturned="2" BasePoint="Beginning"><t:Condition>'
        '<t:IsEqualTo><t:FieldURI FieldURI="item:Subject"/><t:FieldURIOrConstant>'
        '<t:Constant Value="s2"/></t:FieldURIOrConstant></t:IsEqualTo></t:Condition>'
        "</m:SeekToConditionPageItemView>",
    )
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorUnsupportedQueryFilter"


async def test_findfolder_shares_the_xs_int_rule(ews: Fixture) -> None:
    """The arithmetic is shared with FindFolder, so its views answer the same way."""
    _factory, client = ews

    response = await EwsClient(client, username=ALICE, password="pw").call(
        '<m:FindFolder Traversal="Shallow"><m:FolderShape><t:BaseShape>IdOnly</t:BaseShape>'
        '</m:FolderShape><m:IndexedPageFolderView MaxEntriesReturned="5" '
        'Offset="99999999999999999999" BasePoint="Beginning"/>'
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="msgfolderroot"/></m:ParentFolderIds>'
        "</m:FindFolder>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('FindFolderResponseMessage')}")
    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorInvalidIndexedPagingParameters"
