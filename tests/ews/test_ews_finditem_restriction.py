"""FindItem's m:Restriction ([MS-OXWSSRCH] 2.2.4.30) is evaluated.

It was parsed, logged and ignored: ``FindItem calendar`` with ``IsEqualTo(item:Subject, "x")``
answered every item in the folder -- the whole-folder answer to a question about one item, counted
as the result. The expressions are FindFolder's (:mod:`pyexchangeserver.ews.folder_restriction`);
what these tests pin is that they work over ITEMS, typed: instants as instants, an Importance by
its level, a message's From by name and by address, categories as a list, a contact's indexed
e-mail address, a calendar view's rows by where the occurrence is.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews import fieldmaps
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.extended_property import ExtendedFieldURI, store_key
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Attachment,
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
from pyexchangeserver.store.constants import CATEGORIES_KEY
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]
ALICE = "alice@example.com"
_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'restriction.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw", display_name="Alice Example")
        create_user(session, "boss@example.com", "pw")
        create_user(session, "asst@example.com", "pw")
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


def _prop(key: str, value: str) -> ItemProperty:
    return ItemProperty(prop_key=key, prop_type=0x1F, value_text=value)


def _seed(
    factory: sessionmaker[Session],
    *,
    subject: str,
    role: SpecialFolder = SpecialFolder.INBOX,
    message_class: str = "IPM.Note",
    owner: str = ALICE,
    received: int | None = 0,
    is_read: bool = False,
    sender: tuple[str, str] | None = None,
    props: Sequence[ItemProperty] = (),
    categories: Sequence[str] = (),
    attachments: int = 0,
    body: str | None = None,
) -> None:
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == owner))
        assert user is not None and user.mailbox is not None
        folder = folder_by_role(session, user.mailbox.id, role)
        assert folder is not None
        rows = []
        if sender is not None:
            rows.append(
                Recipient(
                    recipient_type=RecipientType.ORIG,
                    display_name=sender[0],
                    email_address=sender[1],
                )
            )
        stored = list(props)
        if categories:
            stored.append(_prop(CATEGORIES_KEY, json.dumps(list(categories))))
        create_item(
            session,
            folder=folder,
            message_class=message_class,
            subject=subject,
            is_read=is_read,
            date_received=None if received is None else _EPOCH + timedelta(minutes=received),
            recipients=rows,
            properties=stored,
            attachments=[Attachment(name=f"a{n}.txt") for n in range(attachments)],
            body=body,
            native_body_type=1 if body is not None else None,
        )


def _is_equal(uri: str, value: str, *, indexed: str | None = None) -> str:
    return _comparison("IsEqualTo", uri, value, indexed=indexed)


def _comparison(op: str, uri: str, value: str, *, indexed: str | None = None) -> str:
    path = (
        f'<t:IndexedFieldURI FieldURI="{uri}" FieldIndex="{indexed}"/>'
        if indexed
        else f'<t:FieldURI FieldURI="{uri}"/>'
    )
    return (
        f"<t:{op}>{path}<t:FieldURIOrConstant>"
        f'<t:Constant Value="{value}"/></t:FieldURIOrConstant></t:{op}>'
    )


def _contains(uri: str, value: str, mode: str = "Substring", cmp: str | None = None) -> str:
    comparison = f' ContainmentComparison="{cmp}"' if cmp else ""
    return (
        f'<t:Contains ContainmentMode="{mode}"{comparison}>'
        f'<t:FieldURI FieldURI="{uri}"/><t:Constant Value="{value}"/></t:Contains>'
    )


async def _find(
    client: TestClient,
    expression: str,
    *,
    folder: str = '<t:DistinguishedFolderId Id="inbox"/>',
    view: str = "",
    sort: str = "",
    user: str = ALICE,
    query: str = "",
) -> Element:
    body = (
        '<m:FindItem Traversal="Shallow">'
        "<m:ItemShape><t:BaseShape>Default</t:BaseShape></m:ItemShape>"
        f"{view}<m:Restriction>{expression}</m:Restriction>"
        f"{'<m:SortOrder>' + sort + '</m:SortOrder>' if sort else ''}"
        f"<m:ParentFolderIds>{folder}</m:ParentFolderIds>{query}</m:FindItem>"
    )
    response = await EwsClient(client, username=user, password="pw").call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('FindItemResponseMessage')}")
    return message


def _creation_order(message: Element) -> list[str]:
    """The subjects of a FindItem answer in the order the tests created the items: the folder is
    listed NEWEST FIRST, so the oldest-first reading is the listing reversed."""
    return list(reversed(_subjects(message)))


def _subjects(message: Element) -> list[str]:
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    return [node.text or "" for node in message.iter(_t("Subject"))]


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _total(message: Element) -> str:
    root = message.find(_m("RootFolder"))
    assert root is not None
    return root.get("TotalItemsInView") or ""


# --------------------------------------------------------------------------- #
# The operators, over the properties items have
# --------------------------------------------------------------------------- #


async def test_is_equal_to_a_subject_answers_that_item_only(ews: Fixture) -> None:
    """Seen live: ``FindItem calendar`` with IsEqualTo(item:Subject) returned the whole folder."""
    factory, client = ews
    for name in ("Set2 prod Mac event", "Dentist", "Lunch"):
        _seed(factory, subject=name, role=SpecialFolder.CALENDAR, message_class="IPM.Appointment")

    message = await _find(
        client,
        _is_equal("item:Subject", "set2 PROD mac event"),
        folder='<t:DistinguishedFolderId Id="calendar"/>',
    )

    assert _subjects(message) == ["Set2 prod Mac event"]  # compared without regard to case
    assert _total(message) == "1"


async def test_is_not_equal_to(ews: Fixture) -> None:
    factory, client = ews
    for name in ("a", "b", "c"):
        _seed(factory, subject=name)

    message = await _find(client, _comparison("IsNotEqualTo", "item:Subject", "b"))

    assert _creation_order(message) == ["a", "c"]


async def test_instants_compare_as_instants(ews: Fixture) -> None:
    factory, client = ews
    for index, name in enumerate(("first", "second", "third", "fourth")):
        _seed(factory, subject=name, received=index * 60)  # 00:00 01:00 02:00 03:00 on 1 Jan 2026

    after = await _find(
        client, _comparison("IsGreaterThan", "item:DateTimeReceived", "2026-01-01T01:00:00Z")
    )
    assert _creation_order(after) == ["third", "fourth"]
    at_or_after = await _find(
        client,
        _comparison("IsGreaterThanOrEqualTo", "item:DateTimeReceived", "2026-01-01T01:00:00+00:00"),
    )
    assert _creation_order(at_or_after) == ["second", "third", "fourth"]
    other_zone = await _find(  # 03:00+02:00 is 01:00Z
        client, _comparison("IsLessThan", "item:DateTimeReceived", "2026-01-01T03:00:00+02:00")
    )
    assert _creation_order(other_zone) == ["first"]
    upto = await _find(
        client, _comparison("IsLessThanOrEqualTo", "item:DateTimeReceived", "2026-01-01T01:00:00Z")
    )
    assert _creation_order(upto) == ["first", "second"]


async def test_a_property_can_be_compared_with_another_property(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="received late", received=10)
    with session_scope(factory) as session:
        from pyexchangeserver.store import Item

        item = session.scalar(select(Item))
        assert item is not None
        item.date_sent = _EPOCH + timedelta(minutes=30)
    _seed(factory, subject="received early", received=100)

    message = await _find(
        client,
        '<t:IsLessThan><t:FieldURI FieldURI="item:DateTimeReceived"/><t:FieldURIOrConstant>'
        '<t:FieldURI FieldURI="item:DateTimeSent"/></t:FieldURIOrConstant></t:IsLessThan>',
    )

    assert _subjects(message) == ["received late"]  # the other has no DateTimeSent: no comparison


async def test_and_or_not(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="alpha", is_read=True)
    _seed(factory, subject="alpha two")
    _seed(factory, subject="beta", is_read=True)

    both = await _find(
        client,
        f"<t:And>{_contains('item:Subject', 'alpha')}{_is_equal('message:IsRead', 'true')}</t:And>",
    )
    assert _creation_order(both) == ["alpha"]
    either = await _find(
        client,
        f"<t:Or>{_is_equal('item:Subject', 'beta')}{_is_equal('item:Subject', 'alpha')}</t:Or>",
    )
    assert _creation_order(either) == ["alpha", "beta"]
    neither = await _find(client, f"<t:Not>{_contains('item:Subject', 'alpha')}</t:Not>")
    assert _creation_order(neither) == ["beta"]


@pytest.mark.parametrize(
    ("mode", "comparison", "needle", "expected"),
    [
        ("Substring", None, "ORDER", ["Your order shipped", "Reorder level"]),
        ("Substring", "Exact", "order", ["Your order shipped", "Reorder level"]),
        ("Substring", "Exact", "ORDER", []),
        ("Prefixed", None, "your", ["Your order shipped"]),
        ("FullString", None, "reorder LEVEL", ["Reorder level"]),
        ("PrefixOnWords", None, "ship", ["Your order shipped"]),
        ("ExactPhrase", None, "order shipped", ["Your order shipped"]),
        ("ExactPhrase", None, "order ship", []),
    ],
)
async def test_contains_modes_and_comparisons(
    ews: Fixture, mode: str, comparison: str | None, needle: str, expected: list[str]
) -> None:
    factory, client = ews
    for name in ("Your order shipped", "Reorder level", "Unrelated"):
        _seed(factory, subject=name)

    message = await _find(client, _contains("item:Subject", needle, mode, comparison))

    assert _creation_order(message) == expected


async def test_exists_means_the_item_has_the_property(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        subject="at the office",
        role=SpecialFolder.CALENDAR,
        message_class="IPM.Appointment",
        props=[_prop("eas:Calendar:Location", "Office")],
    )
    _seed(
        factory, subject="somewhere", role=SpecialFolder.CALENDAR, message_class="IPM.Appointment"
    )

    message = await _find(
        client,
        '<t:Exists><t:FieldURI FieldURI="calendar:Location"/></t:Exists>',
        folder='<t:DistinguishedFolderId Id="calendar"/>',
    )

    assert _subjects(message) == ["at the office"]


async def test_excludes_tests_the_bits_of_an_integer_property(ews: Fixture) -> None:
    factory, client = ews
    for name, level in (("low", "0"), ("normal", "1"), ("high", "2")):
        _seed(
            factory,
            subject=name,
            role=SpecialFolder.TASKS,
            message_class="IPM.Task",
            props=[_prop("eas:Tasks:Importance", level)],
        )

    message = await _find(
        client,
        '<t:Excludes><t:FieldURI FieldURI="item:Importance"/><t:Bitmask Value="2"/></t:Excludes>',
        folder='<t:DistinguishedFolderId Id="tasks"/>',
    )
    assert _creation_order(message) == ["low", "normal"]


async def test_excludes_on_a_property_that_is_not_an_integer_is_unsupported_path(
    ews: Fixture,
) -> None:
    """[MS-OXWSCDATA] ErrorUnsupportedPathForQuery: "MUST be returned if an Excludes restriction
    is performed on a non-integer property"."""
    factory, client = ews
    _seed(factory, subject="x")

    message = await _find(
        client,
        '<t:Excludes><t:FieldURI FieldURI="item:Subject"/><t:Bitmask Value="1"/></t:Excludes>',
    )

    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorUnsupportedPathForQuery"


