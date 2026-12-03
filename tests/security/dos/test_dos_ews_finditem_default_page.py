"""The default page of FindItem, and the controls around it.

``test_dos_ews_finditem_no_view_whole_folder.py`` is the attack side (no view, or a view with no
usable page size, over 1,100 messages: at most 1,000 come back, and the answer says it was cut).
This file pins the rest of the approved fix, with the same figures: 1,000 is Exchange's default
FindCountLimit and what a CalendarView already answers.

* a folder at or under the limit is answered whole and byte for byte as before (no view: the root
  element carries ``TotalItemsInView`` and ``IncludesLastItemInRange`` only);
* over it, the first page comes back with ``IncludesLastItemInRange="false"`` and the client pages
  on from there -- the next page is a view with an offset;
* ``MaxEntriesReturned`` is held to the limit, whatever the view: indexed from either end,
  fractional, and every way FindItem has of listing a folder (a sorted or grouped request, which
  materialize the list, and a ContactsView);
* a proper paging view under the limit is unchanged;
* the page limit bounds ONE parent folder; a request that names the same folder again and again
  would be a page each, so the parents are bounded too: at most 100 are answered (repeats counted)
  and, across all of them, 64 MiB of answer. Each parent past either gets its own
  ``FindItemResponseMessage`` with ``ErrorBatchProcessingStopped``, so a client matching answers
  to parents by position stays right ([MS-OXWSSRCH] says only "one or more folders"; no limit and
  no error is documented, so the code is the one GetItem and GetAttachment use).
"""

from __future__ import annotations

import base64
import re
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from xml.etree.ElementTree import fromstring

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.operations import base
from pyexchangeserver.ews.paging import FractionalView, IndexedView, paginate
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

OWNER = "mallory@example.com"

#: The page limit (Exchange's FindCountLimit), and folders of 5, exactly that many, and more.
LIMIT = 1_000
SMALL, FULL, OVER = 5, 1_000, 1_100
#: Parent folders one FindItem is answered for, and bytes of answer across them (see above).
PARENT_CAP = 100
ANSWER_BYTES = 64 * 1024 * 1024

SERVED = ("Success", "NoError")
STOPPED = ("Error", "ErrorBatchProcessingStopped")


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> Iterator[sessionmaker[Session]]:
    """One mailbox read by every test of the module: an Inbox of 1,100 messages, Sent Items of 5,
    Deleted Items of exactly 1,000 and a Contacts folder of 1,100 contacts."""
    path = tmp_path_factory.mktemp("dos9") / "ews.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{path}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, OWNER, "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        start = datetime(2026, 1, 1, tzinfo=UTC)
        for role, count in (
            (SpecialFolder.INBOX, OVER),
            (SpecialFolder.SENT, SMALL),
            (SpecialFolder.DELETED, FULL),
        ):
            folder = folder_by_role(session, mailbox.id, role)
            assert folder is not None
            for number in range(count):
                create_item(
                    session,
                    folder=folder,
                    subject=f"message {number:04d}",
                    date_received=start + timedelta(seconds=number),
                )
        contacts = folder_by_role(session, mailbox.id, SpecialFolder.CONTACTS)
        assert contacts is not None
        for number in range(OVER):
            create_item(
                session,
                folder=contacts,
                message_class="IPM.Contact",
                subject=f"contact {number:04d}",
                properties=[
                    ItemProperty(
                        prop_key="eas:Contacts:FileAs",
                        prop_type=0x1F,
                        value_text=f"contact {number:04d}",
                    )
                ],
            )
    yield factory
    engine.dispose()


@pytest_asyncio.fixture
async def client(database: sessionmaker[Session]) -> AsyncIterator[TestClient]:
    test_client = TestClient(TestServer(build_ews_app(database)))
    await test_client.start_server()
    try:
        yield test_client
    finally:
        await test_client.close()


async def _find(
    client: TestClient, folder: str, view: str = "", extra: str = ""
) -> tuple[str, list[str]]:
    """FindItem(``folder``, IdOnly) with ``view`` / ``extra`` (view, sort and group elements):
    the ``m:RootFolder`` start tag and the ItemIds of the answer, in order."""
    body_xml = (
        '<m:FindItem Traversal="Shallow">'
        "<m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
        f"{view}{extra}"
        f'<m:ParentFolderIds><t:DistinguishedFolderId Id="{folder}"/></m:ParentFolderIds>'
        "</m:FindItem>"
    )
    token = base64.b64encode(f"{OWNER}:pw".encode()).decode("ascii")
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope(body_xml).encode("utf-8"),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )
    body = (await response.read()).decode("utf-8")
    assert response.status == 200
    assert 'ResponseClass="Success"' in body, body[:600]
    root = re.search(r"<m:RootFolder[^>]*>", body)
    assert root is not None, body[:600]
    return root.group(0), re.findall(r'<t:ItemId Id="([^"]+)"', body)


