"""EWS FindItem without a paging view answers with the WHOLE folder.

Attacker: any account with valid credentials for its OWN mailbox (a family or test account).
Nothing to prepare but mail in its own Inbox -- and a mailbox that big is not hard to reach: each
message is one send to oneself, and a long-lived real mailbox gets there on its own.

``ews/paging.py`` ``paginate(total, None)`` is ``Page(0, total, True, ...)``: no view means one
page that holds everything, and ``ews/operations/finditem.py`` ``_page`` then runs
``.offset(0).limit(total)`` and serializes every row into one string, which is joined and sent
only when complete. The repo's own client docstring records it ("no view is sent and the server
returns one unbounded page"). The request is ~180 bytes; the answer is ~3.4 KB per message in the
default shape and, measured on this code, ~21 KiB of peak memory per message (tracemalloc, server
and test client together: 1,200 messages 24.7 MiB, 3,000 messages 62.0 MiB, so linear).
Extrapolated, a mailbox of 100,000 messages -- a normal size for one kept for years -- peaks near
2 GB for ONE request against a service capped at 2 GB. Every other bounded EWS view already has a
ceiling: CalendarView answers at most ``_CALENDAR_VIEW_MAX_ENTRIES`` = 1,000 rows (Exchange's own
FindCountLimit) and says ``IncludesLastItemInRange="false"`` when it cut the list.

Secure behaviour asserted (first test): a FindItem with no paging view over a folder of 1,100
messages answers at most ``SANE_PAGE`` = 1,000 items -- the default page Exchange uses -- and
says it did not reach the end (``IncludesLastItemInRange="false"``), so a client that does not
page is told the list continues instead of being silently shown a prefix. 1,000 is the bound
because it is the figure the spec's own plan names (Exchange's) and the one CalendarView already
uses; a fix that picks a smaller page passes too.

The second test is BEYOND the literal wording of the plan ("a default page for FindItem without a
view"): it asserts the same ceiling for a view that names no page size, or one so large it is no
size at all (``MaxEntriesReturned="2147483647"``, the largest ``xs:int``). Today all three answer
the whole folder, so a default page applied only to the no-view case is undone by one attribute.
The fix clamps ``MaxEntriesReturned`` as CalendarView already does
(``max_entries = min(asked, max_entries)``). If the owner decides to cap the no-view case only,
remove this test and record the decision (never xfail).
"""

from __future__ import annotations

import base64
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.soap import build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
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

ATTACKER = "mallory@example.com"

#: Messages in the Inbox: more than the default page, so a cut is visible. 1,100 rather than 1,001
#: so that a page of 1,000 plus the remainder cannot be mistaken for "everything".
FOLDER_ITEMS = 1_100
#: Exchange's own FindCountLimit and this server's own CalendarView ceiling.
SANE_PAGE = 1_000

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ATTACKER, "pw")
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        start = datetime(2026, 1, 1, tzinfo=UTC)
        for number in range(FOLDER_ITEMS):
            create_item(
                session,
                folder=inbox,
                subject=f"message {number}",
                date_received=start + timedelta(seconds=number),
            )
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()
        engine.dispose()


def _auth() -> dict[str, str]:
    token = base64.b64encode(f"{ATTACKER}:pw".encode()).decode("ascii")
    return {"Authorization": f"Basic {token}", "Content-Type": "text/xml"}


async def _find_item(client: TestClient, view: str) -> tuple[int, str, int]:
    """FindItem(inbox, IdOnly) with ``view`` (an optional paging element): the HTTP status, the
    ``m:RootFolder`` start tag and how many ``t:Message`` items the answer holds."""
    body_xml = (
        '<m:FindItem Traversal="Shallow">'
        "<m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
        f"{view}"
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds>'
        "</m:FindItem>"
    )
    response = await client.post(
        EWS_PATH, data=build_request_envelope(body_xml).encode("utf-8"), headers=_auth()
    )
    body = (await response.read()).decode("utf-8")
    root = re.search(r"<m:RootFolder[^>]*>", body)
    return response.status, root.group(0) if root else "", body.count("<t:Message>")


async def test_dos9_finditem_without_a_view_does_not_answer_the_whole_folder(ews: Fixture) -> None:
    """No paging view over 1,100 messages: at most 1,000 come back, and it says it was cut."""
    _factory, client = ews

    # Control: the folder really holds 1,100 and an explicit small page works, so the failure
    # below is the missing default and not the setup.
    status, _root, paged = await _find_item(
        client, '<m:IndexedPageItemView MaxEntriesReturned="100" Offset="0" BasePoint="Beginning"/>'
    )
    assert (status, paged) == (200, 100)

    status, root, served = await _find_item(client, "")
    assert status == 200
    assert served <= SANE_PAGE, (
        f"a FindItem with NO paging view over a folder of {FOLDER_ITEMS} messages answered all "
        f"{served} of them in one response (a sane default page is {SANE_PAGE}); the request is "
        "~180 bytes and the answer costs ~21 KiB of memory per message, which extrapolates to "
        "~2 GB at 100,000 messages"
    )
    assert 'IncludesLastItemInRange="false"' in root, (
        f"the answer was cut to {served} of {FOLDER_ITEMS} but does not say so: {root}"
    )


@pytest.mark.parametrize(
    "view",
    [
        pytest.param(
            '<m:IndexedPageItemView MaxEntriesReturned="2147483647" Offset="0" '
            'BasePoint="Beginning"/>',
            id="indexed-max-entries-2147483647",
        ),
        pytest.param(
            '<m:IndexedPageItemView Offset="0" BasePoint="Beginning"/>',
            id="indexed-no-max-entries",
        ),
        pytest.param(
            '<m:FractionalPageItemView Numerator="0" Denominator="1"/>',
            id="fractional-no-max-entries",
        ),
    ],
)
async def test_dos9_a_view_with_no_page_size_does_not_bypass_the_default_page(
    ews: Fixture, view: str
) -> None:
    """BEYOND the plan's wording: a page size that is absent or enormous gets the same ceiling."""
    _factory, client = ews
    status, _root, served = await _find_item(client, view)
    assert status == 200
    assert served <= SANE_PAGE, (
        f"a FindItem whose paging view names no usable page size ({view}) answered all {served} "
        f"of the folder's {FOLDER_ITEMS} messages (a sane ceiling is {SANE_PAGE}); a default page "
        "that covers only the no-view case is bypassed by this one attribute"
    )