# --------------------------------------------------------------------------- #
# Typed properties
# --------------------------------------------------------------------------- #


async def test_a_message_is_from_a_name_and_from_an_address(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="from bob", sender=("Bob Builder", "bob@build.test"))
    _seed(factory, subject="from amy", sender=("Amy", "amy@other.test"))

    by_address = await _find(client, _is_equal("message:From", "bob@build.test"))
    assert _subjects(by_address) == ["from bob"]
    by_name = await _find(client, _is_equal("message:From", "amy"))
    assert _subjects(by_name) == ["from amy"]
    by_part = await _find(client, _contains("message:From", "build"))
    assert _subjects(by_part) == ["from bob"]
    not_bob = await _find(client, _comparison("IsNotEqualTo", "message:From", "bob@build.test"))
    assert _subjects(not_bob) == ["from amy"]


async def test_read_attachments_class_and_categories(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="read", is_read=True)
    _seed(factory, subject="files", attachments=2, categories=["Red", "Blue"])
    _seed(factory, subject="plain", categories=["Green"])
    _seed(factory, subject="invite", message_class="IPM.Schedule.Meeting.Request")

    assert _creation_order(await _find(client, _is_equal("message:IsRead", "true"))) == ["read"]
    assert _creation_order(await _find(client, _is_equal("message:IsRead", "false"))) == [
        "files",
        "plain",
        "invite",
    ]
    assert _creation_order(await _find(client, _is_equal("item:HasAttachments", "true"))) == [
        "files"
    ]
    assert _creation_order(
        await _find(client, _is_equal("item:ItemClass", "ipm.schedule.meeting.request"))
    ) == ["invite"]
    assert _creation_order(await _find(client, _is_equal("item:Categories", "blue"))) == ["files"]
    assert _creation_order(await _find(client, _contains("item:Categories", "gre"))) == ["plain"]


