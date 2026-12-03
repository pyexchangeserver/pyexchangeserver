"""FindItem SortOrder and GroupBy ([MS-OXWSSRCH] 3.1.4.2).

A sort key the server cannot order by used to be skipped with a log line, so offset paging over
``message:From`` or ``calendar:Start`` returned the wrong page in a plausible order; GroupBy
answered a flat ``t:Items``. Now every scalar property an item has orders, the others answer
ErrorUnsupportedPathForSortGroup, and a GroupBy answers ``t:Groups``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree.ElementTree import Element
from xml.sax.saxutils import escape

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.ews.client import EwsClient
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
from pyexchangeserver.store.service import folder_by_role

Fixture = tuple[sessionmaker[Session], TestClient]
ALICE = "alice@example.com"
_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'order.db'}")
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
    to: tuple[str, ...] = (),
    props: Sequence[ItemProperty] = (),
    attachments: int = 0,
    body: str | None = None,
) -> None:
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == owner))
        assert user is not None and user.mailbox is not None
        folder = folder_by_role(session, user.mailbox.id, role)
        assert folder is not None
        rows = [
            Recipient(recipient_type=RecipientType.TO, display_name=n, email_address=n) for n in to
        ]
        if sender is not None:
            rows.append(
                Recipient(
                    recipient_type=RecipientType.ORIG,
                    display_name=sender[0],
                    email_address=sender[1],
                )
            )
        create_item(
            session,
            folder=folder,
            message_class=message_class,
            subject=subject,
            is_read=is_read,
            date_received=None if received is None else _EPOCH + timedelta(minutes=received),
            recipients=rows,
            properties=list(props),
            attachments=[Attachment(name=f"a{n}.txt") for n in range(attachments)],
            body=body,
        )


def _field_order(uri: str, order: str = "Ascending") -> str:
    return f'<t:FieldOrder Order="{order}"><t:FieldURI FieldURI="{uri}"/></t:FieldOrder>'


async def _find(
    client: TestClient,
    *,
    sort: str = "",
    group: str = "",
    view: str = "",
    shape: str = "Default",
    folder: str = '<t:DistinguishedFolderId Id="inbox"/>',
    user: str = ALICE,
) -> Element:
    body = (
        '<m:FindItem Traversal="Shallow">'
        f"<m:ItemShape><t:BaseShape>{shape}</t:BaseShape></m:ItemShape>"
        f"{view}{group}"
        f"{'<m:SortOrder>' + sort + '</m:SortOrder>' if sort else ''}"
        f"<m:ParentFolderIds>{folder}</m:ParentFolderIds></m:FindItem>"
    )
    response = await EwsClient(client, username=user, password="pw").call(body)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('FindItemResponseMessage')}")
    return message


def _subjects(message: Element) -> list[str]:
    assert message.get("ResponseClass") == "Success", message.findtext(_m("ResponseCode"))
    return [node.text or "" for node in message.iter(_t("Subject"))]


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


# --------------------------------------------------------------------------- #
# Orders the server used to skip
# --------------------------------------------------------------------------- #


async def test_messages_sort_by_who_they_are_from(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="from zed", sender=("Zed", "zed@x.test"))
    _seed(factory, subject="from amy", sender=("amy", "amy@x.test"))
    _seed(factory, subject="from bob", sender=("Bob", "bob@x.test"))

    message = await _find(client, sort=_field_order("message:From"))
    assert _subjects(message) == ["from amy", "from bob", "from zed"]  # without regard to case


async def test_the_read_flag_orders_unread_before_read(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="read", is_read=True)
    _seed(factory, subject="unread one")
    _seed(factory, subject="unread two")

    asc = await _find(client, sort=_field_order("message:IsRead"))
    assert _subjects(asc)[-1] == "read"
    desc = await _find(client, sort=_field_order("message:IsRead", "Descending"))
    assert _subjects(desc)[0] == "read"


async def test_importance_orders_by_level_not_by_name(ews: Fixture) -> None:
    factory, client = ews
    for name, level in (("a-low", "0"), ("b-high", "2"), ("c-normal", "1")):
        _seed(
            factory,
            subject=name,
            role=SpecialFolder.TASKS,
            message_class="IPM.Task",
            props=[_prop("eas:Tasks:Importance", level)],
        )

    message = await _find(
        client,
        sort=_field_order("item:Importance", "Descending"),
        folder='<t:DistinguishedFolderId Id="tasks"/>',
    )
    assert _subjects(message) == [
        "b-high",
        "c-normal",
        "a-low",
    ]  # "High" < "Low" < "Normal" in text


async def test_appointments_sort_by_start_and_paging_follows_the_order(ews: Fixture) -> None:
    factory, client = ews
    for name, start in (
        ("late", "20261020T150000Z"),
        ("early", "20261020T080000Z"),
        ("middle", "20261020T110000Z"),
        ("last", "20261021T090000Z"),
    ):
        _seed(
            factory,
            subject=name,
            role=SpecialFolder.CALENDAR,
            message_class="IPM.Appointment",
            props=[_prop("eas:Calendar:StartTime", start), _prop("eas:Calendar:EndTime", start)],
        )

    page = await _find(
        client,
        sort=_field_order("calendar:Start"),
        view='<m:IndexedPageItemView MaxEntriesReturned="2" Offset="2" BasePoint="Beginning"/>',
        folder='<t:DistinguishedFolderId Id="calendar"/>',
    )
    assert _subjects(page) == ["late", "last"]  # the third and fourth by start, not by creation


async def test_files_sort_as_a_flag(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="two files", attachments=2)
    _seed(factory, subject="no files")
    _seed(factory, subject="one file", attachments=1)

    by_files = await _find(client, sort=_field_order("item:HasAttachments", "Descending"))
    assert _subjects(by_files)[-1] == "no files"


async def test_an_extended_property_orders_by_its_type(ews: Fixture) -> None:
    from pyexchangeserver.ews.extended_property import ExtendedFieldURI, store_key

    uri = ExtendedFieldURI(
        distinguished_property_set_id="PublicStrings", property_name="Rank", property_type="Integer"
    )
    factory, client = ews
    for name, rank in (("ten", "10"), ("nine", "9"), ("hundred", "100")):
        _seed(factory, subject=name, props=[_prop(store_key(uri), rank)])

    ext = (
        '<t:FieldOrder Order="Ascending"><t:ExtendedFieldURI '
        'DistinguishedPropertySetId="PublicStrings" PropertyName="Rank" PropertyType="Integer"/>'
        "</t:FieldOrder>"
    )
    message = await _find(client, sort=ext)
    assert _subjects(message) == ["nine", "ten", "hundred"]  # 9 < 10 < 100, not "10" < "100" < "9"


async def test_two_keys_major_then_minor(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="b", is_read=True)
    _seed(factory, subject="a", is_read=True)
    _seed(factory, subject="d")
    _seed(factory, subject="c")

    message = await _find(
        client, sort=_field_order("message:IsRead") + _field_order("item:Subject")
    )
    assert _subjects(message) == ["c", "d", "a", "b"]


# --------------------------------------------------------------------------- #
# What cannot order is an error
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("path", "code"),
    [
        ('<t:FieldURI FieldURI="item:Attachments"/>', "ErrorUnsupportedPathForSortGroup"),
        (
            '<t:FieldURI FieldURI="item:InternetMessageHeaders"/>',
            "ErrorUnsupportedPathForSortGroup",
        ),
        ('<t:FieldURI FieldURI="item:Categories"/>', "ErrorUnsupportedPathForSortGroup"),
        (
            '<t:IndexedFieldURI FieldURI="contacts:EmailAddress" FieldIndex="EmailAddress1"/>',
            "ErrorUnsupportedPathForSortGroup",
        ),
        ('<t:FieldURI FieldURI="item:NoSuchProperty"/>', "ErrorSchemaValidation"),
    ],
)
async def test_a_path_that_cannot_order_is_a_typed_error(
    ews: Fixture, path: str, code: str
) -> None:
    factory, client = ews
    _seed(factory, subject="x")

    message = await _find(client, sort=f'<t:FieldOrder Order="Ascending">{path}</t:FieldOrder>')

    assert message.get("ResponseClass") == "Error"
    assert _code(message) == code


async def test_a_direction_that_is_neither_is_a_schema_error(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="x")

    message = await _find(client, sort=_field_order("item:Subject", "Sideways"))

    assert _code(message) == "ErrorSchemaValidation"


# --------------------------------------------------------------------------- #
# GroupBy
# --------------------------------------------------------------------------- #


def _group_by(uri: str, order: str, aggregate: str, on: str = "item:DateTimeReceived") -> str:
    return (
        f'<m:GroupBy Order="{order}"><t:FieldURI FieldURI="{uri}"/>'
        f'<t:AggregateOn Aggregate="{aggregate}"><t:FieldURI FieldURI="{on}"/></t:AggregateOn>'
        "</m:GroupBy>"
    )


def _groups(message: Element) -> list[tuple[str, list[str]]]:
    assert message.get("ResponseClass") == "Success", _code(message)
    root = message.find(_m("RootFolder"))
    assert root is not None and root.find(_t("Items")) is None
    return [
        (g.findtext(_t("GroupIndex")) or "", [s.text or "" for s in g.iter(_t("Subject"))])
        for g in root.iter(_t("GroupedItems"))
    ]


async def test_group_by_answers_groups_ordered_by_their_newest_item(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="red", sender=("A", "a@x.test"), to=(), received=1)
    _seed(factory, subject="blue", sender=("B", "b@x.test"), received=30)
    _seed(factory, subject="green", sender=("A", "a@x.test"), received=5)
    _seed(factory, subject="cyan", sender=("B", "b@x.test"), received=2)

    message = await _find(client, group=_group_by("message:From", "Descending", "Maximum"))

    # (a group's items are listed as the folder lists them: newest first)
    assert _groups(message) == [("B", ["blue", "cyan"]), ("A", ["green", "red"])]
    root = message.find(_m("RootFolder"))
    assert root is not None and root.get("TotalItemsInView") == "4"
    assert root.get("IncludesLastItemInRange") == "true"


async def test_group_by_ascending_minimum_orders_the_other_way(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="red", sender=("A", "a@x.test"), received=1)
    _seed(factory, subject="blue", sender=("B", "b@x.test"), received=30)
    _seed(factory, subject="green", sender=("A", "a@x.test"), received=50)

    message = await _find(client, group=_group_by("message:From", "Ascending", "Minimum"))

    # A's oldest is 1, B's 30 (the items of a group newest first, as the folder lists them)
    assert _groups(message) == [("A", ["green", "red"]), ("B", ["blue"])]


async def test_the_sort_order_orders_within_a_group(ews: Fixture) -> None:
    factory, client = ews
    for subject in ("b", "c", "a"):
        _seed(factory, subject=subject, sender=("Z", "z@x.test"))

    message = await _find(
        client,
        group=_group_by("message:From", "Ascending", "Maximum"),
        sort=_field_order("item:Subject", "Descending"),
    )

    assert _groups(message) == [("Z", ["c", "b", "a"])]


async def test_paging_counts_items_and_cuts_groups(ews: Fixture) -> None:
    factory, client = ews
    for index in range(3):
        _seed(factory, subject=f"a{index}", sender=("A", "a@x.test"), received=index)
    for index in range(3):
        _seed(factory, subject=f"b{index}", sender=("B", "b@x.test"), received=10 + index)

    message = await _find(
        client,
        group=_group_by("message:From", "Ascending", "Maximum"),
        view='<m:IndexedPageItemView MaxEntriesReturned="4" Offset="1" BasePoint="Beginning"/>',
    )

    # (the folder lists b2 b1 b0 a2 a1 a0, grouped A before B: a2 a1 a0 b2 b1 b0, one in, four on)
    assert _groups(message) == [("A", ["a1", "a0"]), ("B", ["b2", "b1"])]
    root = message.find(_m("RootFolder"))
    assert root is not None
    assert root.get("TotalItemsInView") == "6"
    assert root.get("IndexedPagingOffset") == "5"
    assert root.get("IncludesLastItemInRange") == "false"


async def test_the_standard_conversation_topic_grouping(ews: Fixture) -> None:
    factory, client = ews
    _seed(factory, subject="Lunch plans", received=1)
    _seed(factory, subject="Re: Lunch plans", received=9)
    _seed(factory, subject="Budget", received=5)

    message = await _find(
        client,
        group='<m:DistinguishedGroupBy Order="Descending">'
        "<t:StandardGroupBy>ConversationTopic</t:StandardGroupBy></m:DistinguishedGroupBy>",
    )

    assert _groups(message) == [
        ("Lunch plans", ["Re: Lunch plans", "Lunch plans"]),  # (newest first, as listed)
        ("Budget", ["Budget"]),
    ]


async def test_a_group_with_nothing_in_it_is_an_empty_groups_element(ews: Fixture) -> None:
    _factory, client = ews

    message = await _find(client, group=_group_by("item:Subject", "Ascending", "Maximum"))

    assert _groups(message) == []


def _aggregate(uri: str, aggregate: str, on: str) -> str:
    return (
        f'<t:FieldURI FieldURI="{uri}"/>'
        f'<t:AggregateOn Aggregate="{aggregate}"><t:FieldURI FieldURI="{on}"/></t:AggregateOn>'
    )


@pytest.mark.parametrize(
    "group",
    [
        _group_by("item:Attachments", "Descending", "Maximum"),
        _group_by("item:Subject", "Descending", "Maximum", "item:Categories"),
    ],
)
async def test_grouping_by_or_aggregating_on_an_unorderable_path_is_a_typed_error(
    ews: Fixture, group: str
) -> None:
    _factory, client = ews

    message = await _find(client, group=group)

    assert message.get("ResponseClass") == "Error"
    assert _code(message) == "ErrorUnsupportedPathForSortGroup"


@pytest.mark.parametrize(
    "group",
    [
        '<m:GroupBy Order="Descending"><t:FieldURI FieldURI="item:Subject"/></m:GroupBy>',
        '<m:GroupBy Order="Descending">'
        f"{_aggregate('item:Subject', 'Median', 'item:Size')}</m:GroupBy>",
        f"<m:GroupBy>{_aggregate('item:Subject', 'Maximum', 'item:Size')}</m:GroupBy>",
        '<m:DistinguishedGroupBy Order="Ascending">'
        "<t:StandardGroupBy>Nothing</t:StandardGroupBy></m:DistinguishedGroupBy>",
    ],
)
async def test_a_malformed_grouping_is_a_schema_error(ews: Fixture, group: str) -> None:
    _factory, client = ews

    message = await _find(client, group=group)

    assert _code(message) == "ErrorSchemaValidation"


# --------------------------------------------------------------------------- #
# A masked item gives nothing away through the order or the group name
# --------------------------------------------------------------------------- #


async def test_a_masked_private_item_is_grouped_under_no_name(ews: Fixture) -> None:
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

    message = await _find(
        client,
        group=_group_by("item:Subject", "Ascending", "Maximum", "item:Subject"),
        folder='<t:DistinguishedFolderId Id="calendar"><t:Mailbox><t:EmailAddress>'
        "boss@example.com</t:EmailAddress></t:Mailbox></t:DistinguishedFolderId>",
        user="asst@example.com",
    )

    assert message.get("ResponseClass") == "Success"
    indexes = [g.findtext(_t("GroupIndex")) for g in message.iter(_t("GroupedItems"))]
    assert indexes == [""]  # the real subject is not the name of the group
    assert "Secret" not in escape(str(list(message.iter())))
