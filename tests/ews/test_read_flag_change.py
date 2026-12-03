"""EWS SyncFolderItems: a change that moved only the read flag is a ``t:ReadFlagChange``.

macOS Mail learns the read state of an item that is not a message (a calendar item filed in a mail
folder) only from it: its GetItem shape for such an item has no message: field, so a ``t:Update``
left the item unread and Mail marked it read again, once a second. [MS-OXWSSYNC]
SyncFolderItemsReadFlagType.
"""

from __future__ import annotations

import base64
from xml.etree.ElementTree import Element

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.dataclasses import EmailClass
from pyexchangeserver.eas.wbxml import Element as EasElement
from pyexchangeserver.ews.state import (
    SyncStateDecode,
    SyncStateKind,
    decode_item_sync_state,
    encode_item_sync_state,
    encode_sync_state,
)
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    allocate_change_number,
    create_user,
    move_item,
    session_scope,
    update_item,
)
from pyexchangeserver.store.service import content_change_number_of

from .test_ews_item_crud import (
    Fixture,
    _db_item,
    _deliver,
    _make_client,
    _message,
    _t,
    ews,  # noqa: F401  (the fixture)
)
from .test_ews_sync import _changes, _sync_state
from .test_message_flags_read import _filed, _mail_update

_FOLDER = "deleteditems"


async def _sync(client, state: str | None = None) -> tuple[str, list[Element]]:  # type: ignore[no-untyped-def]
    (message,) = await client.sync_folder_items(_FOLDER, state, shape="IdOnly")
    return _sync_state(message), _changes(message)


def _read_flag(change: Element) -> tuple[str, str]:
    assert change.tag == _t("ReadFlagChange"), change.tag
    item_id = change.find(_t("ItemId"))
    is_read = change.find(_t("IsRead"))
    assert item_id is not None and item_id.get("Id") and item_id.get("ChangeKey")
    assert is_read is not None and is_read.text is not None
    assert [child.tag for child in change] == [_t("ItemId"), _t("IsRead")]  # the XSD's order
    return item_id.get("Id") or "", is_read.text


def _set(factory: sessionmaker[Session], item_id: str, **columns: object) -> None:
    with session_scope(factory) as session:
        update_item(session, _db_item(session, item_id), **columns)


def _content_cn(factory: sessionmaker[Session], item_id: str) -> tuple[int | None, int]:
    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        return content_change_number_of(item), item.change_number


@pytest.mark.parametrize("message_class", ["IPM.Appointment", "IPM.Note"])
async def test_mails_read_loop_on_a_filed_item_is_a_read_flag_change(
    ews: Fixture,  # noqa: F811
    message_class: str,
) -> None:
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("cancelled", "body"))
    _filed(factory, item_id, message_class)

    state, changes = await _sync(client)  # priming: the item is a Create
    assert [c.tag for c in changes] == [_t("Create")]

    await client.call(_mail_update(item_id, "0x0e07", 1))
    state, changes = await _sync(client, state)
    (change,) = changes
    assert _read_flag(change) == (item_id, "true")

    # The same change, with the client still at the old state, is stable; the state moved on.
    state, changes = await _sync(client, state)
    assert changes == []

    await client.call(_mail_update(item_id, "0x0e07", 0))
    state, changes = await _sync(client, state)
    (change,) = changes
    assert _read_flag(change) == (item_id, "false")


async def test_a_message_read_through_is_read_is_a_read_flag_change(
    ews: Fixture,  # noqa: F811
) -> None:
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("hello", "body"))
    (message,) = await client.sync_folder_items("inbox", shape="IdOnly")
    state = _sync_state(message)

    _set(factory, item_id, is_read=True)
    (message,) = await client.sync_folder_items("inbox", state, shape="IdOnly")
    (change,) = _changes(message)
    assert _read_flag(change) == (item_id, "true")


async def test_a_content_change_is_an_update(ews: Fixture) -> None:  # noqa: F811
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("hello", "body"))
    _filed(factory, item_id, "IPM.Note")
    state, _ = await _sync(client)

    _set(factory, item_id, subject="changed")
    state, changes = await _sync(client, state)
    assert [c.tag for c in changes] == [_t("Update")]
    assert _content_cn(factory, item_id)[0] is None  # "the change number is a content change"