async def test_importance_is_compared_by_name_and_by_level(ews: Fixture) -> None:
    factory, client = ews
    for name, level in (("low", "0"), ("normal", "1"), ("high", "2")):
        _seed(
            factory,
            subject=name,
            role=SpecialFolder.TASKS,
            message_class="IPM.Task",
            props=[_prop("eas:Tasks:Importance", level)],
        )
    tasks = '<t:DistinguishedFolderId Id="tasks"/>'

    named = await _find(client, _is_equal("item:Importance", "High"), folder=tasks)
    assert _creation_order(named) == ["high"]
    at_least = await _find(
        client, _comparison("IsGreaterThanOrEqualTo", "item:Importance", "Normal"), folder=tasks
    )
    assert _creation_order(at_least) == ["normal", "high"]  # not "High" < "Low" < "Normal"


async def test_a_task_by_status_and_a_calendar_item_by_when(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="open", role=SpecialFolder.TASKS, message_class="IPM.Task")
    _seed(
        factory,
        subject="done",
        role=SpecialFolder.TASKS,
        message_class="IPM.Task",
        props=[_prop(fieldmaps.TASK_COMPLETE_KEY, "1")],
    )
    for name, start in (("morning", "20261020T080000Z"), ("evening", "20261020T190000Z")):
        _seed(
            factory,
            subject=name,
            role=SpecialFolder.CALENDAR,
            message_class="IPM.Appointment",
            props=[
                _prop(fieldmaps.CALENDAR_START_TIME, start),
                _prop(fieldmaps.CALENDAR_END_TIME, start),
            ],
        )

    done = await _find(
        client,
        _is_equal("task:Status", "Completed"),
        folder='<t:DistinguishedFolderId Id="tasks"/>',
    )
    assert _subjects(done) == ["done"]
    evening = await _find(
        client,
        f"<t:And>{_comparison('IsGreaterThanOrEqualTo', 'calendar:Start', '2026-10-20T12:00:00Z')}"
        f"{_comparison('IsLessThan', 'calendar:Start', '2026-10-21T00:00:00Z')}</t:And>",
        folder='<t:DistinguishedFolderId Id="calendar"/>',
    )
    assert _subjects(evening) == ["evening"]


