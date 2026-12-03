"""EWS follow-up flag (t:Flag) <-> the stored FLAG_KEY bag.

UpdateItem/CreateItem item:Flag on the Message family writes the same stored bag
the EAS side owns (``eas.dataclasses.email.FLAG_KEY``), and GetItem/FindItem
emit t:Flag from it. The StartDate/DueDate bag keys round-trip EWS<->EWS and
reach the EAS wire as tasks:StartDate/DueDate (with their UTC twins) -- the
cross-protocol test pins that. item:Flag
is rejected on classes that never serialize a t:Flag back (Task/Contact/...),
so a write is never silently swallowed.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.dataclasses.email import FLAG_KEY
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as Wbxml
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.fieldmaps import PT_UNICODE
from pyexchangeserver.ews.items import decode_item_id, encode_item_id
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

Fixture = tuple[sessionmaker[Session], TestClient, TestClient]


@pytest_asyncio.fixture
async def flags(tmp_path: Path) -> AsyncIterator[Fixture]:
    """Both the EWS and EAS apps over one store — the flag bag is the shared
    cross-protocol surface, so a flag written on one protocol reads on the other."""
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'flags.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    ews = TestClient(TestServer(build_ews_app(factory)))
    eas = TestClient(TestServer(build_eas_app(factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield factory, ews, eas
    finally:
        await ews.close()
        await eas.close()


# --------------------------------------------------------------------------- #
# EWS helpers
# --------------------------------------------------------------------------- #


def _make_ews(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _find(parent: Element, path: str) -> Element:
    node = parent.find(path)
    assert node is not None, f"missing {path}"
    return node


def _response_code(message: Element) -> str:
    code = _find(message, _m("ResponseCode"))
    assert code.text is not None
    return code.text


async def _make_draft(c: EwsClient, subject: str = "draft") -> str:
    (msg,) = await c.create_item("SaveOnly", subject=subject, saved_folder="drafts")
    assert msg.get("ResponseClass") == "Success", _response_code(msg)
    return _find(msg, f".//{_t('ItemId')}").get("Id") or ""


async def _change_key(c: EwsClient, item_id: str) -> str:
    (got,) = await c.get_item(item_id, shape="IdOnly")
    return _find(got, f".//{_t('ItemId')}").get("ChangeKey") or ""


async def _update(c: EwsClient, item_id: str, updates_xml: str) -> Element:
    """Send a raw UpdateItem with the item's current ChangeKey; return its message.

    The client's ``update_item`` flattens each value into ``<t:Local>text</...>``,
    which cannot express t:Flag's structured child sequence — so flag writes
    build the ItemChange directly.
    """
    change_key = await _change_key(c, item_id)
    body = (
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f'<t:ItemId Id="{item_id}" ChangeKey="{change_key}"/>'
        f"<t:Updates>{updates_xml}</t:Updates>"
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    response = await c.call(body)
    return _find(response, f"{_m('ResponseMessages')}/{_m('UpdateItemResponseMessage')}")


def _flag_value(
    status: str,
    *,
    start: str | None = None,
    due: str | None = None,
    complete: str | None = None,
) -> str:
    """A t:Flag value element (children in FlagStatus<Start<Due<Complete order)."""
    parts = [f"<t:FlagStatus>{status}</t:FlagStatus>"]
    if start is not None:
        parts.append(f"<t:StartDate>{start}</t:StartDate>")
    if due is not None:
        parts.append(f"<t:DueDate>{due}</t:DueDate>")
    if complete is not None:
        parts.append(f"<t:CompleteDate>{complete}</t:CompleteDate>")
    return f"<t:Flag>{''.join(parts)}</t:Flag>"


def _set_flag(value_xml: str) -> str:
    return (
        '<t:SetItemField><t:FieldURI FieldURI="item:Flag"/>'
        f"<t:Message>{value_xml}</t:Message></t:SetItemField>"
    )


_DELETE_FLAG = '<t:DeleteItemField><t:FieldURI FieldURI="item:Flag"/></t:DeleteItemField>'


async def _get_flag(c: EwsClient, item_id: str) -> Element | None:
    (got,) = await c.get_item(item_id)
    assert got.get("ResponseClass") == "Success", _response_code(got)
    return got.find(f".//{_t('Flag')}")


# --------------------------------------------------------------------------- #
# Store / EAS helpers
# --------------------------------------------------------------------------- #


def _message(subject: str, body: str = "body") -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject}@example.net>"
    msg.set_content(body)
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], subject: str) -> tuple[int, int]:
    """Deliver a message to alice's inbox; return (mailbox_id, mid)."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, _message(subject))
        session.flush()
        return mailbox.id, item.mid


def _inbox_fid(factory: sessionmaker[Session]) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        inbox = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id,
                Folder.special_role == SpecialFolder.INBOX.value,
            )
        )
        assert inbox is not None
        return str(inbox.fid)