async def test_a_content_change_and_a_read_change_since_the_state_is_an_update(
    ews: Fixture,  # noqa: F811
) -> None:
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("hello", "body"))
    _filed(factory, item_id, "IPM.Note")
    state, _ = await _sync(client)

    _set(factory, item_id, subject="changed")
    _set(factory, item_id, is_read=True)
    content, cn = _content_cn(factory, item_id)
    assert content is not None and content < cn
    state, changes = await _sync(client, state)
    assert [c.tag for c in changes] == [_t("Update")]

    # The client now holds the content: the next toggle is only a read flag again.
    _set(factory, item_id, is_read=False)
    state, changes = await _sync(client, state)
    (change,) = changes
    assert _read_flag(change) == (item_id, "false")

    # ... and a content change after a toggle ends it (the content number is NULL again).
    _set(factory, item_id, subject="again")
    assert _content_cn(factory, item_id)[0] is None
    state, changes = await _sync(client, state)
    assert [c.tag for c in changes] == [_t("Update")]


async def test_priming_is_a_create_even_after_a_read_change(ews: Fixture) -> None:  # noqa: F811
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("hello", "body"))
    _filed(factory, item_id, "IPM.Appointment")
    await client.call(_mail_update(item_id, "0x0e07", 1))
    assert _content_cn(factory, item_id)[0] is not None

    _, changes = await _sync(client)
    assert [c.tag for c in changes] == [_t("Create")]


async def test_a_row_from_before_the_column_is_backfilled_by_its_first_toggle(
    ews: Fixture,  # noqa: F811
) -> None:
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("hello", "body"))
    _filed(factory, item_id, "IPM.Note")
    state, _ = await _sync(client)
    with session_scope(factory) as session:
        previous = _db_item(session, item_id).change_number
        assert content_change_number_of(_db_item(session, item_id)) is None  # as a migrated row

    _set(factory, item_id, is_read=True)
    content, cn = _content_cn(factory, item_id)
    assert content == previous and cn > previous  # the lazy backfill: the previous number
    state, changes = await _sync(client, state)  # the client's state covers the previous number
    (change,) = changes
    assert _read_flag(change) == (item_id, "true")


async def test_a_move_into_the_folder_is_still_a_create(ews: Fixture) -> None:  # noqa: F811
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("hello", "body"))
    state, _ = await _sync(client)  # Deleted Items, empty so far
    _set(factory, item_id, is_read=True)  # a toggle, then the move: the client is told of the move

    with session_scope(factory) as session:
        item = _db_item(session, item_id)
        deleted = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == item.mailbox_id,
                Folder.special_role == SpecialFolder.DELETED.value,
            )
        )
        assert deleted is not None
        move_item(session, item, deleted)
    assert _content_cn(factory, item_id)[0] is None
    _, changes = await _sync(client, state)
    assert [c.tag for c in changes] == [_t("Create")]


async def test_mails_write_of_the_value_the_appointment_already_has_is_a_read_flag_change(
    ews: Fixture,  # noqa: F811
) -> None:
    """An appointment in Deleted Items is already read; Mail's 0x0E07=1 still takes a number."""
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("cancelled", "body"))
    _filed(factory, item_id, "IPM.Appointment")
    _set(factory, item_id, is_read=True)
    state, changes = await _sync(client)
    assert [c.tag for c in changes] == [_t("Create")]
    _, cn_before = _content_cn(factory, item_id)

    await client.call(_mail_update(item_id, "0x0e07", 1))
    assert _content_cn(factory, item_id)[1] > cn_before  # the write moved the number
    state, changes = await _sync(client, state)
    (change,) = changes
    assert _read_flag(change) == (item_id, "true")


# --------------------------------------------------------------------------- the complete floor
_NS_M = "{http://schemas.microsoft.com/exchange/services/2006/messages}"