async def test_a_contact_by_name_and_by_its_indexed_address(ews: Fixture) -> None:
    factory, client = ews
    for first, last, email in (("Ann", "Lee", "ann@home.test"), ("Bo", "Kay", "bo@work.test")):
        _seed(
            factory,
            subject="",
            role=SpecialFolder.CONTACTS,
            message_class="IPM.Contact",
            props=[
                _prop("eas:Contacts:FirstName", first),
                _prop("eas:Contacts:LastName", last),
                _prop("eas:Contacts:Email1Address", email),
            ],
        )
    contacts = '<t:DistinguishedFolderId Id="contacts"/>'

    by_address = await _find(
        client,
        _is_equal("contacts:EmailAddress", "bo@work.test", indexed="EmailAddress1"),
        folder=contacts,
    )
    assert len(by_address.findall(f".//{_t('Contact')}")) == 1
    by_name = await _find(client, _is_equal("contacts:DisplayName", "Ann Lee"), folder=contacts)
    assert [c.findtext(_t("GivenName")) for c in by_name.iter(_t("Contact"))] == ["Ann"]


async def test_the_body_text_is_searchable(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="one", body="meet at the usual place")
    _seed(factory, subject="two", body="nothing to see")

    message = await _find(client, _contains("item:Body", "usual place"))

    assert _subjects(message) == ["one"]


