"""FindItem without a SortOrder lists a folder newest first.

Exchange lists a folder by DateTimeReceived, descending, to the second (MTGS S01_TC04 looks for
"the" tentative response among the folder's items and expects the newest first). Items of one
second are newest-created first; paging counts from the top of that order (an IndexedPageItemView
from the Beginning is the newest page, from the End the oldest); an explicit SortOrder, a
QueryString, a ContactsView and a CalendarView keep their own orders.
"""

from __future__ import annotations

from sqlalchemy import select

from ews.test_ews_finditem_order import ALICE, Fixture, _field_order, _find, _seed, _subjects
from ews.test_ews_finditem_order import ews as ews  # noqa: PLC0414  (the fixture)
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.store import Item, SpecialFolder, User, session_scope
from pyexchangeserver.store.service import folder_by_role


def _attrs(message) -> dict[str, str]:  # type: ignore[no-untyped-def]
    root = message.find(f"{{{NS_M}}}RootFolder")
    assert root is not None
    return dict(root.attrib)


async def test_m10_the_default_order_is_newest_first(ews: Fixture) -> None:  # noqa: F811
    factory, client = ews
    for index, subject in enumerate(("oldest", "middle", "newest")):
        _seed(factory, subject=subject, received=index * 10)
    assert _subjects(await _find(client)) == ["newest", "middle", "oldest"]


async def test_m10_a_stored_date_wins_over_creation_order(ews: Fixture) -> None:  # noqa: F811
    """An item received earlier but created later (e.g. a message filed with an old received
    date) is older than one received later."""
    factory, client = ews
    _seed(factory, subject="received later", received=60)
    _seed(factory, subject="created later, received earlier", received=5)
    assert _subjects(await _find(client)) == ["received later", "created later, received earlier"]


async def test_m10_one_second_cannot_order_items_so_the_later_created_goes_first(
    ews: Fixture,  # noqa: F811
) -> None:
    """DateTimeReceived is served to the second: items of the same second are told apart by
    creation order, newest first -- even where the stored instants say otherwise within it."""
    factory, client = ews
    for subject in ("first", "second", "third"):
        _seed(factory, subject=subject, received=7)
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == ALICE))
        assert user is not None and user.mailbox is not None
        inbox = folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        rows = session.scalars(
            select(Item).where(Item.folder_id == inbox.id).order_by(Item.id)
        ).all()
        for offset, row in enumerate(rows):  # microseconds run AGAINST the creation order
            assert row.date_received is not None
            row.date_received = row.date_received.replace(microsecond=900_000 - offset * 300_000)
    assert _subjects(await _find(client)) == ["third", "second", "first"]


async def test_m10_paging_counts_from_the_top_of_that_order(ews: Fixture) -> None:  # noqa: F811
    factory, client = ews
    for index in range(5):
        _seed(factory, subject=f"m{index}", received=index)
    top = await _find(
        client,
        view='<m:IndexedPageItemView MaxEntriesReturned="2" Offset="0" BasePoint="Beginning"/>',
    )
    assert _subjects(top) == ["m4", "m3"]
    assert _attrs(top)["TotalItemsInView"] == "5"
    assert _attrs(top)["IndexedPagingOffset"] == "2"
    assert _attrs(top)["IncludesLastItemInRange"] == "false"
    middle = await _find(
        client,
        view='<m:IndexedPageItemView MaxEntriesReturned="2" Offset="2" BasePoint="Beginning"/>',
    )
    assert _subjects(middle) == ["m2", "m1"]
    last = await _find(
        client,
        view='<m:IndexedPageItemView MaxEntriesReturned="2" Offset="0" BasePoint="End"/>',
    )
    assert _subjects(last) == ["m1", "m0"]  # the End of the list is its oldest
    assert _attrs(last)["IncludesLastItemInRange"] == "false"
    reaching_the_top = await _find(
        client,
        view='<m:IndexedPageItemView MaxEntriesReturned="2" Offset="3" BasePoint="End"/>',
    )
    assert _subjects(reaching_the_top) == ["m4", "m3"]
    assert _attrs(reaching_the_top)["IncludesLastItemInRange"] == "true"
    fractional = await _find(
        client,
        view='<m:FractionalPageItemView MaxEntriesReturned="2" Numerator="3" Denominator="5"/>',
    )
    assert _subjects(fractional) == ["m1", "m0"]