async def _isync(
    client,  # type: ignore[no-untyped-def]
    state: str | None = None,
    *,
    max_changes: int = 100,
    window: str = "",
    folder: str = "inbox",
) -> tuple[str, list[Element], str]:
    """One SyncFolderItems (IdOnly) with an optional window: ``(state, changes, last)``."""
    state_xml = f"<m:SyncState>{state}</m:SyncState>" if state else ""
    response = await client.call(
        "<m:SyncFolderItems><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
        f'<m:SyncFolderId><t:DistinguishedFolderId Id="{folder}"/></m:SyncFolderId>'
        f"{state_xml}<m:MaxChangesReturned>{max_changes}</m:MaxChangesReturned>{window}"
        "</m:SyncFolderItems>"
    )
    message = response.find(f".//{_NS_M}SyncFolderItemsResponseMessage")
    assert message is not None
    assert message.findtext(f"{_NS_M}ResponseCode") == "NoError"
    return (
        _sync_state(message),
        _changes(message),
        message.findtext(f"{_NS_M}IncludesLastItemInRange") or "",
    )


def _tags(changes: list[Element]) -> list[str]:
    return [c.tag.rsplit("}", 1)[-1] for c in changes]


def _ids(changes: list[Element]) -> list[str]:
    found = [c.find(f".//{_t('ItemId')}") for c in changes]
    return [(node.get("Id") if node is not None else "") or "" for node in found]


async def test_a_paged_first_sync_never_loses_an_item_read_meanwhile(
    ews: Fixture,  # noqa: F811
) -> None:
    """F1: A, B, C delivered, then A read: page 1 (B, C) moves the watermark past A's content
    number, but the client holds no A, so A arrives whole on page 2, not as a ReadFlagChange."""
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    b = _deliver(factory, _message("B", "body"))
    c = _deliver(factory, _message("C", "body"))
    _set(factory, a, is_read=True)

    state, page1, last1 = await _isync(client, None, max_changes=2)
    assert (_tags(page1), last1) == (["Create", "Create"], "false")
    state, page2, last2 = await _isync(client, state, max_changes=2)
    assert last2 == "true"
    assert sorted(_ids(page1) + _ids(page2)) == sorted([a, b, c])  # A arrived, whole
    assert _t("ReadFlagChange") not in [x.tag for x in page1 + page2]

    # The sync ended the range: now a toggle is only a read flag.
    _set(factory, b, is_read=True)
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["ReadFlagChange"]


async def test_a_paged_delta_never_loses_a_content_change(ews: Fixture) -> None:  # noqa: F811
    """F2: A is edited, more changes follow, then A is read: with paging, A's new subject is
    still delivered (as an Update), never only its read flag."""
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    b = _deliver(factory, _message("B", "body"))
    c = _deliver(factory, _message("C", "body"))
    state, changes, _ = await _isync(client)
    assert len(changes) == 3

    _set(factory, a, subject="A edited")
    _set(factory, b, subject="B edited")
    _set(factory, c, subject="C edited")
    _set(factory, a, is_read=True)

    state, page1, last1 = await _isync(client, state, max_changes=2)
    assert last1 == "false"
    state, page2, last2 = await _isync(client, state, max_changes=2)
    assert last2 == "true"
    assert _tags(page1 + page2) == ["Update", "Update", "Update"]
    assert sorted(_ids(page1 + page2)) == sorted([a, b, c])


async def test_a_toggle_between_two_pages_of_a_delta_stays_an_update_until_the_range_ends(
    ews: Fixture,  # noqa: F811
) -> None:
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    b = _deliver(factory, _message("B", "body"))
    state, _, _ = await _isync(client)

    _set(factory, b, subject="B edited")
    _set(factory, a, is_read=True)
    state, page1, last1 = await _isync(client, state, max_changes=1)
    assert (_tags(page1), last1) == (["Update"], "false")  # B
    # (The floor of this state is the old complete one: A's toggle is judged against it.)
    state, page2, last2 = await _isync(client, state, max_changes=1)
    assert (_tags(page2), last2) == (["ReadFlagChange"], "true")  # A: its content is older