async def test_the_parent_folder_id_is_testable(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="in the inbox")
    folder = await EwsClient(client, username=ALICE, password="pw").get_folder(
        "inbox", shape="IdOnly"
    )
    folder_id = folder[0].find(f".//{_t('FolderId')}")
    assert folder_id is not None

    mine = await _find(client, _is_equal("item:ParentFolderId", folder_id.get("Id") or ""))
    assert _subjects(mine) == ["in the inbox"]
    other = await _find(client, _is_equal("item:ParentFolderId", "AAAA"))
    assert _subjects(other) == []


async def test_an_extended_property_is_compared_by_its_type(ews: Fixture) -> None:
    uri = ExtendedFieldURI(
        distinguished_property_set_id="PublicStrings", property_name="Rank", property_type="Integer"
    )
    factory, client = ews
    for name, rank in (("nine", "9"), ("ten", "10"), ("hundred", "100")):
        _seed(factory, subject=name, props=[_prop(store_key(uri), rank)])
    path = (
        '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" PropertyName="Rank" '
        'PropertyType="Integer"/>'
    )

    message = await _find(
        client,
        f'<t:IsGreaterThan>{path}<t:FieldURIOrConstant><t:Constant Value="9"/>'
        "</t:FieldURIOrConstant></t:IsGreaterThan>",
    )

    assert _creation_order(message) == ["ten", "hundred"]  # as numbers; as text "9" > "100"


# --------------------------------------------------------------------------- #
# The restriction narrows BEFORE sorting and paging
# --------------------------------------------------------------------------- #


async def test_paging_counts_the_matches_not_the_folder(ews: Fixture) -> None:
    factory, client = ews
    for index in range(10):
        _seed(
            factory, subject=f"keep {index}" if index % 2 == 0 else f"drop {index}", received=index
        )

    page = await _find(
        client,
        _contains("item:Subject", "keep"),
        view='<m:IndexedPageItemView MaxEntriesReturned="2" Offset="1" BasePoint="Beginning"/>',
    )
    # (the matches newest first -- keep 8, 6, 4, 2, 0 -- one in, two on)
    assert _subjects(page) == ["keep 6", "keep 4"]
    root = page.find(_m("RootFolder"))
    assert root is not None
    assert root.get("TotalItemsInView") == "5"
    assert root.get("IncludesLastItemInRange") == "false"
    assert root.get("IndexedPagingOffset") == "3"

    last = await _find(
        client,
        _contains("item:Subject", "keep"),
        view='<m:IndexedPageItemView MaxEntriesReturned="2" Offset="1" BasePoint="End"/>',
    )
    assert _subjects(last) == ["keep 4", "keep 2"]  # one back from the end of the five matches


async def test_the_restriction_is_applied_before_the_sort(ews: Fixture) -> None:
    factory, client = ews
    for name in ("b match", "a match", "z other", "c match"):
        _seed(factory, subject=name)

    message = await _find(
        client,
        _contains("item:Subject", "match"),
        sort='<t:FieldOrder Order="Descending"><t:FieldURI FieldURI="item:Subject"/>'
        "</t:FieldOrder>",
    )

    assert _subjects(message) == ["c match", "b match", "a match"]


