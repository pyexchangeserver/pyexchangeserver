"""End-to-end EWS FindItem m:QueryString (AQS/KQL server-side search) tests.

Drives the real SOAP endpoint via the synthetic EwsClient. Covers the item-4
wiring: fielded/phrase/boolean queries filter the folder to the matched view,
paging + TotalItemsInView are computed over that view, scope is the named parent
only, FAI is excluded, the default query order is newest-first, an empty
QueryString is treated as absent, m:Restriction is ignored-and-logged (never
errored), and the privacy masking of a delegate's view survives the query path
(the presence-oracle is destroyed).
"""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree.ElementTree import Element, fromstring

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    ItemProperty,
    Recipient,
    RecipientType,
    SpecialFolder,
    User,
    create_db_engine,
    create_item,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    set_folder_permission,
)
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]

_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'qs.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
        boss = create_user(session, "boss@example.com", "pw")
        create_user(session, "asst@example.com", "pw")
        session.flush()
        assert boss.mailbox is not None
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


def _client(client: TestClient, user: str = "alice@example.com") -> EwsClient:
    return EwsClient(client, username=user, password="pw")


def _recipient(kind: RecipientType, name: str, email: str) -> Recipient:
    return Recipient(recipient_type=kind, display_name=name, email_address=email)


def _seed(
    factory: sessionmaker[Session],
    *,
    owner: str = "alice@example.com",
    role: SpecialFolder = SpecialFolder.INBOX,
    subject: str = "",
    body_preview: str | None = None,
    recipients: tuple[Recipient, ...] = (),
    attachment_names: tuple[str, ...] = (),
    is_associated: bool = False,
    received_offset: int | None = 0,
    sent_offset: int | None = None,
    file_as: str | None = None,
    message_class: str = "IPM.Note",
    private: bool = False,
) -> None:
    from pyexchangeserver.store import Attachment

    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == owner))
        assert user is not None and user.mailbox is not None
        folder = folder_by_role(session, user.mailbox.id, role)
        assert folder is not None
        properties: list[ItemProperty] = []
        if private:
            properties.append(
                ItemProperty(prop_key="eas:Calendar:Sensitivity", prop_type=0x1F, value_text="2")
            )
        if file_as is not None:
            properties.append(
                ItemProperty(prop_key="eas:Contacts:FileAs", prop_type=0x1F, value_text=file_as)
            )
        create_item(
            session,
            folder=folder,
            message_class=message_class,
            subject=subject,
            body_preview=body_preview,
            is_associated=is_associated,
            date_received=None
            if received_offset is None
            else _EPOCH + timedelta(minutes=received_offset),
            date_sent=None if sent_offset is None else _EPOCH + timedelta(minutes=sent_offset),
            recipients=list(recipients),
            attachments=[Attachment(name=name) for name in attachment_names],
            properties=properties,
        )


def _root(message: Element) -> Element:
    root = message.find(_m("RootFolder"))
    assert root is not None, "missing <m:RootFolder>"
    return root


def _subjects(message: Element) -> list[str]:
    items = _root(message).find(_t("Items"))
    assert items is not None
    out: list[str] = []
    for item in items:
        subject = item.find(_t("Subject"))
        out.append(subject.text or "" if subject is not None else "")
    return out


async def _post(client: TestClient, body_xml: str, *, user: str = "alice@example.com") -> Element:
    envelope = build_request_envelope(body_xml)
    token = base64.b64encode(f"{user}:pw".encode()).decode()
    response = await client.post(
        EWS_PATH,
        data=envelope.encode("utf-8"),
        headers={"Content-Type": "text/xml", "Authorization": f"Basic {token}"},
    )
    return fromstring(await response.read())


def _find_message(response: Element) -> Element:
    message = response.find(f".//{_m('FindItemResponseMessage')}")
    assert message is not None
    return message


# --------------------------------------------------------------------------- #
# Fielded / phrase / boolean filtering
# --------------------------------------------------------------------------- #