async def test_a_maximum_count_window_never_reports_a_read_flag_change(
    ews: Fixture,  # noqa: F811
) -> None:
    """F2: an item entering a MaximumCount window is whole for a client that never held it."""
    factory, http = ews
    client = _make_client(http)
    x = _deliver(factory, _message("X older", "body"))
    y = _deliver(factory, _message("Y newer", "body"))
    window = "<m:MaximumCount>1</m:MaximumCount>"

    state, changes, last = await _isync(client, None, window=window)
    assert (_ids(changes), last) == ([y], "true")  # X is outside the window
    with session_scope(factory) as session:
        from pyexchangeserver.store import delete_item

        delete_item(session, _db_item(session, y))
    _set(factory, x, is_read=True)  # X enters the window, read

    _, changes, _ = await _isync(client, state, window=window)
    assert _ids(changes).count(x) == 1
    assert _t("ReadFlagChange") not in [c.tag for c in changes]


async def test_a_window_added_to_a_complete_state_reports_no_read_flag_change(
    ews: Fixture,  # noqa: F811
) -> None:
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    _set(factory, a, is_read=True)

    for window in ("<m:NumberOfDays>3</m:NumberOfDays>", "<m:MinimumCount>1</m:MinimumCount>"):
        _, changes, _ = await _isync(client, state, window=window)
        assert _tags(changes) == ["Update"], window
    # ... and without a window the same state still gets the read flag change.
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["ReadFlagChange"]


async def test_the_floor_does_not_rise_after_a_windowed_response(ews: Fixture) -> None:  # noqa: F811
    """A windowed response may have left out changes: a later complete sync must not claim the
    client holds everything as of its watermark."""
    factory, http = ews
    client = _make_client(http)
    x = _deliver(factory, _message("X older", "body"))
    _deliver(factory, _message("Y newer", "body"))
    state, _, _ = await _isync(client, None, window="<m:MaximumCount>1</m:MaximumCount>")
    state, _, last = await _isync(client, state)  # unwindowed, ends the range
    assert last == "true"
    _set(factory, x, is_read=True)
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]  # the client never got X


async def test_an_old_format_sync_state_decodes_with_no_floor(ews: Fixture) -> None:  # noqa: F811
    for old in (
        base64.urlsafe_b64encode(b"i1.epoch.7.12").decode(),  # bound to the folder, no floor
        encode_sync_state("epoch", 7),  # the unbound token
    ):
        decoded = decode_item_sync_state(old, "epoch", 12)
        assert decoded == SyncStateDecode(SyncStateKind.RESUME, 7, 0, True)
    new = encode_item_sync_state("epoch", 9, 12, 5, False)
    assert decode_item_sync_state(new, "epoch", 12) == SyncStateDecode(
        SyncStateKind.RESUME, 9, 5, False
    )
    assert decode_item_sync_state(new, "epoch", 13).kind is SyncStateKind.INVALID
    assert decode_item_sync_state(new, "other", 12).kind is SyncStateKind.PRIME
    for junk in (b"i2.epoch.9.12", b"i2.epoch.9.12.x.1", b"i2.epoch.9.12.-1.1", b"i2.e.9.12.5.2"):
        assert (
            decode_item_sync_state(base64.urlsafe_b64encode(junk).decode(), "epoch", 12).kind
            is SyncStateKind.INVALID
        ), junk


async def test_an_old_format_state_is_accepted_over_ews_and_replaced(
    ews: Fixture,  # noqa: F811
) -> None:
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        epoch = mailbox.sync_epoch
    decoded = base64.urlsafe_b64decode(state).decode().split(".")
    old = base64.urlsafe_b64encode(".".join(["i1", *decoded[1:4]]).encode()).decode()
    assert epoch == decoded[1]

    _set(factory, a, is_read=True)
    state, changes, _ = await _isync(client, old)
    assert _tags(changes) == ["Update"]  # floor 0: a read toggle is reported whole
    _set(factory, a, is_read=False)
    _, changes, _ = await _isync(client, state)  # the response ended the range: floor rose
    assert _tags(changes) == ["ReadFlagChange"]