async def test_with_a_query_string_both_must_hold(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="alpha beta")
    _seed(factory, subject="alpha gamma")
    _seed(factory, subject="delta beta")

    message = await _find(
        client,
        _contains("item:Subject", "alpha"),
        query="<m:QueryString>subject:beta</m:QueryString>",
    )

    assert _subjects(message) == ["alpha beta"]


async def test_a_calendar_view_row_is_tested_where_the_occurrence_is(ews: Fixture) -> None:
    from pyexchangeserver.content.recurrence import DAILY, Recurrence

    factory, client = ews
    series = Recurrence(type=DAILY, interval=1, occurrences=3)
    _seed(
        factory,
        subject="standup",
        role=SpecialFolder.CALENDAR,
        message_class="IPM.Appointment",
        props=[
            _prop(fieldmaps.CALENDAR_START_TIME, "20261020T090000Z"),
            _prop(fieldmaps.CALENDAR_END_TIME, "20261020T093000Z"),
            _prop("eas:Calendar:_recurrence", series.to_json()),
        ],
    )
    _seed(
        factory,
        subject="one-off",
        role=SpecialFolder.CALENDAR,
        message_class="IPM.Appointment",
        props=[
            _prop(fieldmaps.CALENDAR_START_TIME, "20261021T150000Z"),
            _prop(fieldmaps.CALENDAR_END_TIME, "20261021T153000Z"),
        ],
    )
    window = '<m:CalendarView StartDate="2026-10-20T00:00:00Z" EndDate="2026-10-23T00:00:00Z"/>'
    calendar = '<t:DistinguishedFolderId Id="calendar"/>'

    everything = await _find(client, _contains("item:Subject", "n"), folder=calendar, view=window)
    assert sorted(_subjects(everything)) == ["one-off", "standup", "standup", "standup"]
    second_day = await _find(
        client,
        f"<t:And>{_comparison('IsGreaterThanOrEqualTo', 'calendar:Start', '2026-10-21T00:00:00Z')}"
        f"{_comparison('IsLessThan', 'calendar:Start', '2026-10-22T00:00:00Z')}</t:And>",
        folder=calendar,
        view=window,
    )
    assert sorted(_subjects(second_day)) == ["one-off", "standup"]  # the 21st's occurrence only
    assert _total(second_day) == "2"


# --------------------------------------------------------------------------- #
# The database pre-filter never costs a match
# --------------------------------------------------------------------------- #


async def test_a_subject_with_a_character_sql_cannot_fold_still_matches(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="Straße 5")
    _seed(factory, subject="Other")

    equal = await _find(client, _is_equal("item:Subject", "STRASSE 5"))
    assert _subjects(equal) == ["Straße 5"]  # ß case-folds to ss; SQLite's lower() does not
    contains = await _find(client, _contains("item:Subject", "strasse"))
    assert _subjects(contains) == ["Straße 5"]


async def test_the_pre_filter_and_the_exact_test_agree_on_instants_and_flags(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="read old", is_read=True, received=0)
    _seed(factory, subject="read new", is_read=True, received=500)
    _seed(factory, subject="unread new", received=500)
    _seed(factory, subject="draft without a date", received=None)

    message = await _find(
        client,
        "<t:And>"
        + _comparison("IsGreaterThan", "item:DateTimeReceived", "2026-01-01T01:00:00Z")
        + _is_equal("message:IsRead", "true")
        + "</t:And>",
    )

    assert _subjects(message) == ["read new"]