async def test_from_field_returns_only_that_senders_items(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        subject="From Alice",
        recipients=(_recipient(RecipientType.ORIG, "Alice", "alice@x.com"),),
    )
    _seed(
        factory,
        subject="From Bob",
        recipients=(_recipient(RecipientType.ORIG, "Bob", "bob@y.net"),),
    )

    (message,) = await _client(client).find_item(
        "inbox", shape="Default", query_string="from:alice"
    )
    assert _root(message).get("TotalItemsInView") == "1"
    assert _subjects(message) == ["From Alice"]


async def test_phrase_fielded_and_boolean_end_to_end(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="Quarterly Report", body_preview="the numbers are in")
    _seed(factory, subject="Report, Quarterly", body_preview="reordered words")
    _seed(factory, subject="Weekly Memo", body_preview="no report here")

    # Phrase: contiguous "Quarterly Report" only.
    (phrase,) = await _client(client).find_item(
        "inbox", shape="Default", query_string='subject:"Quarterly Report"'
    )
    assert _subjects(phrase) == ["Quarterly Report"]

    # Boolean + fielded: (report) AND NOT the memo.
    (boolean,) = await _client(client).find_item(
        "inbox", shape="Default", query_string="report AND NOT memo"
    )
    assert sorted(_subjects(boolean)) == ["Quarterly Report", "Report, Quarterly"]


async def test_total_and_paging_window_over_matched_view(ews: Fixture) -> None:
    factory, client = ews
    for index in range(3):
        _seed(factory, subject=f"match {index}", received_offset=index)
    _seed(factory, subject="skip me", received_offset=99)  # not matched by the query

    (first,) = await _client(client).find_item(
        "inbox", shape="Default", max_entries=2, query_string="subject:match"
    )
    root = _root(first)
    assert root.get("TotalItemsInView") == "3"  # matched count, not the folder's 4
    assert root.get("IncludesLastItemInRange") == "false"
    assert len(_subjects(first)) == 2

    (last,) = await _client(client).find_item(
        "inbox", shape="Default", max_entries=2, offset=2, query_string="subject:match"
    )
    last_root = _root(last)
    assert last_root.get("TotalItemsInView") == "3"
    assert last_root.get("IncludesLastItemInRange") == "true"
    assert len(_subjects(last)) == 1


async def test_scope_is_the_named_parent_only(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, role=SpecialFolder.INBOX, subject="shared subject")
    _seed(factory, role=SpecialFolder.DRAFTS, subject="shared subject")

    (message,) = await _client(client).find_item(
        "inbox", shape="Default", query_string="subject:shared"
    )
    assert _root(message).get("TotalItemsInView") == "1"
    assert _subjects(message) == ["shared subject"]


async def test_associated_items_excluded(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="normal config")
    _seed(factory, subject="hidden config", is_associated=True)

    (message,) = await _client(client).find_item(
        "inbox", shape="Default", query_string="subject:config"
    )
    assert _subjects(message) == ["normal config"]


async def test_query_order_is_newest_first(ews: Fixture) -> None:
    factory, client = ews
    # Creation (mid) order A,B,C but received order A<C<B, so newest-first != by-mid.
    _seed(factory, subject="msg A", received_offset=0)
    _seed(factory, subject="msg B", received_offset=20)
    _seed(factory, subject="msg C", received_offset=10)

    (message,) = await _client(client).find_item(
        "inbox", shape="Default", query_string="subject:msg"
    )
    assert _subjects(message) == ["msg B", "msg C", "msg A"]


async def test_empty_query_string_behaves_as_absent(ews: Fixture) -> None:
    factory, client = ews
    for index in range(3):
        _seed(factory, subject=f"item {index}", received_offset=(3 - index))  # received desc by mid

    (with_empty,) = await _client(client).find_item("inbox", shape="Default", query_string="")
    (absent,) = await _client(client).find_item("inbox", shape="Default")
    # Both take the by-mid fast path (creation order), unaffected by received time.
    assert _subjects(with_empty) == ["item 0", "item 1", "item 2"]
    assert _subjects(with_empty) == _subjects(absent)


# --------------------------------------------------------------------------- #
# m:Restriction — ignored, logged, never errored
# --------------------------------------------------------------------------- #