def _indexed(offset: int = 0, size: int | None = None, base: str = "Beginning") -> str:
    attribute = "" if size is None else f' MaxEntriesReturned="{size}"'
    return f'<m:IndexedPageItemView{attribute} Offset="{offset}" BasePoint="{base}"/>'


def _root(attributes: str) -> str:
    return f"<m:RootFolder {attributes}>"


# --------------------------------------------------------------------------- #
# No view
# --------------------------------------------------------------------------- #


async def test_a_small_folder_without_a_view_is_answered_whole_as_before(
    client: TestClient,
) -> None:
    root, ids = await _find(client, "sentitems")
    assert root == _root(f'TotalItemsInView="{SMALL}" IncludesLastItemInRange="true"')
    assert len(ids) == SMALL


async def test_a_folder_of_exactly_the_limit_is_answered_whole(client: TestClient) -> None:
    root, ids = await _find(client, "deleteditems")
    assert root == _root(f'TotalItemsInView="{FULL}" IncludesLastItemInRange="true"')
    assert len(ids) == FULL


async def test_a_longer_folder_gets_its_first_page_and_the_client_pages_on(
    client: TestClient,
) -> None:
    root, first = await _find(client, "inbox")
    assert root == _root(f'TotalItemsInView="{OVER}" IncludesLastItemInRange="false"')
    assert len(first) == LIMIT

    root, rest = await _find(client, "inbox", _indexed(offset=LIMIT))
    assert root == _root(
        f'IndexedPagingOffset="{OVER}" TotalItemsInView="{OVER}" IncludesLastItemInRange="true"'
    )
    assert len(rest) == OVER - LIMIT
    assert len(set(first) | set(rest)) == OVER  # every message once, none twice


# --------------------------------------------------------------------------- #
# A view
# --------------------------------------------------------------------------- #


async def test_a_paging_view_under_the_limit_is_unchanged(client: TestClient) -> None:
    root, ids = await _find(client, "inbox", _indexed(offset=0, size=100))
    assert root == _root(
        f'IndexedPagingOffset="100" TotalItemsInView="{OVER}" IncludesLastItemInRange="false"'
    )
    assert len(ids) == 100
    root, ids = await _find(client, "inbox", _indexed(offset=1050, size=100))
    assert root == _root(
        f'IndexedPagingOffset="{OVER}" TotalItemsInView="{OVER}" IncludesLastItemInRange="true"'
    )
    assert len(ids) == OVER - 1050


@pytest.mark.parametrize("asked", [LIMIT, LIMIT + 1, 2_147_483_647])
async def test_maxentriesreturned_is_held_to_the_limit(client: TestClient, asked: int) -> None:
    root, ids = await _find(client, "inbox", _indexed(size=asked))
    assert root == _root(
        f'IndexedPagingOffset="{LIMIT}" TotalItemsInView="{OVER}" IncludesLastItemInRange="false"'
    )
    assert len(ids) == LIMIT


async def test_the_end_of_the_folder_without_a_size_is_the_limit_too(client: TestClient) -> None:
    """The Inbox is listed newest first; from the End the page is the OLDEST 1,000 of it."""
    _root_tag, everything = await _find(client, "inbox", _indexed(size=LIMIT))
    _root_tag, rest = await _find(client, "inbox", _indexed(offset=LIMIT))
    root, ids = await _find(client, "inbox", _indexed(base="End"))
    assert root == _root(
        f'IndexedPagingOffset="{LIMIT}" TotalItemsInView="{OVER}" IncludesLastItemInRange="false"'
    )
    assert ids == (everything + rest)[OVER - LIMIT :]


async def test_a_fractional_view_without_a_size_is_the_limit_too(client: TestClient) -> None:
    root, ids = await _find(
        client, "inbox", '<m:FractionalPageItemView Numerator="0" Denominator="1"/>'
    )
    assert root == _root(
        f'NumeratorOffset="{LIMIT}" AbsoluteDenominator="{OVER}" TotalItemsInView="{OVER}" '
        'IncludesLastItemInRange="false"'
    )
    assert len(ids) == LIMIT
    # From the middle the rest is under the limit: the whole of it, as before.
    root, ids = await _find(
        client, "inbox", '<m:FractionalPageItemView Numerator="1" Denominator="2"/>'
    )
    assert root == _root(
        f'NumeratorOffset="{OVER}" AbsoluteDenominator="{OVER}" TotalItemsInView="{OVER}" '
        'IncludesLastItemInRange="true"'
    )
    assert len(ids) == OVER - OVER // 2