def _change_number(factory: sessionmaker[Session], mid: int) -> int:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        return item.change_number


def _flag_rows(factory: sessionmaker[Session], mid: int) -> list[str]:
    """The value_text of every stored FLAG_KEY row (to assert exactly one)."""
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        return [p.value_text or "" for p in item.properties if p.prop_key == FLAG_KEY]


def _corrupt_flag(factory: sessionmaker[Session], mid: int) -> None:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        row = next(p for p in item.properties if p.prop_key == FLAG_KEY)
        row.value_text = "{not valid json"


def _make_eas(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _wchild(element: Wbxml, *tags: str) -> Wbxml:
    node = element
    for tag in tags:
        found = node.find(tag)
        assert found is not None, f"missing <{tag}>"
        node = found
    return node


def _wtext(element: Wbxml, tag: str) -> str:
    value = _wchild(element, tag).text
    assert value is not None, f"<{tag}> has no text"
    return value


async def _eas_prime(eas_client: EasClient, fid: str) -> str:
    """Handshake + a first content sync so later syncs report deltas."""
    key = _wtext(await eas_client.sync(fid, "0"), "SyncKey")
    return _wtext(await eas_client.sync(fid, key, body_type=1), "SyncKey")


def _eas_change(server_id: str, *children: Wbxml) -> Wbxml:
    commands = Wbxml("AirSync", "Commands")
    change = commands.add(Wbxml("AirSync", "Change"))
    change.add(Wbxml("AirSync", "ServerId", text=server_id))
    app = change.add(Wbxml("AirSync", "ApplicationData"))
    for child in children:
        app.add(child)
    return commands


def _eas_change_app(collection: Wbxml, server_id: str) -> Wbxml:
    commands = collection.find("Commands")
    assert commands is not None, "expected a Commands block"
    for cmd in commands.children:
        if cmd.tag == "Change" and _wtext(cmd, "ServerId") == server_id:
            return _wchild(cmd, "ApplicationData")
    raise AssertionError(f"no Change echo for ServerId {server_id}")


# --------------------------------------------------------------------------- #
# UpdateItem item:Flag round-trips (Outlook-for-Mac half)
# --------------------------------------------------------------------------- #


async def test_update_flag_flagged_round_trips_with_due_date(flags: Fixture) -> None:
    """SetItemField item:Flag Flagged -> GetItem emits t:Flag Flagged, and a
    DueDate round-trips EWS<->EWS (a stored EWS-only bag key)."""
    _factory, ews, _eas = flags
    c = _make_ews(ews)
    item_id = await _make_draft(c)
    msg = await _update(c, item_id, _set_flag(_flag_value("Flagged", due="2026-08-01T00:00:00Z")))
    assert msg.get("ResponseClass") == "Success", _response_code(msg)

    flag = await _get_flag(c, item_id)
    assert flag is not None
    assert _find(flag, _t("FlagStatus")).text == "Flagged"
    assert _find(flag, _t("DueDate")).text == "2026-08-01T00:00:00Z"


async def test_update_flag_complete_without_date_stamps_now(flags: Fixture) -> None:
    """A Complete flag carrying no CompleteDate is stamped server-side, so GetItem
    emits FlagStatus Complete with a populated CompleteDate."""
    _factory, ews, _eas = flags
    c = _make_ews(ews)
    item_id = await _make_draft(c)
    msg = await _update(c, item_id, _set_flag(_flag_value("Complete")))
    assert msg.get("ResponseClass") == "Success", _response_code(msg)

    flag = await _get_flag(c, item_id)
    assert flag is not None
    assert _find(flag, _t("FlagStatus")).text == "Complete"
    assert (_find(flag, _t("CompleteDate")).text or "").endswith("Z")


async def test_update_flag_delete_and_notflagged_both_clear(flags: Fixture) -> None:
    """DeleteItemField item:Flag and a FlagStatus NotFlagged set both clear the flag."""
    _factory, ews, _eas = flags
    c = _make_ews(ews)
    item_id = await _make_draft(c)

    await _update(c, item_id, _set_flag(_flag_value("Flagged")))
    assert await _get_flag(c, item_id) is not None
    await _update(c, item_id, _DELETE_FLAG)
    assert await _get_flag(c, item_id) is None

    await _update(c, item_id, _set_flag(_flag_value("Flagged")))
    assert await _get_flag(c, item_id) is not None
    await _update(c, item_id, _set_flag(_flag_value("NotFlagged")))
    assert await _get_flag(c, item_id) is None


async def test_update_flag_unknown_status_is_error_untouched(flags: Fixture) -> None:
    """An unknown FlagStatus is wrapped to ErrorInvalidPropertySet (not a request
    fault) and the item is untouched — subject and change key unchanged."""
    _factory, ews, _eas = flags
    c = _make_ews(ews)
    item_id = await _make_draft(c, "orig")
    before_key = await _change_key(c, item_id)

    msg = await _update(c, item_id, _set_flag(_flag_value("Bogus")))
    assert msg.get("ResponseClass") == "Error"
    assert _response_code(msg) == "ErrorInvalidPropertySet"

    (got,) = await c.get_item(item_id)
    assert _find(got, f".//{_t('Subject')}").text == "orig"
    assert await _change_key(c, item_id) == before_key
    assert await _get_flag(c, item_id) is None


async def test_update_flag_on_task_is_error_untouched(flags: Fixture) -> None:
    """item:Flag routes only for Message-family classes: a SetItemField on a Task
    answers ErrorInvalidPropertySet (no silently-swallowed write), item untouched."""
    _factory, ews, _eas = flags
    c = _make_ews(ews)
    (created,) = await c.create_pim_item("Task", "<t:Subject>chore</t:Subject>")
    assert created.get("ResponseClass") == "Success", _response_code(created)
    item_id = _find(created, f".//{_t('ItemId')}").get("Id") or ""
    before_key = await _change_key(c, item_id)

    msg = await _update(c, item_id, _set_flag(_flag_value("Flagged")))
    assert msg.get("ResponseClass") == "Error"
    assert _response_code(msg) == "ErrorInvalidPropertySet"
    assert await _change_key(c, item_id) == before_key


async def test_unflagged_message_has_no_flag_element(flags: Fixture) -> None:
    """An unflagged Message's GetItem carries no t:Flag (byte-stability guard —
    the enabled interop cases must not see a new element)."""
    _factory, ews, _eas = flags
    c = _make_ews(ews)
    item_id = await _make_draft(c)
    assert await _get_flag(c, item_id) is None


async def test_corrupt_flag_bag_still_serves_getitem(flags: Fixture) -> None:
    """Corrupt FLAG_KEY JSON never faults the read path: GetItem still succeeds
    and simply omits t:Flag."""
    factory, ews, _eas = flags
    c = _make_ews(ews)
    item_id = await _make_draft(c)
    await _update(c, item_id, _set_flag(_flag_value("Flagged")))
    decoded = decode_item_id(item_id)
    assert decoded is not None
    _corrupt_flag(factory, decoded[1])

    (got,) = await c.get_item(item_id)
    assert got.get("ResponseClass") == "Success"
    assert got.find(f".//{_t('Flag')}") is None


# --------------------------------------------------------------------------- #
# CreateItem rider + keyed-accumulation dedupe
# --------------------------------------------------------------------------- #


async def test_create_flagged_draft_stores_one_flag_row(flags: Fixture) -> None:
    """A t:Message created with a t:Flag stores exactly one FLAG_KEY row and reads
    back flagged (a SaveOnly draft created flagged)."""
    factory, ews, _eas = flags
    c = _make_ews(ews)
    body = (
        '<m:CreateItem MessageDisposition="SaveOnly">'
        '<m:SavedItemFolderId><t:DistinguishedFolderId Id="drafts"/></m:SavedItemFolderId>'
        "<m:Items><t:Message><t:Subject>flagged draft</t:Subject>"
        f"{_flag_value('Flagged')}</t:Message></m:Items></m:CreateItem>"
    )
    response = await c.call(body)
    msg = _find(response, f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert msg.get("ResponseClass") == "Success", _response_code(msg)
    item_id = _find(msg, f".//{_t('ItemId')}").get("Id") or ""

    decoded = decode_item_id(item_id)
    assert decoded is not None
    assert len(_flag_rows(factory, decoded[1])) == 1
    flag = await _get_flag(c, item_id)
    assert flag is not None and _find(flag, _t("FlagStatus")).text == "Flagged"


async def test_create_duplicate_xprop_uri_dedupes_last_wins(flags: Fixture) -> None:
    """Two ExtendedProperty children with the SAME URI collapse to one stored row
    (document-order last wins) instead of tripping UNIQUE(item_id, prop_key)."""
    _factory, ews, _eas = flags
    c = _make_ews(ews)
    field_uri = '<t:ExtendedFieldURI PropertyTag="0x3005" PropertyType="String"/>'
    body = (
        '<m:CreateItem MessageDisposition="SaveOnly">'
        '<m:SavedItemFolderId><t:DistinguishedFolderId Id="drafts"/></m:SavedItemFolderId>'
        "<m:Items><t:Message><t:Subject>dupe</t:Subject>"
        f"<t:ExtendedProperty>{field_uri}<t:Value>first</t:Value></t:ExtendedProperty>"
        f"<t:ExtendedProperty>{field_uri}<t:Value>second</t:Value></t:ExtendedProperty>"
        "</t:Message></m:Items></m:CreateItem>"
    )
    response = await c.call(body)
    msg = _find(response, f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert msg.get("ResponseClass") == "Success", _response_code(msg)
    item_id = _find(msg, f".//{_t('ItemId')}").get("Id") or ""

    get_body = (
        "<m:GetItem><m:ItemShape><t:BaseShape>Default</t:BaseShape>"
        f"<t:AdditionalProperties>{field_uri}</t:AdditionalProperties>"
        f'</m:ItemShape><m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    got = await c.call(get_body)
    xprops = got.findall(f".//{_t('ExtendedProperty')}")
    assert len(xprops) == 1
    assert _find(xprops[0], _t("Value")).text == "second"


# --------------------------------------------------------------------------- #
# Cross-protocol: the actual ships-value (EWS flag <-> EAS iPhone)
# --------------------------------------------------------------------------- #


async def test_ews_flag_write_propagates_to_eas_with_its_due_date(flags: Fixture) -> None:
    """An EWS flag write (with a DueDate) bumps the item and surfaces on the next
    EAS Sync as a Change whose email:Flag carries everything the bag holds -- Status,
    FlagType and the due date, which the schema pairs with its UTC twin (the
    bag's StartDate/DueDate used to stop at the EWS side)."""
    factory, ews, eas = flags
    mailbox_id, mid = _deliver(factory, "Propagate")
    c = _make_ews(ews)
    eas_client = _make_eas(eas)
    fid = _inbox_fid(factory)
    key = await _eas_prime(eas_client, fid)
    before = _change_number(factory, mid)

    item_id = encode_item_id(mailbox_id, mid)
    msg = await _update(c, item_id, _set_flag(_flag_value("Flagged", due="2026-08-01T00:00:00Z")))
    assert msg.get("ResponseClass") == "Success", _response_code(msg)
    assert _change_number(factory, mid) > before  # iPhone-visible propagation

    app = _eas_change_app(await eas_client.sync(fid, key, body_type=1), str(mid))
    flag = _wchild(app, "Flag")
    assert [child.tag for child in flag.children] == ["Status", "FlagType", "DueDate", "UtcDueDate"]
    assert _wtext(flag, "Status") == "2"
    assert _wtext(flag, "DueDate") == _wtext(flag, "UtcDueDate") == "2026-08-01T00:00:00.000Z"
    assert flag.find("StartDate") is None


async def test_eas_flag_change_reads_flagged_over_ews(flags: Fixture) -> None:
    """A Flag set over EAS (the _apply_flag path) reads back as t:Flag Flagged over
    an EWS GetItem — the same bag, the other direction."""
    factory, ews, eas = flags
    mailbox_id, mid = _deliver(factory, "FromPhone")
    c = _make_ews(ews)
    eas_client = _make_eas(eas)
    fid = _inbox_fid(factory)
    key = await _eas_prime(eas_client, fid)

    await eas_client.sync(
        fid,
        key,
        commands=_eas_change(str(mid), _eas_flag(Status="2", FlagType="Follow up")),
        body_type=1,
    )

    flag = await _get_flag(c, encode_item_id(mailbox_id, mid))
    assert flag is not None
    assert _find(flag, _t("FlagStatus")).text == "Flagged"


def _eas_flag(**fields: str) -> Wbxml:
    flag = Wbxml("Email", "Flag")
    if "Status" in fields:
        flag.add(Wbxml("Email", "Status", text=fields["Status"]))
    if "FlagType" in fields:
        flag.add(Wbxml("Email", "FlagType", text=fields["FlagType"]))
    return flag


# --------------------------------------------------------------------------- #
# PidTagFlagStatus 0x1090 bridge (Apple-Mail half)
# --------------------------------------------------------------------------- #

_FLAG_TAG = '<t:ExtendedFieldURI PropertyTag="0x1090" PropertyType="Integer"/>'
_FLAG_TAG_DECIMAL = '<t:ExtendedFieldURI PropertyTag="4240" PropertyType="Integer"/>'
_PLAIN_TAG = '<t:ExtendedFieldURI PropertyTag="0x3004" PropertyType="String"/>'
_FLAG_STORE_KEY = "ews:xprop:||0x1090||"


def _set_xprop(field_uri: str, value: str) -> str:
    """A SetItemField addressing an ExtendedFieldURI with a single scalar value."""
    return (
        f"<t:SetItemField>{field_uri}<t:Message>"
        f"<t:ExtendedProperty>{field_uri}<t:Value>{value}</t:Value></t:ExtendedProperty>"
        "</t:Message></t:SetItemField>"
    )


def _delete_xprop(field_uri: str) -> str:
    return f"<t:DeleteItemField>{field_uri}</t:DeleteItemField>"


async def _get_xprop(c: EwsClient, item_id: str, field_uri: str) -> str | None:
    """The Value text of a GetItem AdditionalProperties xprop read, or None."""
    body = (
        "<m:GetItem><m:ItemShape><t:BaseShape>Default</t:BaseShape>"
        f"<t:AdditionalProperties>{field_uri}</t:AdditionalProperties>"
        f'</m:ItemShape><m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    got = await c.call(body)
    message = _find(got, f".//{_m('GetItemResponseMessage')}")
    assert message.get("ResponseClass") == "Success", _response_code(message)
    xprop = got.find(f".//{_t('ExtendedProperty')}")
    if xprop is None:
        return None
    value = xprop.find(_t("Value"))
    return value.text if value is not None else None


def _xprop_keys(factory: sessionmaker[Session], mid: int) -> list[str]:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        return [p.prop_key for p in item.properties if p.prop_key.startswith("ews:xprop:")]


def _seed_property(factory: sessionmaker[Session], mid: int, key: str, value: str) -> None:
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        item.properties.append(ItemProperty(prop_key=key, prop_type=PT_UNICODE, value_text=value))


async def test_apple_mail_flag_tag_write_bridges_to_flag(flags: Fixture) -> None:
    """SetItemField 0x1090=2 (the Apple-Mail shape) writes the FLAG_KEY bag, NOT an
    ews:xprop row: GetItem 0x1090 reads 2, GetItem emits t:Flag Flagged, the EAS
    Sync shows Flag Status 2, and no ews:xprop row is stored."""
    factory, ews, eas = flags
    mailbox_id, mid = _deliver(factory, "AppleFlag")
    c = _make_ews(ews)
    eas_client = _make_eas(eas)
    fid = _inbox_fid(factory)
    key = await _eas_prime(eas_client, fid)

    item_id = encode_item_id(mailbox_id, mid)
    msg = await _update(c, item_id, _set_xprop(_FLAG_TAG, "2"))
    assert msg.get("ResponseClass") == "Success", _response_code(msg)

    assert await _get_xprop(c, item_id, _FLAG_TAG) == "2"
    flag = await _get_flag(c, item_id)
    assert flag is not None and _find(flag, _t("FlagStatus")).text == "Flagged"
    assert _xprop_keys(factory, mid) == []  # bridged to the bag, no raw xprop row

    app = _eas_change_app(await eas_client.sync(fid, key, body_type=1), str(mid))
    assert _wtext(_wchild(app, "Flag"), "Status") == "2"


async def test_flag_tag_decimal_spelling_recognized(flags: Fixture) -> None:
    """The decimal tag spelling 4240 bridges identically to hex 0x1090."""
    _factory, ews, _eas = flags
    c = _make_ews(ews)
    item_id = await _make_draft(c)
    msg = await _update(c, item_id, _set_xprop(_FLAG_TAG_DECIMAL, "2"))
    assert msg.get("ResponseClass") == "Success", _response_code(msg)
    assert await _get_xprop(c, item_id, _FLAG_TAG) == "2"


async def test_flag_tag_out_of_domain_and_delete_all_clear(flags: Fixture) -> None:
    """0x1090 values 0 and 3 (out of domain) and a DeleteItemField all clear the
    flag — no garbage Status reaches the bag or the wire."""
    _factory, ews, _eas = flags
    c = _make_ews(ews)
    for clearing in (
        _set_xprop(_FLAG_TAG, "0"),
        _set_xprop(_FLAG_TAG, "3"),
        _delete_xprop(_FLAG_TAG),
    ):
        item_id = await _make_draft(c)
        await _update(c, item_id, _set_xprop(_FLAG_TAG, "2"))
        assert await _get_flag(c, item_id) is not None
        await _update(c, item_id, clearing)
        assert await _get_flag(c, item_id) is None
        assert await _get_xprop(c, item_id, _FLAG_TAG) is None


async def test_stale_flag_xprop_row_is_ignored_without_bag(flags: Fixture) -> None:
    """An old ews:xprop 0x1090 row with no FLAG_KEY bag reads as unflagged
    (bag-only ruling): the 0x1090 read emits nothing and GetItem has no t:Flag."""
    factory, ews, _eas = flags
    c = _make_ews(ews)
    item_id = await _make_draft(c)
    decoded = decode_item_id(item_id)
    assert decoded is not None
    _seed_property(factory, decoded[1], _FLAG_STORE_KEY, "2")

    assert await _get_xprop(c, item_id, _FLAG_TAG) is None
    assert await _get_flag(c, item_id) is None


async def test_flag_bridge_write_purges_stale_xprop_row(flags: Fixture) -> None:
    """An EWS bridge write purges a stale 0x1090 xprop row — the bag becomes the
    single source of truth, with no shadowing row left behind."""
    factory, ews, _eas = flags
    c = _make_ews(ews)
    item_id = await _make_draft(c)
    decoded = decode_item_id(item_id)
    assert decoded is not None
    _seed_property(factory, decoded[1], _FLAG_STORE_KEY, "2")

    await _update(c, item_id, _set_xprop(_FLAG_TAG, "2"))
    assert _xprop_keys(factory, decoded[1]) == []


async def test_stale_row_plus_bag_then_eas_unflag_reads_cleared(flags: Fixture) -> None:
    """Stale 0x1090 xprop row + a live bag, then an EAS unflag (which removes the
    bag but can't purge the xprop row): the 0x1090 read answers cleared — the
    stale row never resurfaces (the shadowing hazard the bridge exists to kill)."""
    factory, ews, eas = flags
    mailbox_id, mid = _deliver(factory, "StaleThenUnflag")
    c = _make_ews(ews)
    eas_client = _make_eas(eas)
    fid = _inbox_fid(factory)
    key = await _eas_prime(eas_client, fid)
    _seed_property(factory, mid, _FLAG_STORE_KEY, "2")

    # EAS sets the bag (never touches xprop rows), so both coexist.
    key = _wtext(
        await eas_client.sync(
            fid, key, commands=_eas_change(str(mid), _eas_flag(Status="2")), body_type=1
        ),
        "SyncKey",
    )
    item_id = encode_item_id(mailbox_id, mid)
    assert await _get_xprop(c, item_id, _FLAG_TAG) == "2"

    # EAS unflag removes the bag; the stale xprop row must NOT answer flagged.
    await eas_client.sync(
        fid, key, commands=_eas_change(str(mid), Wbxml("Email", "Flag")), body_type=1
    )
    assert await _get_xprop(c, item_id, _FLAG_TAG) is None
    assert await _get_flag(c, item_id) is None


async def test_eas_flagged_item_answers_tag_read(flags: Fixture) -> None:
    """An item flagged over EAS answers a 0x1090 read with 2 (the bag is the source)."""
    factory, ews, eas = flags
    mailbox_id, mid = _deliver(factory, "EasFlagRead")
    c = _make_ews(ews)
    eas_client = _make_eas(eas)
    fid = _inbox_fid(factory)
    key = await _eas_prime(eas_client, fid)
    await eas_client.sync(
        fid, key, commands=_eas_change(str(mid), _eas_flag(Status="2")), body_type=1
    )

    assert await _get_xprop(c, encode_item_id(mailbox_id, mid), _FLAG_TAG) == "2"


async def test_non_flag_tag_still_round_trips_as_xprop(flags: Fixture) -> None:
    """A non-flag tag (0x3004, the S04_TC08 tag) still stores and reads as a plain
    ews:xprop row — the bridge does not over-trigger."""
    factory, ews, _eas = flags
    c = _make_ews(ews)
    item_id = await _make_draft(c)
    msg = await _update(c, item_id, _set_xprop(_PLAIN_TAG, "hello"))
    assert msg.get("ResponseClass") == "Success", _response_code(msg)

    assert await _get_xprop(c, item_id, _PLAIN_TAG) == "hello"
    decoded = decode_item_id(item_id)
    assert decoded is not None
    assert _xprop_keys(factory, decoded[1]) == ["ews:xprop:||0x3004||"]


async def test_create_flag_and_tag_dedupe_document_order_last_wins(flags: Fixture) -> None:
    """CreateItem carrying BOTH a t:Flag and a 0x1090 tag collapses to exactly one
    FLAG_KEY row (no xprop row), document-order last wins: the tag comes last here
    and completes the flag."""
    factory, ews, _eas = flags
    c = _make_ews(ews)
    body = (
        '<m:CreateItem MessageDisposition="SaveOnly">'
        '<m:SavedItemFolderId><t:DistinguishedFolderId Id="drafts"/></m:SavedItemFolderId>'
        "<m:Items><t:Message><t:Subject>both</t:Subject>"
        f"{_flag_value('Flagged')}"
        f"<t:ExtendedProperty>{_FLAG_TAG}<t:Value>1</t:Value></t:ExtendedProperty>"
        "</t:Message></m:Items></m:CreateItem>"
    )
    response = await c.call(body)
    msg = _find(response, f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert msg.get("ResponseClass") == "Success", _response_code(msg)
    item_id = _find(msg, f".//{_t('ItemId')}").get("Id") or ""

    decoded = decode_item_id(item_id)
    assert decoded is not None
    assert len(_flag_rows(factory, decoded[1])) == 1
    assert _xprop_keys(factory, decoded[1]) == []
    flag = await _get_flag(c, item_id)
    assert flag is not None and _find(flag, _t("FlagStatus")).text == "Complete"


# --------------------------------------------------------------------------- #
# FindItem extended-URI read rider + IdOnly emission
# --------------------------------------------------------------------------- #


async def _find_item(c: EwsClient, parent: str, shape: str, additional: str = "") -> Element:
    """A raw FindItem over one distinguished parent with an explicit shape and
    (optional) AdditionalProperties; return its response message."""
    add_xml = f"<t:AdditionalProperties>{additional}</t:AdditionalProperties>" if additional else ""
    body = (
        '<m:FindItem Traversal="Shallow">'
        f"<m:ItemShape><t:BaseShape>{shape}</t:BaseShape>{add_xml}</m:ItemShape>"
        f'<m:ParentFolderIds><t:DistinguishedFolderId Id="{parent}"/></m:ParentFolderIds>'
        "</m:FindItem>"
    )
    response = await c.call(body)
    return _find(response, f"{_m('ResponseMessages')}/{_m('FindItemResponseMessage')}")


async def _get_item_raw(c: EwsClient, item_id: str, shape: str, additional: str = "") -> Element:
    """A raw GetItem with an explicit shape and (optional) AdditionalProperties."""
    add_xml = f"<t:AdditionalProperties>{additional}</t:AdditionalProperties>" if additional else ""
    body = (
        "<m:GetItem>"
        f"<m:ItemShape><t:BaseShape>{shape}</t:BaseShape>{add_xml}</m:ItemShape>"
        f'<m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )
    response = await c.call(body)
    return _find(response, f"{_m('ResponseMessages')}/{_m('GetItemResponseMessage')}")


def _message_element(response_message: Element) -> Element:
    """The single serialized t:Message in a GetItem/FindItem response."""
    return _find(response_message, f".//{_t('Message')}")


async def test_finditem_default_additional_properties_emits_xprop(flags: Fixture) -> None:
    """FindItem (Default) naming an xprop in AdditionalProperties emits a
    t:ExtendedProperty per item — the read rider getitem already had."""
    factory, ews, _eas = flags
    mailbox_id, mid = _deliver(factory, "FindXprop")
    c = _make_ews(ews)
    item_id = encode_item_id(mailbox_id, mid)
    await _update(c, item_id, _set_xprop(_PLAIN_TAG, "found"))

    message = await _find_item(c, "inbox", "Default", _PLAIN_TAG)
    xprop = message.find(f".//{_t('ExtendedProperty')}")
    assert xprop is not None
    assert _find(xprop, _t("Value")).text == "found"


async def test_finditem_without_additional_properties_has_no_xprop(flags: Fixture) -> None:
    """A FindItem WITHOUT AdditionalProperties emits no t:ExtendedProperty even
    when a row is stored — the rider fires only for named URIs."""
    factory, ews, _eas = flags
    mailbox_id, mid = _deliver(factory, "FindNoXprop")
    c = _make_ews(ews)
    await _update(c, encode_item_id(mailbox_id, mid), _set_xprop(_PLAIN_TAG, "hidden"))

    message = await _find_item(c, "inbox", "Default")
    assert message.find(f".//{_t('ExtendedProperty')}") is None


async def test_finditem_answers_flag_bridge_for_eas_flagged_item(flags: Fixture) -> None:
    """The 0x1090 bridge answers through FindItem for an EAS-flagged item."""
    factory, ews, eas = flags
    mailbox_id, mid = _deliver(factory, "FindFlag")
    c = _make_ews(ews)
    eas_client = _make_eas(eas)
    fid = _inbox_fid(factory)
    key = await _eas_prime(eas_client, fid)
    await eas_client.sync(
        fid, key, commands=_eas_change(str(mid), _eas_flag(Status="2")), body_type=1
    )

    message = await _find_item(c, "inbox", "Default", _FLAG_TAG)
    xprop = message.find(f".//{_t('ExtendedProperty')}")
    assert xprop is not None and _find(xprop, _t("Value")).text == "2"


async def test_idonly_additional_extended_uri_emits_only_id_and_xprop(flags: Fixture) -> None:
    """BaseShape IdOnly + AdditionalProperties carrying ONLY an ExtendedFieldURI
    returns ItemId + t:ExtendedProperty (and nothing else) over BOTH GetItem and
    FindItem — for a plain xprop AND the 0x1090 bridge — without widening to
    Default. ExtendedFieldURI does not match the FieldURI shape-upgrade trigger."""
    factory, ews, eas = flags
    mailbox_id, mid = _deliver(factory, "IdOnlyXprop")
    c = _make_ews(ews)
    item_id = encode_item_id(mailbox_id, mid)
    await _update(c, item_id, _set_xprop(_PLAIN_TAG, "surgical"))
    # Flag it over EAS so the same item exercises the 0x1090 bridge too.
    eas_client = _make_eas(eas)
    fid = _inbox_fid(factory)
    key = await _eas_prime(eas_client, fid)
    await eas_client.sync(
        fid, key, commands=_eas_change(str(mid), _eas_flag(Status="2")), body_type=1
    )

    for uri, expected in ((_PLAIN_TAG, "surgical"), (_FLAG_TAG, "2")):
        get_msg = await _get_item_raw(c, item_id, "IdOnly", uri)
        find_msg = await _find_item(c, "inbox", "IdOnly", uri)
        for response_message in (get_msg, find_msg):
            item = _message_element(response_message)
            assert [child.tag for child in item] == [_t("ItemId"), _t("ExtendedProperty")]
            assert _find(item, f"{_t('ExtendedProperty')}/{_t('Value')}").text == expected


async def test_pure_idonly_finditem_emits_only_item_id(flags: Fixture) -> None:
    """A pure IdOnly FindItem (no AdditionalProperties) still emits only ItemId —
    the surgical emission never fires without requested URIs."""
    factory, ews, _eas = flags
    mailbox_id, mid = _deliver(factory, "PureIdOnly")
    c = _make_ews(ews)
    await _update(c, encode_item_id(mailbox_id, mid), _set_xprop(_PLAIN_TAG, "unused"))

    message = await _find_item(c, "inbox", "IdOnly")
    item = _message_element(message)
    assert [child.tag for child in item] == [_t("ItemId")]


# --------------------------------------------------------------------------- #
# A stored flag value that is not a flag bag
# --------------------------------------------------------------------------- #


def _store_flag_text(factory: sessionmaker[Session], mid: int, text: str) -> None:
    """Put ``text`` into the message's FLAG_KEY row, whatever it is."""
    with session_scope(factory) as session:
        item = session.scalar(select(Item).where(Item.mid == mid))
        assert item is not None
        row = next((p for p in item.properties if p.prop_key == FLAG_KEY), None)
        if row is None:
            item.properties.append(
                ItemProperty(prop_key=FLAG_KEY, prop_type=PT_UNICODE, value_text=text)
            )
        else:
            row.value_text = text


async def test_ews_set_flag_over_a_non_object_flag_value_succeeds(flags: Fixture) -> None:
    """A stored flag value that is JSON but not an object ("[1]", "1", "null") reads as no
    flag: SetItemField item:Flag still succeeds and keeps the default FlagType (it was an
    internal error)."""
    factory, ews, _eas = flags
    c = _make_ews(ews)
    for text in ("[1]", "1", "null", '"x"'):
        mailbox_id, mid = _deliver(factory, f"Damaged{abs(hash(text))}")
        _store_flag_text(factory, mid, text)
        item_id = encode_item_id(mailbox_id, mid)
        msg = await _update(c, item_id, _set_flag(_flag_value("Flagged")))
        assert msg.get("ResponseClass") == "Success", (text, _response_code(msg))
        flag = await _get_flag(c, item_id)
        assert flag is not None and _find(flag, _t("FlagStatus")).text == "Flagged"
        (row,) = _flag_rows(factory, mid)
        assert '"FlagType": "Flag for follow up"' in row
        done = await _update(c, item_id, _set_flag(_flag_value("Complete")))
        assert done.get("ResponseClass") == "Success", (text, _response_code(done))


async def test_ews_flag_tag_bridge_over_a_non_object_flag_value_succeeds(flags: Fixture) -> None:
    """The PidTagFlagStatus (Apple Mail) write tolerates the same damaged value."""
    factory, ews, _eas = flags
    c = _make_ews(ews)
    mailbox_id, mid = _deliver(factory, "DamagedBridge")
    _store_flag_text(factory, mid, "[1]")
    msg = await _update(c, encode_item_id(mailbox_id, mid), _set_xprop(_FLAG_TAG, "2"))
    assert msg.get("ResponseClass") == "Success", _response_code(msg)


async def test_ews_kept_flag_type_is_a_string(flags: Fixture) -> None:
    """A stored FlagType that is not text is kept as its text, as the web does."""
    factory, ews, _eas = flags
    c = _make_ews(ews)
    mailbox_id, mid = _deliver(factory, "NumericType")
    _store_flag_text(factory, mid, '{"Status": "1", "FlagType": 5}')
    msg = await _update(c, encode_item_id(mailbox_id, mid), _set_flag(_flag_value("Flagged")))
    assert msg.get("ResponseClass") == "Success", _response_code(msg)
    (row,) = _flag_rows(factory, mid)
    assert '"FlagType": "5"' in row


async def test_eas_sync_of_a_message_with_a_non_object_flag_value_succeeds(flags: Fixture) -> None:
    """A message whose stored flag value is not a flag bag syncs to the phone and carries an
    empty Flag (it failed the whole Sync)."""
    factory, _ews, eas = flags
    eas_client = _make_eas(eas)
    fid = _inbox_fid(factory)
    for text in ("[1]", "null", "{not valid json"):
        _mailbox_id, mid = _deliver(factory, f"EasDamaged{abs(hash(text))}")
        _store_flag_text(factory, mid, text)
    key = _wtext(await eas_client.sync(fid, "0"), "SyncKey")
    collection = await eas_client.sync(fid, key, body_type=1)
    commands = collection.find("Commands")
    assert commands is not None
    adds = [c for c in commands.children if c.tag == "Add"]
    assert len(adds) == 3
    for add in adds:
        flag = _wchild(add, "ApplicationData", "Flag")
        assert flag.children == []