# --------------------------------------------------------------------------- the marker
async def test_a_core_update_after_a_toggle_is_an_update(ews: Fixture) -> None:  # noqa: F811
    """F3: a write that bypasses the ORM (a script, a migration, old code) moves change_number and
    thereby invalidates the marker."""
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    _set(factory, a, is_read=True)
    state, _, _ = await _isync(client)
    with session_scope(factory) as session:
        item = _db_item(session, a)
        session.execute(
            update(Item)
            .where(Item.id == item.id)
            .values(subject="changed by a script", change_number=Item.change_number + 1000)
        )
        session.execute(
            update(Mailbox).values(next_change_number=Mailbox.next_change_number + 2000)
        )
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]


async def test_a_change_number_moved_without_the_marker_is_an_update(
    ews: Fixture,  # noqa: F811
) -> None:
    """F3: old code bumps change_number and knows nothing of read_toggle_change_number."""
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    _set(factory, a, is_read=True)
    state, _, _ = await _isync(client)
    with session_scope(factory) as session:
        item = _db_item(session, a)
        assert item.content_change_number is not None  # a stale marker is what it leaves
        item.subject = "old code"
        item.change_number = allocate_change_number(session, item.mailbox_id)
    with session_scope(factory) as session:
        assert content_change_number_of(_db_item(session, a)) is None
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]


# --------------------------------------------------------------------------- what is pending
async def test_a_pending_mime_with_a_read_toggle_is_an_update(ews: Fixture) -> None:  # noqa: F811
    """F4a: a MIME assigned (flag_dirty only) and then update_item(is_read)."""
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    with session_scope(factory) as session:
        item = _db_item(session, a)
        item.mime_blob = b"Subject: new\r\n\r\nnew body\r\n"
        update_item(session, item, is_read=True)
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]


async def test_a_flushed_child_edit_then_a_read_toggle_is_an_update(
    ews: Fixture,  # noqa: F811
) -> None:
    """F4b: a property row written and flushed earlier in the transaction took no number."""
    from pyexchangeserver.store.properties import apply_property_changes

    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    with session_scope(factory) as session:
        item = _db_item(session, a)
        apply_property_changes(item, {"x:probe": "1"})
        session.flush()
        update_item(session, item, is_read=True)
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]


async def test_another_object_pending_makes_the_toggle_a_content_change(
    ews: Fixture,  # noqa: F811
) -> None:
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    with session_scope(factory) as session:
        item = _db_item(session, a)
        item.properties.append(ItemProperty(prop_key="x:new", prop_type=0x1F, value_text="1"))
        update_item(session, item, is_read=True)
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]


async def test_the_child_edit_record_is_cleared_with_the_transaction(
    ews: Fixture,  # noqa: F811
) -> None:
    from pyexchangeserver.store.properties import apply_property_changes

    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    with session_scope(factory) as session:
        apply_property_changes(_db_item(session, a), {"x:probe": "1"})
        session.flush()
    state, _, _ = await _isync(client)
    _set(factory, a, is_read=True)  # a new transaction
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["ReadFlagChange"]


async def test_is_read_with_another_field_in_one_update_item_is_an_update(
    ews: Fixture,  # noqa: F811
) -> None:
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    await client.update_item(a, {"message:IsRead": "true", "item:Importance": "High"})
    state, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]

    await client.update_item(
        a, {"message:IsRead": "false"}, set_xml=None, delete_fields=("item:Importance",)
    )
    state, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]

    # a lone IsRead is the read flag
    await client.update_item(a, {"message:IsRead": "true"})
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["ReadFlagChange"]


@pytest.mark.parametrize("already_read", [False, True])
async def test_mails_loop_after_a_complete_sync_is_a_read_flag_change(
    ews: Fixture,  # noqa: F811
    already_read: bool,
) -> None:
    """The macOS Mail loop on an appointment filed in a mail folder, unread and already read."""
    factory, http = ews
    client = _make_client(http)
    item_id = _deliver(factory, _message("cancelled", "body"))
    _filed(factory, item_id, "IPM.Appointment")
    if already_read:
        _set(factory, item_id, is_read=True)
    state, changes, last = await _isync(client, folder=_FOLDER)
    assert (_tags(changes), last) == (["Create"], "true")

    await client.call(_mail_update(item_id, "0x0e07", 1))
    state, changes, _ = await _isync(client, state, folder=_FOLDER)
    assert _tags(changes) == ["ReadFlagChange"]
    assert _read_flag(changes[0]) == (item_id, "true")
    _, changes, _ = await _isync(client, state, folder=_FOLDER)
    assert changes == []