# --------------------------------------------------------------------------- #
# The other ways FindItem lists a folder
# --------------------------------------------------------------------------- #


async def test_a_sorted_request_without_a_view_is_cut_too(client: TestClient) -> None:
    order = (
        '<m:SortOrder><t:FieldOrder Order="Ascending"><t:FieldURI FieldURI="item:Subject"/>'
        "</t:FieldOrder></m:SortOrder>"
    )
    root, ids = await _find(client, "inbox", extra=order)
    assert root == _root(f'TotalItemsInView="{OVER}" IncludesLastItemInRange="false"')
    assert len(ids) == LIMIT
    root, ids = await _find(client, "inbox", _indexed(size=2_147_483_647), extra=order)
    assert root == _root(
        f'IndexedPagingOffset="{LIMIT}" TotalItemsInView="{OVER}" IncludesLastItemInRange="false"'
    )
    assert len(ids) == LIMIT


async def test_a_grouped_request_without_a_view_is_cut_too(client: TestClient) -> None:
    group = (
        '<m:DistinguishedGroupBy Order="Ascending"><t:StandardGroupBy>ConversationTopic'
        "</t:StandardGroupBy></m:DistinguishedGroupBy>"
    )
    root, ids = await _find(client, "inbox", extra=group)
    assert root == _root(f'TotalItemsInView="{OVER}" IncludesLastItemInRange="false"')
    assert len(ids) == LIMIT


async def test_a_contacts_view_without_a_size_is_cut_at_the_limit(client: TestClient) -> None:
    root, ids = await _find(client, "contacts", "<m:ContactsView/>")
    assert root == _root(f'TotalItemsInView="{OVER}" IncludesLastItemInRange="false"')
    assert len(ids) == LIMIT
    root, ids = await _find(client, "contacts", '<m:ContactsView MaxEntriesReturned="2147483647"/>')
    assert root == _root(f'TotalItemsInView="{OVER}" IncludesLastItemInRange="false"')
    assert len(ids) == LIMIT


async def test_a_contacts_view_with_a_size_under_the_limit_is_unchanged(client: TestClient) -> None:
    root, ids = await _find(client, "contacts", '<m:ContactsView MaxEntriesReturned="5"/>')
    assert root == _root(f'TotalItemsInView="{OVER}" IncludesLastItemInRange="false"')
    assert len(ids) == 5
    root, ids = await _find(
        client, "contacts", '<m:ContactsView InitialName="contact 0010" FinalName="contact 0019"/>'
    )
    assert root == _root('TotalItemsInView="10" IncludesLastItemInRange="true"')
    assert len(ids) == 10


# --------------------------------------------------------------------------- #
# The arithmetic itself: FindFolder shares it and passes no ceiling
# --------------------------------------------------------------------------- #


def test_paginate_without_a_ceiling_is_unbounded_as_before() -> None:
    page = paginate(5_000, None)
    assert (page.start, page.stop, page.includes_last) == (0, 5_000, True)
    assert page.attributes == 'TotalItemsInView="5000" IncludesLastItemInRange="true"'
    page = paginate(5_000, IndexedView(None, 0, "Beginning"))
    assert (page.start, page.stop, page.includes_last) == (0, 5_000, True)
    page = paginate(5_000, FractionalView(None, 0, 1))
    assert (page.start, page.stop, page.includes_last) == (0, 5_000, True)


def test_paginate_with_a_ceiling_cuts_a_longer_result_and_says_so() -> None:
    assert paginate(999, None, max_rows=LIMIT).includes_last
    assert paginate(LIMIT, None, max_rows=LIMIT).includes_last
    page = paginate(LIMIT + 1, None, max_rows=LIMIT)
    assert (page.start, page.stop, page.includes_last) == (0, LIMIT, False)
    assert page.attributes == f'TotalItemsInView="{LIMIT + 1}" IncludesLastItemInRange="false"'
    # A size under the ceiling stands; none, or a bigger one, is the ceiling.
    assert paginate(5_000, IndexedView(10, 0, "Beginning"), max_rows=LIMIT).stop == 10
    assert paginate(5_000, IndexedView(None, 0, "Beginning"), max_rows=LIMIT).stop == LIMIT
    assert paginate(5_000, IndexedView(LIMIT * 3, 40, "Beginning"), max_rows=LIMIT).stop == 1_040
    assert paginate(5_000, FractionalView(None, 1, 2), max_rows=LIMIT).stop == 2_500 + LIMIT


