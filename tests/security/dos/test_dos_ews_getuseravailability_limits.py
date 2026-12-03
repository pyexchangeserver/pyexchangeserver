"""The entry cap and the rows per entry of GetUserAvailability, and the controls.

``test_dos_ews_getuseravailability_mailboxdata_count.py`` is the entry-count attack (1,100
entries, at most 1,000 answered). That test says the cap alone does not bound the answer -- one
open-ended daily series in the caller's own calendar and a ten-year window are 2,000 rows
(0.29 MiB) per entry -- and asks for the detail window or the rows per entry to be bounded too.
This file pins both halves of the approved fix, with the figures the specifications give:

* entries: the first 100 are answered ([MS-OXWAVLS]: the operation "restricts the total number of
  MailboxData elements to 100 entries by default"); each entry after them is answered
  ``ErrorMailboxDataArrayTooBig`` ([MS-OXWSCDATA]: "more than 100 entries are supplied in a
  MailboxDataArray"), so the answer still holds one ``FreeBusyResponse`` per entry, in order;
* rows: a calendar with more than 1,000 events in the window is ``ErrorResultSetTooBig`` for that
  mailbox, in any view ([MS-OXWSCDATA]: "the number of calendar entries for a given recipient
  exceeds the allowed limit of 1000. Reduce the window and try again"). Reading the calendar
  stops once the limit is passed, so a calendar of thousands of series is not expanded in full
  for an answer that is not given. There is no limit on the window itself: the rows bound the
  answer, and a wide window over a calendar with few events is answered as before;
* a calendar named twice (in another case, or by an alias) is read once.

Each scenario is a user who asks about his own address (always readable), so the calendars are
built once for the module.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from xml.etree.ElementTree import Element, tostring

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import freebusy
from pyexchangeserver.content.recurrence import DAILY, Recurrence
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.operations import getuseravailability
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.freebusy import busy_events, readable_calendar
from pyexchangeserver.store import (
    ItemProperty,
    Mailbox,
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

#: The entry cap and the row limit (see the module docstring).
ENTRY_CAP = 100
ROW_LIMIT = 1_000

#: Users: one event; exactly the row limit; one more; one open-ended daily series; thirty of them.
LIGHT = "light@example.com"
AT_LIMIT = "atlimit@example.com"
OVER_LIMIT = "overlimit@example.com"
SERIES = "series@example.com"
MANY_SERIES = "manyseries@example.com"

DAY = ("2026-08-01T00:00:00Z", "2026-08-02T00:00:00Z")
TEN_YEARS = ("2026-08-01T00:00:00Z", "2036-08-01T00:00:00Z")
HUNDRED_DAYS = ("2026-08-01T00:00:00Z", "2026-11-09T00:00:00Z")

SERVED = ("Success", "NoError")
STOPPED = ("Error", "ErrorMailboxDataArrayTooBig")
TOO_BIG = ("Error", "ErrorResultSetTooBig")


def _seed(factory: sessionmaker[Session], owner: str, *, events: int = 0, series: int = 0) -> None:
    """``events`` one-off appointments on 2026-08-01, then ``series`` open-ended daily series
    starting that day, in ``owner``'s calendar."""
    stored = {
        "eas:Calendar:StartTime": "20260801T100000Z",
        "eas:Calendar:EndTime": "20260801T110000Z",
        "eas:Calendar:BusyStatus": "2",
    }
    daily = {**stored, "eas:Calendar:_recurrence": Recurrence(type=DAILY).to_json()}
    with session_scope(factory) as session:
        mailbox = session.scalar(
            select(Mailbox)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(User.primary_address == owner)
        )
        assert mailbox is not None
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        for number, values in enumerate([stored] * events + [daily] * series):
            create_item(
                session,
                folder=calendar,
                message_class="IPM.Appointment",
                subject=f"event {number}",
                date_received=datetime.now(UTC),
                properties=[
                    ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                    for key, value in values.items()
                ],
            )