# --------------------------------------------------------------------------- private items
async def test_a_private_item_is_masked_not_a_read_flag_change_for_a_delegate(
    ews: Fixture,  # noqa: F811
) -> None:
    """F6: a ReadFlagChange would hand a delegate without ViewPrivateItems the item's IsRead."""
    from .test_ews_calendar_view import ASST, BOSS, _boss_calendar, _client, _grant_reviewer, _seed

    factory, http = ews
    with session_scope(factory) as session:
        create_user(session, BOSS, "pw", display_name="The Boss")
        create_user(session, ASST, "pw")
    mailbox_id, mid = _seed(
        factory,
        "Secret",
        "20261012T080000Z",
        "20261012T090000Z",
        owner=BOSS,
        props={"eas:Calendar:Sensitivity": "2"},
    )
    _seed(factory, "Team lunch", "20261020T120000Z", "20261020T130000Z", owner=BOSS)
    _grant_reviewer(factory)
    assistant = _client(http, ASST)

    async def sync(state: str | None) -> tuple[str, list[Element]]:
        state_xml = f"<m:SyncState>{state}</m:SyncState>" if state else ""
        response = await assistant.call(
            "<m:SyncFolderItems><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
            f"<m:SyncFolderId>{_boss_calendar()}</m:SyncFolderId>{state_xml}"
            "<m:MaxChangesReturned>100</m:MaxChangesReturned></m:SyncFolderItems>"
        )
        message = response.find(f".//{_NS_M}SyncFolderItemsResponseMessage")
        assert message is not None
        return _sync_state(message), _changes(message)

    state, changes = await sync(None)
    assert _tags(changes) == ["Create", "Create"]
    with session_scope(factory) as session:
        private = session.scalar(select(Item).where(Item.mailbox_id == mailbox_id, Item.mid == mid))
        assert private is not None
        update_item(session, private, is_read=True)
    state, changes = await sync(state)
    assert _tags(changes) == ["Update"]  # the masked stub, no IsRead for the delegate


# --------------------------------------------------------------------------- EAS read changes
async def test_an_eas_read_change_reaches_ews_as_a_read_flag_change(
    ews: Fixture,  # noqa: F811
) -> None:
    """F8: an EAS Sync Change that carries only the read state is a read-state toggle."""
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    with session_scope(factory) as session:
        item = _db_item(session, a)
        change = EasElement("AirSync", "ApplicationData")
        change.add(EasElement("Email", "Read", text="1"))
        EmailClass().update(session, item, change)
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["ReadFlagChange"]
    assert _read_flag(changes[0]) == (a, "true")


async def test_an_eas_read_change_with_a_flag_is_an_update(ews: Fixture) -> None:  # noqa: F811
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    with session_scope(factory) as session:
        item = _db_item(session, a)
        change = EasElement("AirSync", "ApplicationData")
        change.add(EasElement("Email", "Read", text="1"))
        flag = change.add(EasElement("Email", "Flag"))
        flag.add(EasElement("Email", "Status", text="2"))
        EmailClass().update(session, item, change)
        assert item.is_read
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]


# --------------------------------------------------------------------------- follow-up audit
@pytest.mark.parametrize("what", ["subject", "mime"])
async def test_an_item_column_flushed_earlier_then_a_read_toggle_is_an_update(
    ews: Fixture,  # noqa: F811
    what: str,
) -> None:
    """M1: a column or MIME flushed earlier in the transaction took no number of its own."""
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    with session_scope(factory) as session:
        item = _db_item(session, a)
        if what == "subject":
            item.subject = "edited, flushed with no number of its own"
        else:
            item.mime_blob = b"Subject: new\r\n\r\nnew body\r\n"
        session.flush()
        update_item(session, item, is_read=True)
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]


