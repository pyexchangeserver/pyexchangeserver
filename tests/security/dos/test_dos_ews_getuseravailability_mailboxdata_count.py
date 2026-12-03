"""EWS GetUserAvailability answers any number of ``t:MailboxData`` entries.

Attacker: any account with valid credentials for its OWN mailbox. Its own address is always
readable, so one entry can be repeated as often as the request body allows (a ``MailboxData`` is
~130 bytes; the 64 MiB body cap holds about half a million).

``ews/operations/getuseravailability.py`` ``_requested_emails`` returns every entry and the handler
loops over all of them, running ``readable_calendar`` and ``busy_events`` again for each and
appending one ``FreeBusyResponse`` per entry to a list that is joined and sent when complete.
The per-entry work is NOT small: ``MAX_MERGED_SLOTS`` bounds only the merged digit string. The
``CalendarEventArray`` of a detail view (the default, ``FreeBusy``) holds one row per occurrence
of the caller's own calendar in a window that has no width limit, and a series expands to up to
``MAX_EXPANDED_OCCURRENCES`` = 2,000 rows.

Measured on this code: ONE open-ended daily series in the attacker's own calendar and a ten-year
window give 2,000 events = 0.29 MiB per entry, so a 13,964-byte request with 100 entries drew a
29.4 MiB answer (about 2,200 times the request; 10.8 s here, schema-validation hook included).
It is linear in the entry count: 20 entries 5.9 MiB, 100 entries 29.4 MiB; ten such series give
2.9 MiB per entry. A request of 1 MiB (about 7,900 entries) is therefore about 2.3 GB of answer
against a service capped at 2 GB.

Secure behaviour asserted: a request with 1,100 entries is not answered in full -- at most
``SANE_ENTRIES`` = 1,000 of them come back as successful answers (the rest are refused with an
error, or the whole request is). 1,000 is the largest per-request count this server already
accepts for anything (``getitemestimate.MAX_COLLECTIONS``, CalendarView's
``_CALENDAR_VIEW_MAX_ENTRIES``); a scheduling assistant sends one entry per attendee, a few
hundred at the very most, so a fix that picks a much smaller cap passes too. The test uses a
one-appointment calendar so that 1,100 entries cost ~2 s; the amplification above is what the cap
is for. A control keeps a request of 20 entries (a big meeting) fully answered.

A cap on the entry count alone does not bound the answer: with the cap at 100 the same single
series still draws 29 MiB per request and ten series 290 MiB, so the fix should also bound the
detail window or the rows per entry (``freebusy.py`` notes that real Exchange computes a
free/busy query over 42 days by default; here only the merged string is held to that).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient, EwsClientError
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.ews.transport import build_ews_app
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

ATTACKER = "mallory@example.com"

#: Entries in the request: more than the cap.
ATTACK_ENTRIES = 1_100
#: The most entries a request may have answered (see the module docstring).
SANE_ENTRIES = 1_000
#: A big meeting: far under any cap, so it must keep working.
MEETING_ENTRIES = 20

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
        calendar = folder_by_role(session, mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        create_item(
            session,
            folder=calendar,
            message_class="IPM.Appointment",
            subject="one appointment",
            date_received=datetime.now(UTC),
            properties=[
                ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)
                for key, value in {
                    "eas:Calendar:StartTime": "20260801T100000Z",
                    "eas:Calendar:EndTime": "20260801T110000Z",
                    "eas:Calendar:BusyStatus": "2",
                }.items()
            ],
        )
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()
        engine.dispose()


async def _successful_answers(client: TestClient, entries: int) -> int:
    """How many ``FreeBusyResponse`` answers come back as ``Success`` for ``entries`` entries that
    all name the caller's own address (a refusal of the whole request counts as none)."""
    ews = EwsClient(client, username=ATTACKER, password="pw")
    try:
        answers = await ews.get_user_availability(
            *([ATTACKER] * entries), start="2026-08-01T00:00:00Z", end="2026-08-02T00:00:00Z"
        )
    except EwsClientError:
        return 0
    return sum(
        1
        for answer in answers
        if (message := answer.find(f"{{{NS_M}}}ResponseMessage")) is not None
        and message.get("ResponseClass") == "Success"
    )


async def test_dos10_getuseravailability_does_not_answer_an_unbounded_number_of_entries(
    ews: Fixture,
) -> None:
    """1,100 entries naming one readable address: at most 1,000 are answered."""
    _factory, client = ews

    # Control: an ordinary big meeting is answered in full, so the failure below is the missing
    # cap and not the setup.
    assert await _successful_answers(client, MEETING_ENTRIES) == MEETING_ENTRIES

    answered = await _successful_answers(client, ATTACK_ENTRIES)
    assert answered <= SANE_ENTRIES, (
        f"a GetUserAvailability naming the caller's own address {ATTACK_ENTRIES} times answered "
        f"{answered} of them (a sane per-request cap is {SANE_ENTRIES}); each entry repeats the "
        "calendar read and one CalendarEventArray row per occurrence in the window, ~0.29 MiB per "
        "entry for one open-ended daily series -- a request of 1 MiB is about 2.3 GB of answer"
    )