# --------------------------------------------------------------------------- #
# What cannot be evaluated is an error, not a restriction that holds for everything
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("expression", "code"),
    [
        (_is_equal("item:Attachments", "x"), "ErrorUnsupportedPathForQuery"),
        (_is_equal("item:NoSuchProperty", "x"), "ErrorUnsupportedPathForQuery"),
        (_is_equal("folder:DisplayName", "x"), "ErrorUnsupportedPathForQuery"),
        (_is_equal("item:Size", "many"), "ErrorInvalidValueForProperty"),
        (_is_equal("message:IsRead", "perhaps"), "ErrorInvalidValueForProperty"),
        (_is_equal("item:DateTimeReceived", "yesterday"), "ErrorInvalidValueForProperty"),
        ("<t:And/>", "ErrorInvalidArgument"),
        ("<t:Not/>", "ErrorInvalidArgument"),
        (
            '<t:IsEqualTo><t:FieldURI FieldURI="item:Subject"/></t:IsEqualTo>',
            "ErrorInvalidArgument",
        ),
        ("<t:Frobnicate/>", "ErrorInvalidArgument"),
    ],
)
async def test_an_unusable_restriction_is_a_typed_error(
    ews: Fixture, expression: str, code: str
) -> None:
    factory, client = ews
    _seed(factory, subject="x")

    message = await _find(client, expression)

    assert message.get("ResponseClass") == "Error"
    assert _code(message) == code


async def test_a_restriction_of_more_than_255_filters_is_too_long(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="x")

    message = await _find(client, "<t:Or>" + _is_equal("item:Subject", "x") * 256 + "</t:Or>")

    assert _code(message) == "ErrorRestrictionTooLong"


async def test_a_property_of_another_kind_of_item_is_simply_absent(ews: Fixture) -> None:
    """calendar:Start on a mail message: the message has none, so no test of it holds."""
    factory, client = ews
    _seed(factory, subject="mail")

    message = await _find(
        client, _comparison("IsGreaterThan", "calendar:Start", "2000-01-01T00:00:00Z")
    )

    assert _subjects(message) == []


# --------------------------------------------------------------------------- #
# A masked item cannot be probed
# --------------------------------------------------------------------------- #


async def test_a_masked_private_item_is_kept_whatever_the_restriction_says(ews: Fixture) -> None:
    factory, client = ews
    _seed(
        factory,
        owner="boss@example.com",
        role=SpecialFolder.CALENDAR,
        message_class="IPM.Appointment",
        subject="Secret 1:1",
        props=[_prop("eas:Calendar:Sensitivity", "2")],
    )
    with session_scope(factory) as session:
        boss = session.scalar(select(User).where(User.primary_address == "boss@example.com"))
        assert boss is not None and boss.mailbox is not None
        calendar = folder_by_role(session, boss.mailbox.id, SpecialFolder.CALENDAR)
        assert calendar is not None
        set_folder_permission(session, calendar, "Reviewer", "asst@example.com")
    boss_calendar = (
        '<t:DistinguishedFolderId Id="calendar"><t:Mailbox><t:EmailAddress>boss@example.com'
        "</t:EmailAddress></t:Mailbox></t:DistinguishedFolderId>"
    )

    for expression in (
        _is_equal("item:Subject", "Secret 1:1"),
        _is_equal("item:Subject", "no such subject at all"),
    ):
        message = await _find(client, expression, folder=boss_calendar, user="asst@example.com")
        assert _subjects(message) == ["Private Appointment"]  # masked, counted either way
        assert _total(message) == "1"


async def test_the_interop_suites_search_for_a_meeting_request_by_class_and_by_location(
    ews: Fixture,
) -> None:
    """MS-OXWSMTGS SearchSingleItem: a Contains(Substring, IgnoreCaseAndNonSpacingCharacters) on
    item:ItemClass, or on calendar:Location of the request sitting in the attendee's Inbox."""
    factory, client = ews
    _seed(
        factory,
        subject="Design review",
        message_class="IPM.Schedule.Meeting.Request",
        props=[_prop("eas:Calendar:Location", "Café Zoom")],
    )
    _seed(factory, subject="Hello")

    by_class = await _find(
        client,
        _contains(
            "item:ItemClass",
            "ipm.schedule.meeting.request",
            cmp="IgnoreCaseAndNonSpacingCharacters",
        ),
    )
    assert _subjects(by_class) == ["Design review"]
    by_location = await _find(
        client,
        _contains("calendar:Location", "CAFE zoom", cmp="IgnoreCaseAndNonSpacingCharacters"),
    )
    assert _subjects(by_location) == ["Design review"]  # é matches e, once marks are ignored