async def test_two_toggles_in_one_transaction_are_read_flag_changes(
    ews: Fixture,  # noqa: F811
) -> None:
    """A toggle's own flush takes a number, so it does not spoil the next toggle."""
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    with session_scope(factory) as session:
        item = _db_item(session, a)
        update_item(session, item, is_read=True)
        update_item(session, item, is_read=False)
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["ReadFlagChange"]


async def test_an_associated_item_is_never_a_read_flag_change(ews: Fixture) -> None:  # noqa: F811
    """L1: a client that synced NormalItems never held an FAI item."""
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    with session_scope(factory) as session:
        _db_item(session, a).is_associated = True
    _deliver(factory, _message("B", "body"))
    state, changes, _ = await _isync(client)
    assert len(changes) == 1
    _set(factory, a, is_read=True)
    response = await client.call(
        "<m:SyncFolderItems><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
        '<m:SyncFolderId><t:DistinguishedFolderId Id="inbox"/></m:SyncFolderId>'
        f"<m:SyncState>{state}</m:SyncState><m:MaxChangesReturned>100</m:MaxChangesReturned>"
        "<m:SyncScope>NormalAndAssociatedItems</m:SyncScope></m:SyncFolderItems>"
    )
    message = response.find(f".//{_NS_M}SyncFolderItemsResponseMessage")
    assert message is not None
    assert _tags(_changes(message)) == ["Update"]


async def test_an_ignore_list_counts_as_a_window(ews: Fixture) -> None:  # noqa: F811
    """L2: an Ignore list leaves a change undelivered; the floor must not rise over it."""
    factory, http = ews
    client = _make_client(http)
    a = _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    _set(factory, a, subject="A edited")  # never delivered: it is ignored
    (message,) = await client.sync_folder_items("inbox", state, shape="IdOnly", ignore=(a,))
    assert _tags(_changes(message)) == []
    ignored_state = _sync_state(message)
    _set(factory, a, is_read=True)
    _, changes, _ = await _isync(client, ignored_state)
    assert _tags(changes) == ["Update"]
    # ... and an Ignore list in the request that carries the toggle: no ReadFlagChange either.
    _set(factory, a, is_read=False)
    _, changes, _ = await _isync(client, state)
    assert _tags(changes) == ["Update"]


async def test_a_forged_state_with_a_huge_number_is_invalid(ews: Fixture) -> None:  # noqa: F811
    """L4: a number over 2**63-1, a sign, a space or an underscore is no state, not an HTTP 500."""
    factory, http = ews
    client = _make_client(http)
    _deliver(factory, _message("A", "body"))
    state, _, _ = await _isync(client)
    parts = base64.urlsafe_b64decode(state).decode().split(".")
    for index, value in ((2, str(10**30)), (2, str(2**63)), (4, str(2**63)), (3, str(10**30))):
        forged = [*parts]
        forged[index] = value
        token = base64.urlsafe_b64encode(".".join(forged).encode()).decode()
        response = await client.call(
            "<m:SyncFolderItems><m:ItemShape><t:BaseShape>IdOnly</t:BaseShape></m:ItemShape>"
            '<m:SyncFolderId><t:DistinguishedFolderId Id="inbox"/></m:SyncFolderId>'
            f"<m:SyncState>{token}</m:SyncState><m:MaxChangesReturned>5</m:MaxChangesReturned>"
            "</m:SyncFolderItems>"
        )
        message = response.find(f".//{_NS_M}SyncFolderItemsResponseMessage")
        assert message is not None
        assert message.findtext(f"{_NS_M}ResponseCode") == "ErrorInvalidSyncStateData", value
    for junk in (" 10", "+1", "1_0", "-1", "\u0661", str(2**63), "1" * 5000):
        for raw in (f"i2.e.{junk}.5.3.1", f"i2.e.10.5.{junk}.1", f"i1.e.{junk}.5", f"s1.e.{junk}"):
            token = base64.urlsafe_b64encode(raw.encode("utf-8")).decode()
            assert decode_item_sync_state(token, "e", 5).kind is SyncStateKind.INVALID, raw
    top = base64.urlsafe_b64encode(f"i2.e.{2**63 - 1}.5.0.1".encode()).decode()
    assert decode_item_sync_state(top, "e", 5).kind is SyncStateKind.RESUME