_RESTRICTION = (
    "<m:Restriction>"
    '<t:Contains ContainmentMode="Substring" ContainmentComparison="IgnoreCase">'
    '<t:FieldURI FieldURI="item:Subject"/>'
    '<t:Constant Value="alpha"/>'
    "</t:Contains>"
    "</m:Restriction>"
)


def _find_body(query: str | None = None, restriction: str = "", calendar_view: str = "") -> str:
    query_el = "" if query is None else f"<m:QueryString>{query}</m:QueryString>"
    return (
        '<m:FindItem Traversal="Shallow">'
        "<m:ItemShape><t:BaseShape>Default</t:BaseShape></m:ItemShape>"
        f"{calendar_view}"
        f"{restriction}"
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds>'
        f"{query_el}"
        "</m:FindItem>"
    )


async def test_restriction_only_filters_the_folder_and_is_logged(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = ews
    _seed(factory, subject="alpha one")
    _seed(factory, subject="beta two")

    with caplog.at_level(logging.INFO, logger="pyexchangeserver.ews.operations.finditem"):
        response = await _post(client, _find_body(restriction=_RESTRICTION))
    message = _find_message(response)
    # The Restriction IS applied (it used to be logged and ignored: the whole folder came
    # back); the matches are counted as the view.
    assert _root(message).get("TotalItemsInView") == "1"
    assert _subjects(message) == ["alpha one"]
    infos = [r.message for r in caplog.records if r.levelno == logging.INFO]
    assert any("FindItem m:Restriction:" in w for w in infos)


async def test_restriction_with_query_string_needs_both(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="alpha one")
    _seed(factory, subject="beta two")

    # Restriction alpha AND query beta: nothing is both (the Restriction used to be ignored,
    # so this answered the beta item).
    response = await _post(client, _find_body(query="subject:beta", restriction=_RESTRICTION))
    message = _find_message(response)
    assert _root(message).get("TotalItemsInView") == "0"
    assert _subjects(message) == []

    response = await _post(client, _find_body(query="subject:alpha", restriction=_RESTRICTION))
    assert _subjects(_find_message(response)) == ["alpha one"]


# --------------------------------------------------------------------------- #
# m:CalendarView — the window is logged; the folder must be a calendar (m5-01: the view itself is
# built and tested in tests/ews/test_ews_calendar_view.py)
# --------------------------------------------------------------------------- #

_CALENDAR_VIEW_LOG = "FindItem m:CalendarView"


def _calendar_view(start: str, end: str, max_entries: str | None = None) -> str:
    max_attr = f' MaxEntriesReturned="{max_entries}"' if max_entries is not None else ""
    return f'<m:CalendarView StartDate="{start}" EndDate="{end}"{max_attr}/>'


async def test_calendar_view_on_a_non_calendar_folder_is_refused_and_window_logged(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """m5-01: this test used to pin "CalendarView is ignored" (the Inbox's whole folder came
    back). [MS-OXWSCDATA] ErrorCalendarFolderIsInvalidForCalendarView is the answer for "the find
    operation that is using the CalendarViewType object is not for a calendar folder"; the
    window is still logged (INFO)."""
    factory, client = ews
    _seed(factory, subject="meeting one")
    _seed(factory, subject="meeting two")
    start, end = "2026-07-01T00:00:00Z", "2026-07-31T00:00:00Z"

    with caplog.at_level(logging.INFO, logger="pyexchangeserver.ews.operations.finditem"):
        response = await _post(
            client, _find_body(calendar_view=_calendar_view(start, end, max_entries="50"))
        )
    message = _find_message(response)
    assert message.get("ResponseClass") == "Error"
    assert message.findtext(_m("ResponseCode")) == "ErrorCalendarFolderIsInvalidForCalendarView"
    assert message.find(_m("RootFolder")) is None
    logged = [r.message for r in caplog.records if _CALENDAR_VIEW_LOG in r.message]
    assert len(logged) == 1
    (line,) = logged
    assert f"StartDate={start}" in line
    assert f"EndDate={end}" in line
    assert "MaxEntriesReturned=50" in line


async def test_plain_find_item_logs_no_calendar_view_warning(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    factory, client = ews
    _seed(factory, subject="plain item")

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews.operations.finditem"):
        await _post(client, _find_body())
    calendar_warnings = [r.message for r in caplog.records if _CALENDAR_VIEW_LOG in r.message]
    assert calendar_warnings == []


async def test_calendar_view_crlf_injection_logged_newline_safe(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A literal CR/LF in an XML attribute is normalized to a space by the parser
    itself (XML 1.0 attribute-value normalization), so a real forge attempt uses
    numeric character references (``&#13;&#10;``) — the only way an attribute
    value can carry raw CR/LF into our code — to prove the strip still holds."""
    factory, client = ews
    _seed(factory, subject="meeting one")
    # Literal XML source (not the parsed value): the CR/LF are character
    # references, so they survive attribute-value normalization intact.
    injected_start = "2026-07-01T00:00:00Z&#13;&#10;Injected: forged-line"

    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews.operations.finditem"):
        await _post(
            client,
            _find_body(calendar_view=_calendar_view(injected_start, "2026-07-31T00:00:00Z")),
        )
    calendar_warnings = [r.message for r in caplog.records if _CALENDAR_VIEW_LOG in r.message]
    assert len(calendar_warnings) == 1
    (warning,) = calendar_warnings
    # The CR/LF is stripped, so the attempted extra line collapses into this one.
    assert "\r" not in warning
    assert "\n" not in warning
    assert "StartDate=2026-07-01T00:00:00ZInjected: forged-line" in warning


async def test_calendar_view_valid_window_log_line_is_newline_safe(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """The INFO line of an accepted window strips CR/LF too (a trailing one in an integer
    attribute is whitespace to int(), so such a window is accepted and its log must hold)."""
    factory, client = ews
    with caplog.at_level(logging.INFO, logger="pyexchangeserver.ews.operations.finditem"):
        await _post(
            client,
            _find_body(
                calendar_view=_calendar_view(
                    "2026-07-01T00:00:00Z", "2026-07-31T00:00:00Z", max_entries="5&#13;&#10;"
                )
            ),
        )
    lines = [r.message for r in caplog.records if _CALENDAR_VIEW_LOG in r.message]
    assert lines
    assert all("\r" not in line and "\n" not in line for line in lines)


# --------------------------------------------------------------------------- #
# Privacy masking survives the query path (the presence oracle is destroyed)
# --------------------------------------------------------------------------- #


def _grant_reviewer(factory: sessionmaker[Session]) -> None:
    """asst gets Reviewer on boss's Calendar — read access, no ViewPrivateItems."""
    with session_scope(factory) as session:
        boss = session.scalar(select(User).where(User.primary_address == "boss@example.com"))
        assert boss is not None and boss.mailbox is not None
        calendar = folder_by_role(session, boss.mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        set_folder_permission(session, calendar, "Reviewer", "asst@example.com")


def _find_boss_calendar(query: str) -> str:
    return (
        '<m:FindItem Traversal="Shallow">'
        "<m:ItemShape><t:BaseShape>Default</t:BaseShape></m:ItemShape>"
        "<m:ParentFolderIds>"
        '<t:DistinguishedFolderId Id="calendar">'
        "<t:Mailbox><t:EmailAddress>boss@example.com</t:EmailAddress></t:Mailbox>"
        "</t:DistinguishedFolderId>"
        "</m:ParentFolderIds>"
        f"<m:QueryString>{query}</m:QueryString>"
        "</m:FindItem>"
    )


async def test_private_item_returned_masked_even_when_query_matches_nothing(ews: Fixture) -> None:
    """The oracle test: a delegate without ViewPrivateItems runs a query matching
    no real field of a private item; it is still returned (masked) and counted, so
    presence is query-independent."""
    factory, client = ews
    _seed(
        factory,
        owner="boss@example.com",
        role=SpecialFolder.CALENDAR,
        subject="Secret 1:1",
        message_class="IPM.Appointment",
        private=True,
    )
    _grant_reviewer(factory)

    response = await _post(
        client, _find_boss_calendar("subject:nonexistentxyz"), user="asst@example.com"
    )
    message = _find_message(response)
    assert _root(message).get("TotalItemsInView") == "1"
    assert _subjects(message) == ["Private Appointment"]  # masked, not "Secret 1:1"


async def test_private_item_masking_preserved_when_query_matches(ews: Fixture) -> None:
    """Even a query that WOULD match the real subject returns the masked stub."""
    factory, client = ews
    _seed(
        factory,
        owner="boss@example.com",
        role=SpecialFolder.CALENDAR,
        subject="Secret 1:1",
        message_class="IPM.Appointment",
        private=True,
    )
    _grant_reviewer(factory)

    response = await _post(client, _find_boss_calendar("subject:secret"), user="asst@example.com")
    message = _find_message(response)
    assert _root(message).get("TotalItemsInView") == "1"
    assert _subjects(message) == ["Private Appointment"]


# --------------------------------------------------------------------------- #
# m:SortOrder — plain and query paths, None-safe, multi-key
# --------------------------------------------------------------------------- #

_RECEIVED = "item:DateTimeReceived"
_SUBJECT = "item:Subject"


async def test_sort_by_received_ascending_and_descending(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="A", received_offset=0)
    _seed(factory, subject="B", received_offset=20)
    _seed(factory, subject="C", received_offset=10)

    (asc,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[(_RECEIVED, "Ascending")]
    )
    assert _subjects(asc) == ["A", "C", "B"]
    (desc,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[(_RECEIVED, "Descending")]
    )
    assert _subjects(desc) == ["B", "C", "A"]


async def test_sort_by_subject_is_casefolded(ews: Fixture) -> None:
    factory, client = ews
    for subject in ("banana", "Apple", "cherry"):
        _seed(factory, subject=subject)

    (asc,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[(_SUBJECT, "Ascending")]
    )
    assert _subjects(asc) == ["Apple", "banana", "cherry"]  # not ASCII order (Apple<banana<cherry)


async def test_two_key_major_minor(ews: Fixture) -> None:
    factory, client = ews
    # Major = received time, minor = subject. Two items share a received time.
    _seed(factory, subject="gamma", received_offset=0)
    _seed(factory, subject="zeta", received_offset=5)
    _seed(factory, subject="alpha", received_offset=5)

    (sorted_msg,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[(_RECEIVED, "Ascending"), (_SUBJECT, "Ascending")]
    )
    assert _subjects(sorted_msg) == ["gamma", "alpha", "zeta"]


async def test_null_date_placement_both_directions(ews: Fixture) -> None:
    """A folder with a NULL-date draft must not 500; None sorts first asc, last desc."""
    factory, client = ews
    _seed(factory, subject="dated-early", received_offset=0)
    _seed(factory, subject="dated-late", received_offset=10)
    _seed(factory, subject="no-date", received_offset=None)

    (asc,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[(_RECEIVED, "Ascending")]
    )
    assert _subjects(asc) == ["no-date", "dated-early", "dated-late"]
    (desc,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[(_RECEIVED, "Descending")]
    )
    assert _subjects(desc) == ["dated-late", "dated-early", "no-date"]


async def test_empty_string_key_placement_both_directions(ews: Fixture) -> None:
    """The None-safe neutral: an empty subject is the string minimum in both directions."""
    factory, client = ews
    _seed(factory, subject="")
    _seed(factory, subject="beta")

    (asc,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[(_SUBJECT, "Ascending")]
    )
    assert _subjects(asc) == ["", "beta"]
    (desc,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[(_SUBJECT, "Descending")]
    )
    assert _subjects(desc) == ["beta", ""]


async def test_page_two_respects_sort(ews: Fixture) -> None:
    factory, client = ews
    for index in range(4):
        _seed(factory, subject=f"s{index}", received_offset=index * 5)

    (page2,) = await _client(client).find_item(
        "inbox",
        shape="Default",
        max_entries=2,
        offset=2,
        sort_order=[(_RECEIVED, "Descending")],
    )
    # Descending received = s3,s2,s1,s0; page 2 (offset 2, size 2) = s1,s0.
    assert _subjects(page2) == ["s1", "s0"]
    assert _root(page2).get("IncludesLastItemInRange") == "true"


async def test_sort_composes_with_query(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="match B", received_offset=20)
    _seed(factory, subject="match A", received_offset=0)
    _seed(factory, subject="skip", received_offset=99)

    (msg,) = await _client(client).find_item(
        "inbox",
        shape="Default",
        query_string="subject:match",
        sort_order=[(_SUBJECT, "Ascending")],
    )
    # Filtered to the two matches, then subject-sorted (SortOrder wins over newest-first).
    assert _subjects(msg) == ["match A", "match B"]
    assert _root(msg).get("TotalItemsInView") == "2"


async def test_unsupported_sort_uri_is_a_typed_error_not_a_skipped_key(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="banana")
    _seed(factory, subject="apple")

    # A key no order can be built on used to be skipped with a WARNING and the rest
    # honoured -- a plausible page in an order the client did not ask for. A name that is no
    # property at all is a schema violation; one that is a property but has no scalar value to
    # order by is ErrorUnsupportedPathForSortGroup.
    (unknown,) = await _client(client).find_item(
        "inbox",
        shape="Default",
        sort_order=[("item:NoSuchField", "Ascending"), (_SUBJECT, "Ascending")],
    )
    assert unknown.get("ResponseClass") == "Error"
    assert _response_code(unknown) == "ErrorSchemaValidation"

    (unsortable,) = await _client(client).find_item(
        "inbox",
        shape="Default",
        sort_order=[("item:Attachments", "Ascending"), (_SUBJECT, "Ascending")],
    )
    assert unsortable.get("ResponseClass") == "Error"
    assert _response_code(unsortable) == "ErrorUnsupportedPathForSortGroup"


async def test_all_unsupported_sort_is_refused_not_answered_in_default_order(
    ews: Fixture,
) -> None:
    factory, client = ews
    # Creation (mid) order banana, apple; received order reversed.
    _seed(factory, subject="banana", received_offset=10)
    _seed(factory, subject="apple", received_offset=0)

    (msg,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[("item:NoSuchField", "Descending")]
    )
    assert msg.get("ResponseClass") == "Error"  # it used to answer the by-mid page
    assert _response_code(msg) == "ErrorSchemaValidation"


async def test_plain_path_sort_without_query(ews: Fixture) -> None:
    factory, client = ews
    for subject in ("charlie", "alpha", "bravo"):
        _seed(factory, subject=subject)

    (msg,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[(_SUBJECT, "Ascending")]
    )
    assert _subjects(msg) == ["alpha", "bravo", "charlie"]


# --------------------------------------------------------------------------- #
# BasePoint="End" paging + IndexedPagingOffset
# --------------------------------------------------------------------------- #


def _seed_series(factory: sessionmaker[Session], count: int) -> None:
    for index in range(count):  # creation (mid) order s0..s{n-1}
        _seed(factory, subject=f"s{index}")


async def test_end_paging_window_and_clamps(ews: Fixture) -> None:
    factory, client = ews
    _seed_series(factory, 5)  # s0..s4 by mid; the view lists them newest first (s4 .. s0)

    # End, max=2, offset=0: the last two, in view order; not the head so not "last".
    (tail,) = await _client(client).find_item(
        "inbox", shape="Default", base_point="End", max_entries=2
    )
    assert _subjects(tail) == ["s1", "s0"]
    assert _root(tail).get("IncludesLastItemInRange") == "false"

    # End, max=2, offset=3: window clamps to the head [0:2]; reaching the head is "last".
    (head,) = await _client(client).find_item(
        "inbox", shape="Default", base_point="End", max_entries=2, offset=3
    )
    assert _subjects(head) == ["s4", "s3"]
    assert _root(head).get("IncludesLastItemInRange") == "true"

    # End, unbounded (max=None): the whole view, head included.
    (allf,) = await _client(client).find_item("inbox", shape="Default", base_point="End", offset=0)
    assert _subjects(allf) == ["s4", "s3", "s2", "s1", "s0"]
    assert _root(allf).get("IncludesLastItemInRange") == "true"

    # offset >= total: empty page, IncludesLastItemInRange per the formula (start == 0).
    (empty,) = await _client(client).find_item(
        "inbox", shape="Default", base_point="End", max_entries=2, offset=6
    )
    assert _subjects(empty) == []
    assert _root(empty).get("IncludesLastItemInRange") == "true"


async def test_indexed_paging_offset_emission(ews: Fixture) -> None:
    factory, client = ews
    _seed_series(factory, 5)

    # Beginning with a view: next offset = offset + page = 0 + 2.
    (begin,) = await _client(client).find_item("inbox", shape="Default", max_entries=2, offset=0)
    assert _root(begin).get("IndexedPagingOffset") == "2"

    # End with a view: same formula, next offset from the End base point = 0 + 2.
    (end,) = await _client(client).find_item(
        "inbox", shape="Default", base_point="End", max_entries=2, offset=0
    )
    assert _root(end).get("IndexedPagingOffset") == "2"

    # No IndexedPageItemView sent (and even with a SortOrder): the attribute is absent.
    (no_view,) = await _client(client).find_item(
        "inbox", shape="Default", sort_order=[(_SUBJECT, "Ascending")]
    )
    assert _root(no_view).get("IndexedPagingOffset") is None


async def test_end_paging_composes_with_query_and_sort(ews: Fixture) -> None:
    factory, client = ews
    for name in ("match d", "match b", "match a", "match c"):
        _seed(factory, subject=name)
    _seed(factory, subject="skip")

    (msg,) = await _client(client).find_item(
        "inbox",
        shape="Default",
        query_string="subject:match",
        sort_order=[(_SUBJECT, "Ascending")],
        base_point="End",
        max_entries=2,
    )
    # Filter -> {a,b,c,d}, sort asc -> [a,b,c,d], End page (last 2) -> [c,d].
    assert _subjects(msg) == ["match c", "match d"]
    assert _root(msg).get("TotalItemsInView") == "4"


# --------------------------------------------------------------------------- #
# m:ContactsView
# --------------------------------------------------------------------------- #


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _seed_contact(
    factory: sessionmaker[Session],
    *,
    subject: str,
    file_as: str | None = None,
    message_class: str = "IPM.Contact",
) -> None:
    _seed(
        factory,
        role=SpecialFolder.CONTACTS,
        subject=subject,
        file_as=file_as,
        message_class=message_class,
    )


async def test_contacts_view_range_bounds(ews: Fixture) -> None:
    factory, client = ews
    for name in ("adams", "baker", "cook", "davis"):
        _seed_contact(factory, subject=name, file_as=name)

    # [baker, cook]: adams below the floor; davis above the ceiling.
    (ranged,) = await _client(client).find_item(
        "contacts", shape="Default", contacts_view={"InitialName": "baker", "FinalName": "cook"}
    )
    assert _subjects(ranged) == ["baker", "cook"]
    assert _root(ranged).get("TotalItemsInView") == "2"

    # Prefix-final: FinalName="c" admits "cook" via startswith; no floor.
    (prefixed,) = await _client(client).find_item(
        "contacts", shape="Default", contacts_view={"FinalName": "c"}
    )
    assert _subjects(prefixed) == ["adams", "baker", "cook"]

    # No bounds: every contact, name-sorted.
    (all_contacts,) = await _client(client).find_item("contacts", shape="Default", contacts_view={})
    assert _subjects(all_contacts) == ["adams", "baker", "cook", "davis"]


async def test_contacts_view_fileas_sort_with_subject_fallback(ews: Fixture) -> None:
    factory, client = ews
    _seed_contact(factory, subject="zzz", file_as="Aaa")  # display "aaa"
    _seed_contact(factory, subject="mmm")  # no FileAs -> display falls back to "mmm"
    _seed_contact(factory, subject="nnn", file_as="Bbb")  # display "bbb"

    (msg,) = await _client(client).find_item("contacts", shape="Default", contacts_view={})
    # Ordered by display name aaa < bbb < mmm -> subjects zzz, nnn, mmm.
    assert _subjects(msg) == ["zzz", "nnn", "mmm"]


async def test_contacts_view_excludes_non_contact_classes(ews: Fixture) -> None:
    factory, client = ews
    _seed_contact(factory, subject="a contact", file_as="contact")
    _seed_contact(factory, subject="a list", file_as="list", message_class="IPM.DistList")
    _seed_contact(factory, subject="an email", file_as="email", message_class="IPM.Note")

    (msg,) = await _client(client).find_item("contacts", shape="Default", contacts_view={})
    assert _subjects(msg) == ["a contact", "a list"]  # IPM.Note excluded


async def test_contacts_view_truncation_and_includes_last(ews: Fixture) -> None:
    factory, client = ews
    for name in ("a", "b", "c"):
        _seed_contact(factory, subject=name, file_as=name)

    (truncated,) = await _client(client).find_item(
        "contacts", shape="Default", contacts_view={"MaxEntriesReturned": "2"}
    )
    assert _subjects(truncated) == ["a", "b"]
    assert _root(truncated).get("TotalItemsInView") == "3"  # in-range count, pre-truncation
    assert _root(truncated).get("IncludesLastItemInRange") == "false"
    assert _root(truncated).get("IndexedPagingOffset") is None  # not indexed paging

    (full,) = await _client(client).find_item(
        "contacts", shape="Default", contacts_view={"MaxEntriesReturned": "10"}
    )
    assert _root(full).get("IncludesLastItemInRange") == "true"


async def test_contacts_view_bad_max_entries_is_paging_error(ews: Fixture) -> None:
    factory, client = ews
    _seed_contact(factory, subject="a", file_as="a")

    for bad in ("abc", "0", "-1"):
        (msg,) = await _client(client).find_item(
            "contacts", shape="Default", contacts_view={"MaxEntriesReturned": bad}
        )
        assert msg.get("ResponseClass") == "Error"
        # A ResponseCodeType value ([MS-OXWSCDATA] 2.2.5.24), so the response validates.
        assert _response_code(msg) == "ErrorInvalidPagingMaxRows"


async def test_indexed_page_view_errors_use_schema_response_codes(ews: Fixture) -> None:
    """An unusable m:IndexedPageItemView answers with ResponseCodeType values the schema has
    (ErrorInvalidPagingMaxRows / ErrorInvalidIndexedPagingParameters), not an invented one."""
    factory, client = ews
    _seed_contact(factory, subject="a", file_as="a")
    ews_client = _client(client)

    (zero_rows,) = await ews_client.find_item("contacts", max_entries=0)
    assert zero_rows.get("ResponseClass") == "Error"
    assert _response_code(zero_rows) == "ErrorInvalidPagingMaxRows"

    (negative_offset,) = await ews_client.find_item("contacts", max_entries=1, offset=-1)
    assert negative_offset.get("ResponseClass") == "Error"
    assert _response_code(negative_offset) == "ErrorInvalidIndexedPagingParameters"

    (bad_base,) = await ews_client.find_item("contacts", max_entries=1, base_point="Middle")
    assert bad_base.get("ResponseClass") == "Error"
    assert _response_code(bad_base) == "ErrorInvalidIndexedPagingParameters"


async def test_contacts_view_empty_initial_name_is_absent(ews: Fixture) -> None:
    factory, client = ews
    for name in ("a", "b"):
        _seed_contact(factory, subject=name, file_as=name)

    (msg,) = await _client(client).find_item(
        "contacts", shape="Default", contacts_view={"InitialName": ""}
    )
    assert _subjects(msg) == ["a", "b"]  # empty InitialName == absent


async def test_contacts_view_composes_with_query_string(ews: Fixture) -> None:
    factory, client = ews
    _seed_contact(factory, subject="alice smith", file_as="alice")
    _seed_contact(factory, subject="bob jones", file_as="bob")

    (msg,) = await _client(client).find_item(
        "contacts", shape="Default", contacts_view={}, query_string="subject:smith"
    )
    assert _subjects(msg) == ["alice smith"]
    assert _root(msg).get("TotalItemsInView") == "1"