@pytest.fixture(scope="module")
def database(tmp_path_factory: pytest.TempPathFactory) -> Iterator[sessionmaker[Session]]:
    path = tmp_path_factory.mktemp("dos10") / "ews.db"
    engine = create_db_engine(f"sqlite+pysqlite:///{path}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        for address in (LIGHT, AT_LIMIT, OVER_LIMIT, SERIES, MANY_SERIES):
            create_user(session, address, "pw")
    _seed(factory, LIGHT, events=1)
    _seed(factory, AT_LIMIT, events=ROW_LIMIT)
    _seed(factory, OVER_LIMIT, events=ROW_LIMIT + 1)
    _seed(factory, SERIES, series=1)
    _seed(factory, MANY_SERIES, series=30)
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


async def _ask(
    client: TestClient,
    caller: str,
    *entries: str,
    window: tuple[str, str] = DAY,
    view: str = "FreeBusy",
) -> list[Element]:
    """The ``m:FreeBusyResponse`` elements ``caller`` gets for ``entries``."""
    ews = EwsClient(client, username=caller, password="pw")
    return await ews.get_user_availability(*entries, start=window[0], end=window[1], view=view)


def _outcome(response: Element) -> tuple[str, str]:
    """``(ResponseClass, ResponseCode)`` of one answer."""
    message = response.find(f"{{{NS_M}}}ResponseMessage")
    assert message is not None
    return message.get("ResponseClass", ""), message.findtext(f"{{{NS_M}}}ResponseCode") or ""


def _rows(response: Element) -> int:
    return len(response.findall(f"{{{NS_M}}}FreeBusyView/{{{NS_T}}}CalendarEventArray/*"))


def _view_type(response: Element) -> str:
    return response.findtext(f"{{{NS_M}}}FreeBusyView/{{{NS_T}}}FreeBusyViewType") or ""


# --------------------------------------------------------------------------- #
# Entries
# --------------------------------------------------------------------------- #


async def test_a_request_at_the_entry_cap_is_answered_in_full(client: TestClient) -> None:
    answers = await _ask(client, LIGHT, *[LIGHT] * ENTRY_CAP)
    assert [_outcome(answer) for answer in answers] == [SERVED] * ENTRY_CAP
    assert {_rows(answer) for answer in answers} == {1}


async def test_entries_past_the_cap_each_get_their_own_error_in_order(client: TestClient) -> None:
    """One answer per entry, in order -- also for an address that names no mailbox (it is not
    looked up, so it is not ErrorMailRecipientNotFound)."""
    entries = [LIGHT] * ENTRY_CAP + [LIGHT, "nobody@example.com", LIGHT]
    answers = await _ask(client, LIGHT, *entries)
    assert [_outcome(answer) for answer in answers] == [SERVED] * ENTRY_CAP + [STOPPED] * 3
    assert _view_type(answers[-1]) == "None"  # no information about the mailbox
    message = answers[-1].find(f"{{{NS_M}}}ResponseMessage")
    assert message is not None and message.findtext(f"{{{NS_M}}}MessageText")


async def test_a_short_request_keeps_the_codes_it_always_had(client: TestClient) -> None:
    answers = await _ask(client, LIGHT, LIGHT, "nobody@example.com", LIGHT)
    assert [_outcome(answer) for answer in answers] == [
        SERVED,
        ("Error", "ErrorMailRecipientNotFound"),
        SERVED,
    ]


# --------------------------------------------------------------------------- #
# Rows per entry
# --------------------------------------------------------------------------- #


async def test_a_calendar_with_exactly_the_row_limit_is_answered_in_full(
    client: TestClient,
) -> None:
    (answer,) = await _ask(client, AT_LIMIT, AT_LIMIT)
    assert _outcome(answer) == SERVED
    assert _rows(answer) == ROW_LIMIT


async def test_a_calendar_with_more_than_the_row_limit_is_result_set_too_big(
    client: TestClient,
) -> None:
    (answer,) = await _ask(client, OVER_LIMIT, OVER_LIMIT)
    assert _outcome(answer) == TOO_BIG
    assert _view_type(answer) == "None"
    assert _rows(answer) == 0
    message = answer.find(f"{{{NS_M}}}ResponseMessage")
    assert message is not None and "window" in (message.findtext(f"{{{NS_M}}}MessageText") or "")


async def test_the_refusal_is_for_that_mailbox_alone(client: TestClient) -> None:
    """A request asks about three mailboxes; only the one over the limit is refused."""
    answers = await _ask(client, OVER_LIMIT, LIGHT, OVER_LIMIT, LIGHT)
    assert [_outcome(answer) for answer in answers] == [SERVED, TOO_BIG, SERVED]


@pytest.mark.parametrize("view", ["FreeBusy", "FreeBusyMerged", "Detailed", "DetailedMerged"])
async def test_every_detail_view_is_refused_over_the_limit(client: TestClient, view: str) -> None:
    (answer,) = await _ask(client, OVER_LIMIT, OVER_LIMIT, view=view)
    assert _outcome(answer) == TOO_BIG


async def test_a_merged_only_view_is_refused_too_the_same_events_are_read(
    client: TestClient,
) -> None:
    (answer,) = await _ask(client, OVER_LIMIT, OVER_LIMIT, view="MergedOnly")
    assert _outcome(answer) == TOO_BIG
    (answer,) = await _ask(client, AT_LIMIT, AT_LIMIT, view="MergedOnly")
    assert _outcome(answer) == SERVED
    assert answer.findtext(f"{{{NS_M}}}FreeBusyView/{{{NS_T}}}MergedFreeBusy")


async def test_an_open_ended_daily_series_over_ten_years_is_result_set_too_big(
    client: TestClient,
) -> None:
    """The finding's scenario: 2,000 rows (0.29 MiB) an entry; now one small Error answer."""
    answers = await _ask(client, SERIES, *[SERIES] * 5, window=TEN_YEARS)
    assert [_outcome(answer) for answer in answers] == [TOO_BIG] * 5


async def test_the_same_series_over_a_hundred_days_is_answered_as_before(
    client: TestClient,
) -> None:
    (answer,) = await _ask(client, SERIES, SERIES, window=HUNDRED_DAYS)
    assert _outcome(answer) == SERVED
    assert _rows(answer) == 100


async def test_a_calendar_of_many_series_is_not_expanded_in_full_for_a_refusal(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """30 series of 2,000 rows each: reading stops after the first (it is over the limit)."""
    expanded: list[int] = []
    real = freebusy._recurring_events

    def counting(*args, **kwargs):  # type: ignore[no-untyped-def]
        expanded.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(freebusy, "_recurring_events", counting)
    (answer,) = await _ask(client, MANY_SERIES, MANY_SERIES, window=TEN_YEARS)
    assert _outcome(answer) == TOO_BIG
    assert len(expanded) <= 2


async def test_a_calendar_named_twice_is_read_once(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same calendar by another spelling of its address: one read, the same answer each time
    (the cost of 100 entries naming one big calendar is the cost of one)."""
    reads: list[int] = []
    real = getuseravailability.busy_events

    def counting(*args, **kwargs):  # type: ignore[no-untyped-def]
        reads.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(getuseravailability, "busy_events", counting)
    answers = await _ask(client, LIGHT, LIGHT, LIGHT.upper(), LIGHT)
    assert [_outcome(answer) for answer in answers] == [SERVED] * 3
    assert len({tostring(answer) for answer in answers}) == 1
    assert len(reads) == 1


# --------------------------------------------------------------------------- #
# The engine's limit: the other caller (EAS ResolveRecipients) passes none
# --------------------------------------------------------------------------- #


def test_busy_events_without_a_limit_reads_the_whole_calendar_sorted(
    database: sessionmaker[Session],
) -> None:
    with session_scope(database) as session:
        calendar, _reason = readable_calendar(session, AT_LIMIT)
        assert calendar is not None
        rows = busy_events(session, calendar, None, None)
        assert len(rows) == ROW_LIMIT
        assert rows == sorted(rows)


def test_busy_events_with_a_limit_stops_reading_once_it_is_passed(
    database: sessionmaker[Session],
) -> None:
    with session_scope(database) as session:
        calendar, _reason = readable_calendar(session, AT_LIMIT)
        assert calendar is not None
        rows = busy_events(session, calendar, None, None, limit=10)
        assert 10 < len(rows) < ROW_LIMIT
        assert len(busy_events(session, calendar, None, None, limit=ROW_LIMIT)) == ROW_LIMIT