async def test_m10_an_explicit_sort_order_still_wins(ews: Fixture) -> None:  # noqa: F811
    factory, client = ews
    for index, subject in enumerate(("b", "c", "a")):
        _seed(factory, subject=subject, received=index)
    ascending = await _find(client, sort=_field_order("item:Subject"))
    assert _subjects(ascending) == ["a", "b", "c"]
    oldest_first = await _find(client, sort=_field_order("item:DateTimeReceived"))
    assert _subjects(oldest_first) == ["b", "c", "a"]


async def test_m10_a_restricted_view_is_newest_first_too(ews: Fixture) -> None:  # noqa: F811
    factory, client = ews
    for index, subject in enumerate(("keep 1", "drop", "keep 2")):
        _seed(factory, subject=subject, received=index)
    restriction = (
        "<m:Restriction>"
        '<t:Contains ContainmentMode="Substring" ContainmentComparison="IgnoreCase">'
        '<t:FieldURI FieldURI="item:Subject"/><t:Constant Value="keep"/>'
        "</t:Contains></m:Restriction>"
    )
    response = await _find_with(client, restriction)
    assert _subjects(response) == ["keep 2", "keep 1"]


async def _find_with(client, restriction: str):  # type: ignore[no-untyped-def]
    body = (
        '<m:FindItem Traversal="Shallow">'
        "<m:ItemShape><t:BaseShape>Default</t:BaseShape></m:ItemShape>"
        f"{restriction}"
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds>'
        "</m:FindItem>"
    )
    response = await EwsClient(client, username=ALICE, password="pw").call(body)
    (message,) = response.findall(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}FindItemResponseMessage")
    return message


_ = NS_T


async def test_m10_the_sql_window_matches_the_whole_listing_page_by_page(ews: Fixture) -> None:  # noqa: F811
    """A larger folder, in several pages from both base points and as a fraction: every window is
    the same slice of ONE newest-first listing (dated items newest first, three to a second and
    told apart by creation order; items with no DateTimeReceived last, the later-created first).
    The database orders and cuts the window; this pins that it cuts what the whole listing says."""
    factory, client = ews
    _seed(factory, subject="n0", received=None)
    for index in range(150):
        _seed(factory, subject=f"s{index}", received=index // 3)
    _seed(factory, subject="n1", received=None)
    for index in range(150, 300):
        _seed(factory, subject=f"s{index}", received=index // 3)
    _seed(factory, subject="n2", received=None)
    _seed(factory, subject="n3", received=None)
    listing = [f"s{index}" for index in range(299, -1, -1)] + ["n3", "n2", "n1", "n0"]

    whole = await _find(client)
    assert _subjects(whole) == listing
    assert _attrs(whole)["TotalItemsInView"] == "304"

    for offset in range(0, 304, 50):
        page = await _find(
            client,
            view=f'<m:IndexedPageItemView MaxEntriesReturned="50" Offset="{offset}" '
            'BasePoint="Beginning"/>',
        )
        assert _subjects(page) == listing[offset : offset + 50], offset
        assert _attrs(page)["TotalItemsInView"] == "304"
        assert _attrs(page)["IncludesLastItemInRange"] == str(offset + 50 >= 304).lower()
    for offset in range(0, 304, 70):
        page = await _find(
            client,
            view=f'<m:IndexedPageItemView MaxEntriesReturned="50" Offset="{offset}" '
            'BasePoint="End"/>',
        )
        stop = max(0, 304 - offset)
        assert _subjects(page) == listing[max(0, stop - 50) : stop], offset
    for numerator in (0, 1, 2, 3):
        page = await _find(
            client,
            view=f'<m:FractionalPageItemView MaxEntriesReturned="40" Numerator="{numerator}" '
            'Denominator="4"/>',
        )
        start = 304 * numerator // 4
        assert _subjects(page) == listing[start : start + 40], numerator


async def test_m10_items_without_a_received_time_are_the_oldest(ews: Fixture) -> None:  # noqa: F811
    factory, client = ews
    _seed(factory, subject="undated first", received=None)
    _seed(factory, subject="dated", received=5)
    _seed(factory, subject="undated last", received=None)
    assert _subjects(await _find(client)) == ["dated", "undated last", "undated first"]
    page = await _find(
        client,
        view='<m:IndexedPageItemView MaxEntriesReturned="1" Offset="1" BasePoint="Beginning"/>',
    )
    assert _subjects(page) == ["undated last"]