# --------------------------------------------------------------------------- #
# Several parent folders in one request
# --------------------------------------------------------------------------- #


async def _find_parents(
    client: TestClient, parents: list[str], view: str = ""
) -> list[tuple[tuple[str, str], dict[str, str], list[str]]]:
    """FindItem(IdOnly) over ``parents`` (distinguished names): per ``FindItemResponseMessage`` in
    order, ``(ResponseClass, ResponseCode)``, the attributes of its ``m:RootFolder`` (none for an
    Error) and its ItemIds."""
    body_xml = (
        '<m:FindItem Traversal="Shallow">'
        "<m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
        f"{view}"
        "<m:ParentFolderIds>"
        + "".join(f'<t:DistinguishedFolderId Id="{name}"/>' for name in parents)
        + "</m:ParentFolderIds></m:FindItem>"
    )
    token = base64.b64encode(f"{OWNER}:pw".encode()).decode("ascii")
    response = await client.post(
        EWS_PATH,
        data=build_request_envelope(body_xml).encode("utf-8"),
        headers={"Authorization": f"Basic {token}", "Content-Type": "text/xml"},
    )
    assert response.status == 200
    document = fromstring(await response.read())
    answers = []
    for message in document.iter(f"{{{NS_M}}}FindItemResponseMessage"):
        root = message.find(f"{{{NS_M}}}RootFolder")
        answers.append(
            (
                (
                    message.get("ResponseClass", ""),
                    message.findtext(f"{{{NS_M}}}ResponseCode") or "",
                ),
                dict(root.attrib) if root is not None else {},
                [item.get("Id", "") for item in message.iter(f"{{{NS_T}}}ItemId")],
            )
        )
    return answers


async def test_parents_at_the_cap_are_all_answered(client: TestClient) -> None:
    answers = await _find_parents(client, ["sentitems"] * PARENT_CAP)
    assert [answer[0] for answer in answers] == [SERVED] * PARENT_CAP
    assert {tuple(answer[1].items()) for answer in answers} == {
        (("TotalItemsInView", str(SMALL)), ("IncludesLastItemInRange", "true"))
    }
    assert {len(answer[2]) for answer in answers} == {SMALL}


async def test_parents_past_the_cap_each_get_a_stopped_message(client: TestClient) -> None:
    """One answer per parent, in order -- also for a folder that names nothing (not looked up)."""
    parents = ["sentitems"] * PARENT_CAP + ["sentitems", "no-such-folder", "inbox"]
    answers = await _find_parents(client, parents)
    assert [answer[0] for answer in answers] == [SERVED] * PARENT_CAP + [STOPPED] * 3
    assert all(answer[1] == {} and answer[2] == [] for answer in answers[PARENT_CAP:])


async def test_a_few_parents_are_answered_one_each_in_order_as_before(client: TestClient) -> None:
    """The answers of one request are those of the same folders asked one at a time, in order
    (a folder that does not exist fails alone, with the code it always had)."""
    parents = ["sentitems", "deleteditems", "no-such-folder", "sentitems", "deleteditems"]
    together = await _find_parents(client, parents)
    assert [answer[0] for answer in together] == [
        SERVED,
        SERVED,
        ("Error", "ErrorFolderNotFound"),
        SERVED,
        SERVED,
    ]
    assert together[0][1] == {"TotalItemsInView": str(SMALL), "IncludesLastItemInRange": "true"}
    assert len(together[1][2]) == FULL
    for answer, name in zip(together, parents, strict=True):
        assert [answer] == await _find_parents(client, [name])


async def test_the_byte_budget_runs_across_the_parents(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each page of the Inbox is ~130 KB of IdOnly answer: a 300 KB budget serves three of eight
    (the one that crosses it is kept) and stops the rest -- the same page asked for again and
    again no longer adds up to more than the budget."""
    monkeypatch.setattr(base, "MAX_ANSWER_BYTES", 300_000)
    answers = await _find_parents(client, ["inbox"] * 8)
    outcomes = [answer[0] for answer in answers]
    served = outcomes.count(SERVED)
    assert 1 < served < 8
    assert outcomes == [SERVED] * served + [STOPPED] * (8 - served)
    assert {len(answer[2]) for answer in answers[:served]} == {LIMIT}
