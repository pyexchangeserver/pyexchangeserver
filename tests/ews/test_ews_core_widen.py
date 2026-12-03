"""EWS MS-OXWSCORE widening: CopyItem, UpdateItem append, Post/DistList types.

Mirrors the [MS-OXWSCORE] cases enabled on the Interop harness in
interop-ews.yml (S0x_TC02 CopyItem, S0x_TC04/TC06 UpdateItem append-to-body,
S03/S06_TC01 DistributionList/Post create-get-delete). Driven by the Layer-2
synthetic EwsClient over an in-process aiohttp server, seeding through the real
delivery and store paths.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.delivery import deliver
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.fieldmaps import DLIST_MEMBERS_KEY, PT_UNICODE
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

Fixture = tuple[sessionmaker[Session], TestClient]


@pytest_asyncio.fixture
async def ews(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'ews.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice Example")
    client = TestClient(TestServer(build_ews_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _make_client(client: TestClient) -> EwsClient:
    return EwsClient(client, username="alice@example.com", password="pw")


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _response_code(message: Element) -> str:
    code = message.find(_m("ResponseCode"))
    assert code is not None and code.text is not None
    return code.text


def _find(parent: Element, path: str) -> Element:
    node = parent.find(path)
    assert node is not None, f"missing {path}"
    return node


def _single_item(message: Element) -> Element:
    items = message.find(_m("Items"))
    assert items is not None, "missing <m:Items>"
    item = next(iter(items), None)
    assert item is not None, "<m:Items> is empty"
    return item


def _item_id(item: Element) -> str:
    node = item.find(_t("ItemId"))
    assert node is not None, "missing <t:ItemId>"
    opaque = node.get("Id")
    assert opaque
    return opaque


def _text(parent: Element, tag: str) -> str:
    node = parent.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _message(subject: str, body: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Bob Sender <bob@example.net>"
    msg["To"] = "Alice Example <alice@example.com>"
    msg["Subject"] = subject
    msg.set_content(body)
    return msg.as_bytes()


def _deliver(factory: sessionmaker[Session], raw: bytes) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        item = deliver(session, mailbox, raw)
        return encode_item_id(mailbox.id, item.mid)


def _item_folder_role(factory: sessionmaker[Session], item_id: str) -> str | None:
    decoded = decode_item_id(item_id)
    assert decoded is not None
    with session_scope(factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
        )
        if item is None:
            return None
        folder = session.scalar(select(Folder).where(Folder.id == item.folder_id))
        assert folder is not None
        return folder.special_role


# --------------------------------------------------------------------------- #
# CopyItem ([MS-OXWSCORE] §3.1.4.1, S0x_TC02)
# --------------------------------------------------------------------------- #


async def test_copy_item_returns_fresh_id_both_retrievable(ews: Fixture) -> None:
    factory, client = ews
    source_id = _deliver(factory, _message("Original", "the body"))
    ews_client = _make_client(client)

    (copied,) = await ews_client.copy_item(source_id, to_folder="drafts")
    assert copied.get("ResponseClass") == "Success"
    assert _response_code(copied) == "NoError"
    copy_id = _item_id(_single_item(copied))

    # A copy is a NEW item (unlike MoveItem, which retargets the same id).
    assert copy_id != source_id
    assert _item_folder_role(factory, source_id) == SpecialFolder.INBOX.value
    assert _item_folder_role(factory, copy_id) == SpecialFolder.DRAFTS.value

    # Both the source and the copy resolve through GetItem, with copied content.
    (source,) = await ews_client.get_item(source_id)
    assert source.get("ResponseClass") == "Success"
    assert _text(_single_item(source), _t("Subject")) == "Original"
    (copy,) = await ews_client.get_item(copy_id)
    assert copy.get("ResponseClass") == "Success"
    copy_item = _single_item(copy)
    assert _text(copy_item, _t("Subject")) == "Original"
    assert _text(copy_item, _t("Body")) == "the body\n"


async def test_copy_contact_duplicates_property_bag(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item(
        "Contact", "<t:GivenName>Ada</t:GivenName><t:Surname>Lovelace</t:Surname>"
    )
    source_id = _item_id(_single_item(created))

    (copied,) = await ews_client.copy_item(source_id, to_folder="contacts")
    assert copied.get("ResponseClass") == "Success"
    copy_id = _item_id(_single_item(copied))
    assert copy_id != source_id

    (fetched,) = await ews_client.get_item(copy_id)
    contact = _single_item(fetched)
    assert contact.tag == _t("Contact")
    assert _text(contact, _t("GivenName")) == "Ada"
    assert _text(contact, _t("Surname")) == "Lovelace"


async def test_copy_item_bad_id_is_item_not_found(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    item_id = _deliver(factory, _message("Real", "body"))
    (deleted,) = await ews_client.delete_item(item_id, delete_type="HardDelete")
    assert deleted.get("ResponseClass") == "Success"

    (copied,) = await ews_client.copy_item(item_id, to_folder="drafts")
    assert copied.get("ResponseClass") == "Error"
    assert _response_code(copied) == "ErrorItemNotFound"


# --------------------------------------------------------------------------- #
# UpdateItem AppendToItemField ([MS-OXWSCORE] S0x_TC04/TC06)
# --------------------------------------------------------------------------- #


async def test_append_to_body_of_bodyless_pim_item(ews: Fixture) -> None:
    """S07_TC04-shaped: an append onto a body-less task yields exactly the text."""
    factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("Task", "<t:Subject>A task</t:Subject>")
    item_id = _item_id(_single_item(created))

    (updated,) = await ews_client.update_item(item_id, {}, append_body="Body For Base Item")
    assert updated.get("ResponseClass") == "Success"
    assert _response_code(updated) == "NoError"

    (fetched,) = await ews_client.get_item(item_id)
    task = _single_item(fetched)
    assert task.tag == _t("Task")
    body = task.find(_t("Body"))
    assert body is not None and body.get("BodyType") == "Text"
    assert body.text == "Body For Base Item"


async def test_append_to_body_concatenates_existing(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    item_id = _deliver(factory, _message("Msg", "first"))

    (updated,) = await ews_client.update_item(item_id, {}, append_body="-second")
    assert updated.get("ResponseClass") == "Success"

    (fetched,) = await ews_client.get_item(item_id)
    body = _single_item(fetched).find(_t("Body"))
    assert body is not None
    assert body.text == "first\n-second"


async def test_append_after_set_in_one_change(ews: Fixture) -> None:
    """A SetItemField and an AppendToItemField in one ItemChange compose in order."""
    factory, client = ews
    ews_client = _make_client(client)
    item_id = _deliver(factory, _message("Msg", "discard me"))

    (updated,) = await ews_client.update_item(item_id, {"item:Body": "base"}, append_body="+more")
    assert updated.get("ResponseClass") == "Success"

    (fetched,) = await ews_client.get_item(item_id)
    body = _single_item(fetched).find(_t("Body"))
    assert body is not None
    assert body.text == "base+more"


async def test_append_to_unsupported_field_is_invalid_property_set(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    item_id = _deliver(factory, _message("Msg", "body"))
    # Strict ChangeKey: send the current one so the update reaches the field-set
    # validation this case tests, rather than failing the concurrency precheck.
    (got,) = await ews_client.get_item(item_id, shape="IdOnly")
    item_ref = got.find(f".//{_t('ItemId')}")
    assert item_ref is not None
    change_key = item_ref.get("ChangeKey", "")
    body_xml = (
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f'<t:ItemId Id="{item_id}" ChangeKey="{change_key}"/>'
        "<t:Updates><t:AppendToItemField>"
        '<t:FieldURI FieldURI="item:Subject"/>'
        "<t:Message><t:Subject>nope</t:Subject></t:Message>"
        "</t:AppendToItemField></t:Updates>"
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    response = await ews_client.call(body_xml)
    message = response.find(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    assert message is not None
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidPropertySet"


# --------------------------------------------------------------------------- #
# Post / DistributionList item types ([MS-OXWSPOST] / [MS-OXWSDLIST], S06/S03_TC01)
# --------------------------------------------------------------------------- #


async def test_post_item_create_get_delete_round_trip(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("PostItem", "<t:Subject>A post</t:Subject>")
    assert created.get("ResponseClass") == "Success"
    item = _single_item(created)
    assert item.tag == _t("PostItem")
    item_id = _item_id(item)
    assert _item_folder_role(factory, item_id) == SpecialFolder.INBOX.value

    (fetched,) = await ews_client.get_item(item_id)
    post = _single_item(fetched)
    assert post.tag == _t("PostItem")
    assert _text(post, _t("ItemClass")) == "IPM.Post"
    assert _text(post, _t("Subject")) == "A post"

    (deleted,) = await ews_client.delete_item(item_id, delete_type="HardDelete")
    assert deleted.get("ResponseClass") == "Success"
    (gone,) = await ews_client.get_item(item_id)
    assert gone.get("ResponseClass") == "Error"
    assert _response_code(gone) == "ErrorItemNotFound"


async def test_distribution_list_create_get_delete_round_trip(ews: Fixture) -> None:
    factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("DistributionList", "<t:Subject>Team</t:Subject>")
    assert created.get("ResponseClass") == "Success"
    item = _single_item(created)
    assert item.tag == _t("DistributionList")
    item_id = _item_id(item)
    assert _item_folder_role(factory, item_id) == SpecialFolder.CONTACTS.value

    (fetched,) = await ews_client.get_item(item_id)
    dl = _single_item(fetched)
    assert dl.tag == _t("DistributionList")
    assert _text(dl, _t("ItemClass")) == "IPM.DistList"

    (deleted,) = await ews_client.delete_item(item_id, delete_type="HardDelete")
    assert deleted.get("ResponseClass") == "Success"
    (gone,) = await ews_client.get_item(item_id)
    assert gone.get("ResponseClass") == "Error"


async def test_distribution_list_members_create_get_round_trip(ews: Fixture) -> None:
    """t:Members Create->Get round-trips on a single
    property-bag blob — two members, in order,
    each t:Mailbox Name/EmailAddress echoed back verbatim."""
    _factory, client = ews
    ews_client = _make_client(client)
    members_xml = (
        "<t:Subject>Team</t:Subject><t:Members>"
        "<t:Member><t:Mailbox>"
        "<t:Name>Bob</t:Name><t:EmailAddress>bob@corp.example</t:EmailAddress>"
        "</t:Mailbox></t:Member>"
        "<t:Member><t:Mailbox>"
        "<t:Name>Dave</t:Name><t:EmailAddress>dave@corp.example</t:EmailAddress>"
        "</t:Mailbox></t:Member>"
        "</t:Members>"
    )
    (created,) = await ews_client.create_pim_item("DistributionList", members_xml)
    assert created.get("ResponseClass") == "Success"
    item_id = _item_id(_single_item(created))

    (fetched,) = await ews_client.get_item(item_id)
    assert fetched.get("ResponseClass") == "Success"
    dl = _single_item(fetched)
    assert dl.tag == _t("DistributionList")
    members_el = dl.find(_t("Members"))
    assert members_el is not None
    member_els = members_el.findall(_t("Member"))
    want = [("Bob", "bob@corp.example"), ("Dave", "dave@corp.example")]
    assert len(member_els) == len(want)
    for member_el, (name, email) in zip(member_els, want, strict=True):
        mailbox = member_el.find(_t("Mailbox"))
        assert mailbox is not None
        assert _text(mailbox, _t("Name")) == name
        assert _text(mailbox, _t("EmailAddress")) == email


async def test_distribution_list_members_update_warns_still_invalid_property_set(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """The dlist deferral tripwire on update: SetItemField distributionlist:Members
    keeps today's ErrorInvalidPropertySet answer; the only addition is the WARNING."""
    _factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("DistributionList", "<t:Subject>Team</t:Subject>")
    item_id = _item_id(_single_item(created))
    # Strict ChangeKey: send the current one so the update reaches the field-set
    # validation, rather than failing the concurrency precheck.
    (got,) = await ews_client.get_item(item_id, shape="IdOnly")
    item_ref = got.find(f".//{_t('ItemId')}")
    assert item_ref is not None
    change_key = item_ref.get("ChangeKey", "")
    body_xml = (
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f'<t:ItemId Id="{item_id}" ChangeKey="{change_key}"/>'
        "<t:Updates><t:SetItemField>"
        '<t:FieldURI FieldURI="distributionlist:Members"/>'
        "<t:DistributionList><t:Members><t:Member><t:Mailbox>"
        "<t:EmailAddress>bob@corp.example</t:EmailAddress>"
        "</t:Mailbox></t:Member></t:Members></t:DistributionList>"
        "</t:SetItemField></t:Updates>"
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews.operations.updateitem"):
        response = await ews_client.call(body_xml)
    message = response.find(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    assert message is not None
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidPropertySet"

    tripwire = [r for r in caplog.records if "distributionlist:Members" in r.getMessage()]
    assert len(tripwire) == 1
    assert tripwire[0].levelno == logging.WARNING


async def test_distribution_list_serialize_omits_members_when_absent(ews: Fixture) -> None:
    """Byte-identity guard for the enabled MSOXWSCORE_S03_TC01/TC02/TC03/TC05
    DistributionList cases: a members-less create's GetItem must stay
    byte-identical to `main` — no t:Members element at all."""
    _factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("DistributionList", "<t:Subject>Team</t:Subject>")
    assert created.get("ResponseClass") == "Success"
    item_id = _item_id(_single_item(created))

    (fetched,) = await ews_client.get_item(item_id)
    dl = _single_item(fetched)
    assert dl.tag == _t("DistributionList")
    assert _text(dl, _t("Subject")) == "Team"
    assert dl.find(_t("Members")) is None


async def test_distribution_list_corrupt_members_blob_tolerated(ews: Fixture) -> None:
    """A garbage DLIST_MEMBERS_KEY value_text (e.g. hand-edited or from a future
    schema) degrades to no t:Members — mirrors the calendar `_load_exceptions`
    tolerance pattern; a single bad row must never fault GetItem."""
    factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("DistributionList", "<t:Subject>Team</t:Subject>")
    item_id = _item_id(_single_item(created))
    decoded = decode_item_id(item_id)
    assert decoded is not None
    with session_scope(factory) as session:
        item = session.scalar(
            select(Item).where(Item.mailbox_id == decoded[0], Item.mid == decoded[1])
        )
        assert item is not None
        item.properties.append(
            ItemProperty(prop_key=DLIST_MEMBERS_KEY, prop_type=PT_UNICODE, value_text="{not json")
        )

    (fetched,) = await ews_client.get_item(item_id)
    assert fetched.get("ResponseClass") == "Success"
    dl = _single_item(fetched)
    assert dl.tag == _t("DistributionList")
    assert dl.find(_t("Members")) is None


async def test_distribution_list_without_members_serializes_no_members_element(
    ews: Fixture, caplog: pytest.LogCaptureFixture
) -> None:
    """A Members-less create still emits no log noise
    (the removed tripwire never re-appears) AND its GetItem serializes no
    t:Members child at all — the general "nothing stored, nothing emitted"
    serialize guard."""
    _factory, client = ews
    ews_client = _make_client(client)
    with caplog.at_level(logging.WARNING, logger="pyexchangeserver.ews"):
        (created,) = await ews_client.create_pim_item(
            "DistributionList", "<t:Subject>Team</t:Subject>"
        )
    assert created.get("ResponseClass") == "Success"
    assert not [r for r in caplog.records if "Members" in r.getMessage()]
    item_id = _item_id(_single_item(created))

    (fetched,) = await ews_client.get_item(item_id)
    dl = _single_item(fetched)
    assert dl.find(_t("Members")) is None


async def test_post_item_copy_and_move_source_invalidation(ews: Fixture) -> None:
    """S06_TC02/TC03: a post copies to a fresh id and a move invalidates the source."""
    factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("PostItem", "<t:Subject>A post</t:Subject>")
    source_id = _item_id(_single_item(created))

    (copied,) = await ews_client.copy_item(source_id, to_folder="drafts")
    copy_id = _item_id(_single_item(copied))
    assert copy_id != source_id
    (copy,) = await ews_client.get_item(copy_id)
    assert _text(_single_item(copy), _t("ItemClass")) == "IPM.Post"

    (moved,) = await ews_client.move_item(source_id, to_folder="deleteditems")
    moved_id = _item_id(_single_item(moved))
    assert moved_id != source_id
    (gone,) = await ews_client.get_item(source_id)
    assert gone.get("ResponseClass") == "Error"
    assert _response_code(gone) == "ErrorItemNotFound"
    (found,) = await ews_client.get_item(moved_id)
    assert found.get("ResponseClass") == "Success"


async def test_post_item_move_to_own_folder_invalidates_source(ews: Fixture) -> None:
    """S06_TC03 exactly: a Post defaults to the Inbox and the suite moves it to the
    Inbox, so source == destination — yet MoveItem must still mint a new id and the
    source id must 404. The sibling test above moves to a *different* folder and so
    never exercised this same-folder path (why the case failed on the wire while
    pytest stayed green). Every other item type is created outside the Inbox, so
    only Post reaches source == destination.
    """
    factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("PostItem", "<t:Subject>A post</t:Subject>")
    source_id = _item_id(_single_item(created))

    (moved,) = await ews_client.move_item(source_id, to_folder="inbox")
    moved_id = _item_id(_single_item(moved))
    assert moved_id != source_id

    (gone,) = await ews_client.get_item(source_id)
    assert gone.get("ResponseClass") == "Error"
    assert _response_code(gone) == "ErrorItemNotFound"

    (found,) = await ews_client.get_item(moved_id)
    assert found.get("ResponseClass") == "Success"
    assert _text(_single_item(found), _t("ItemClass")) == "IPM.Post"


def _change_key(item: Element) -> str:
    node = item.find(_t("ItemId"))
    assert node is not None
    change_key = node.get("ChangeKey")
    assert change_key
    return change_key


async def test_update_item_change_key_optimistic_concurrency(ews: Fixture) -> None:
    """A supplied ChangeKey that no longer matches the item -> Error
    IrresolvableConflict; the current key succeeds (and bumps it). An omitted
    ChangeKey skips the check (the lenient rule the 269 green cases rely on)."""
    factory, client = ews
    ews_client = _make_client(client)
    (created,) = await ews_client.create_pim_item("PostItem", "<t:Subject>ck</t:Subject>")
    item = _single_item(created)
    item_id = _item_id(item)
    current = _change_key(item)

    # A stale ChangeKey conflicts.
    (stale,) = await ews_client.update_item(item_id, {}, append_body="x", change_key="CK0")
    assert _response_code(stale) == "ErrorIrresolvableConflict"

    # The current ChangeKey succeeds (and advances it).
    (ok,) = await ews_client.update_item(item_id, {}, append_body="y", change_key=current)
    assert ok.get("ResponseClass") == "Success"

    # Reusing the now-stale key is a real lost-update conflict.
    (stale2,) = await ews_client.update_item(item_id, {}, append_body="z", change_key=current)
    assert _response_code(stale2) == "ErrorIrresolvableConflict"

    # A strict-conformant client tracks the current key: the helper fetches it when
    # not passed, so an "omitted" ChangeKey still updates. A truly absent key on the
    # wire is a conflict (see test_update_item_absent_change_key_conflicts).
    (refreshed,) = await ews_client.update_item(item_id, {}, append_body="w")
    assert refreshed.get("ResponseClass") == "Success"


async def test_update_item_absent_change_key_conflicts(ews: Fixture) -> None:
    """Strict concurrency: a raw UpdateItem carrying an ItemId with no ChangeKey is
    refused with ErrorIrresolvableConflict."""
    factory, client = ews
    ews_client = _make_client(client)
    item_id = _deliver(factory, _message("NoCK", "body"))
    body_xml = (
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f'<t:ItemId Id="{item_id}"/>'
        '<t:Updates><t:SetItemField><t:FieldURI FieldURI="item:Subject"/>'
        "<t:Message><t:Subject>x</t:Subject></t:Message></t:SetItemField></t:Updates>"
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    response = await ews_client.call(body_xml)
    message = response.find(f"{{{NS_M}}}ResponseMessages/{{{NS_M}}}UpdateItemResponseMessage")
    assert message is not None and _response_code(message) == "ErrorIrresolvableConflict"


async def test_getitem_shape_default_names_type_enum(ews: Fixture) -> None:
    """MS-OXWSCORE S04_TC15 mirror: GetItem under each DefaultShapeNamesType —
    AllProperties/Default return the item; IdOnly returns only the ItemId."""
    factory, client = ews
    ews_client = _make_client(client)
    item_id = _deliver(factory, _message("Shape", "body"))
    for shape in ("AllProperties", "Default"):
        (msg,) = await ews_client.get_item(item_id, shape=shape)
        assert msg.get("ResponseClass") == "Success"
        assert msg.find(f".//{_t('Message')}") is not None
    (id_only,) = await ews_client.get_item(item_id, shape="IdOnly")
    assert id_only.get("ResponseClass") == "Success"
    message = id_only.find(f".//{_t('Message')}")
    assert message is not None
    assert [child.tag for child in message] == [_t("ItemId")]  # IdOnly => only ItemId


# --------------------------------------------------------------------------- #
# A4a — t:ExtendedProperty round-trip + PathToExtendedFieldType conflict rules
# (MS-OXWSCORE S04_TC08 mirror)
# --------------------------------------------------------------------------- #


def _xprop_create(field_uri: str, value_xml: str) -> str:
    return (
        '<m:CreateItem MessageDisposition="SaveOnly">'
        '<m:SavedItemFolderId><t:DistinguishedFolderId Id="drafts"/></m:SavedItemFolderId>'
        "<m:Items><t:Message><t:Subject>xp</t:Subject>"
        f"<t:ExtendedProperty>{field_uri}{value_xml}</t:ExtendedProperty>"
        "</t:Message></m:Items></m:CreateItem>"
    )


def _xprop_get(item_id: str, field_uri: str) -> str:
    return (
        "<m:GetItem><m:ItemShape><t:BaseShape>Default</t:BaseShape>"
        f"<t:AdditionalProperties>{field_uri}</t:AdditionalProperties>"
        f'</m:ItemShape><m:ItemIds><t:ItemId Id="{item_id}"/></m:ItemIds></m:GetItem>'
    )


async def test_extended_property_tag_round_trips(ews: Fixture) -> None:
    """A valid PropertyTag+PropertyType ExtendedProperty round-trips over Create->Get."""
    _factory, client = ews
    c = _make_client(client)
    field_uri = '<t:ExtendedFieldURI PropertyTag="0x3004" PropertyType="String"/>'
    created = await c.call(_xprop_create(field_uri, "<t:Value>hello xp</t:Value>"))
    message = created.find(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
    assert message is not None and message.get("ResponseClass") == "Success"
    item_id = _find(message, f".//{_t('ItemId')}").get("Id")
    assert item_id is not None

    got = await c.call(_xprop_get(item_id, field_uri))
    xprop = got.find(f".//{_t('ExtendedProperty')}")
    assert xprop is not None
    assert _find(xprop, _t("ExtendedFieldURI")).get("PropertyTag") == "0x3004"
    assert _find(xprop, _t("Value")).text == "hello xp"


async def test_extended_property_named_string_array_round_trips(ews: Fixture) -> None:
    """A named property (DistinguishedPropertySetId+PropertyName+StringArray) round-trips."""
    _factory, client = ews
    c = _make_client(client)
    field_uri = (
        '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" '
        'PropertyName="Keywords" PropertyType="StringArray"/>'
    )
    values = "<t:Values><t:Value>red</t:Value><t:Value>blue</t:Value></t:Values>"
    created = await c.call(_xprop_create(field_uri, values))
    item_id = _find(created, f".//{_t('ItemId')}").get("Id")
    assert item_id is not None

    got = await c.call(_xprop_get(item_id, field_uri))
    xprop = got.find(f".//{_t('ExtendedProperty')}")
    assert xprop is not None
    got_values = [v.text for v in _find(xprop, _t("Values"))]
    assert got_values == ["red", "blue"]


async def test_extended_property_conflicting_field_uri_is_error(ews: Fixture) -> None:
    """Conflicting PathToExtendedFieldType attribute combos make CreateItem fail."""
    _factory, client = ews
    c = _make_client(client)
    conflicts = (
        # DistinguishedPropertySetId with PropertySetId (two property sets)
        '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" '
        'PropertySetId="00020329-0000-0000-c000-000000000046" PropertyName="X" '
        'PropertyType="String"/>',
        # PropertyTag with a DistinguishedPropertySetId (tag is standalone)
        '<t:ExtendedFieldURI PropertyTag="0x3004" DistinguishedPropertySetId="PublicStrings" '
        'PropertyType="String"/>',
        # PropertyName without any property set
        '<t:ExtendedFieldURI PropertyName="Orphan" PropertyType="String"/>',
    )
    for field_uri in conflicts:
        response = await c.call(_xprop_create(field_uri, "<t:Value>x</t:Value>"))
        message = response.find(f"{_m('ResponseMessages')}/{_m('CreateItemResponseMessage')}")
        assert message is not None and message.get("ResponseClass") == "Error"
        assert _response_code(message) == "ErrorInvalidExtendedProperty"


# --------------------------------------------------------------------------- #
# UpdateItem ExtendedFieldURI set/delete stops the
# atomic-ItemChange poisoning: an edit bundling a MAPI extended property with
# ordinary fields applies both instead of reverting the whole change.
# --------------------------------------------------------------------------- #


def _draft_create(subject: str) -> str:
    return (
        '<m:CreateItem MessageDisposition="SaveOnly">'
        '<m:SavedItemFolderId><t:DistinguishedFolderId Id="drafts"/></m:SavedItemFolderId>'
        f"<m:Items><t:Message><t:Subject>{subject}</t:Subject></t:Message></m:Items>"
        "</m:CreateItem>"
    )


async def _make_draft(c: EwsClient, subject: str) -> str:
    created = await c.call(_draft_create(subject))
    return _find(created, f".//{_t('ItemId')}").get("Id") or ""


async def _current_change_key(c: EwsClient, item_id: str) -> str:
    (got,) = await c.get_item(item_id, shape="IdOnly")
    return _find(got, f".//{_t('ItemId')}").get("ChangeKey") or ""


async def _update_raw(c: EwsClient, item_id: str, updates_xml: str) -> Element:
    """Send a raw UpdateItem carrying updates_xml with the item's current
    ChangeKey (strict optimistic concurrency); return its response message."""
    change_key = await _current_change_key(c, item_id)
    body = (
        '<m:UpdateItem ConflictResolution="AutoResolve" MessageDisposition="SaveOnly">'
        "<m:ItemChanges><t:ItemChange>"
        f'<t:ItemId Id="{item_id}" ChangeKey="{change_key}"/>'
        f"<t:Updates>{updates_xml}</t:Updates>"
        "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
    )
    response = await c.call(body)
    message = response.find(f"{_m('ResponseMessages')}/{_m('UpdateItemResponseMessage')}")
    assert message is not None
    return message


def _set_xprop(field_uri: str, value_xml: str) -> str:
    return (
        f"<t:SetItemField>{field_uri}<t:Message>"
        f"<t:ExtendedProperty>{field_uri}{value_xml}</t:ExtendedProperty>"
        "</t:Message></t:SetItemField>"
    )


_SET_SUBJECT = (
    '<t:SetItemField><t:FieldURI FieldURI="item:Subject"/>'
    "<t:Message><t:Subject>changed</t:Subject></t:Message></t:SetItemField>"
)


async def test_update_item_xprop_and_subject_apply_together(ews: Fixture) -> None:
    """The poisoning regression: one ItemChange bundling a SetItemField(xprop) and a
    SetItemField(item:Subject) applies BOTH — the subject changes and the extended
    property is stored, instead of the whole change reverting."""
    _factory, client = ews
    c = _make_client(client)
    item_id = await _make_draft(c, "orig")
    field_uri = '<t:ExtendedFieldURI PropertyTag="0x3005" PropertyType="String"/>'
    updates = _set_xprop(field_uri, "<t:Value>stored xp</t:Value>") + _SET_SUBJECT
    message = await _update_raw(c, item_id, updates)
    assert message.get("ResponseClass") == "Success"

    got = await c.call(_xprop_get(item_id, field_uri))
    fetched = _find(got, f".//{_m('GetItemResponseMessage')}")
    assert _text(_single_item(fetched), _t("Subject")) == "changed"
    xprop = got.find(f".//{_t('ExtendedProperty')}")
    assert xprop is not None
    assert _find(xprop, _t("Value")).text == "stored xp"


async def test_update_item_xprop_delete_removes_it(ews: Fixture) -> None:
    """DeleteItemField(xprop) removes the stored property — GetItem stops emitting it."""
    _factory, client = ews
    c = _make_client(client)
    item_id = await _make_draft(c, "orig")
    field_uri = '<t:ExtendedFieldURI PropertyTag="0x3005" PropertyType="String"/>'
    set_message = await _update_raw(c, item_id, _set_xprop(field_uri, "<t:Value>v</t:Value>"))
    assert set_message.get("ResponseClass") == "Success"
    got = await c.call(_xprop_get(item_id, field_uri))
    assert got.find(f".//{_t('ExtendedProperty')}") is not None

    delete = f"<t:DeleteItemField>{field_uri}</t:DeleteItemField>"
    del_message = await _update_raw(c, item_id, delete)
    assert del_message.get("ResponseClass") == "Success"
    got = await c.call(_xprop_get(item_id, field_uri))
    assert got.find(f".//{_t('ExtendedProperty')}") is None


async def test_update_item_xprop_conflicting_uri_leaves_item_untouched(ews: Fixture) -> None:
    """A conflicting PathToExtendedFieldType → ErrorInvalidPropertySet with the item
    untouched: neither the subject nor the change key moves."""
    _factory, client = ews
    c = _make_client(client)
    item_id = await _make_draft(c, "orig")
    before_key = await _current_change_key(c, item_id)
    # PropertyTag with a DistinguishedPropertySetId — a tag is standalone.
    field_uri = (
        '<t:ExtendedFieldURI PropertyTag="0x3005" DistinguishedPropertySetId="PublicStrings" '
        'PropertyType="String"/>'
    )
    message = await _update_raw(c, item_id, _set_xprop(field_uri, "<t:Value>x</t:Value>"))
    assert message.get("ResponseClass") == "Error"
    assert _response_code(message) == "ErrorInvalidPropertySet"
    (got,) = await c.get_item(item_id)
    assert _text(_single_item(got), _t("Subject")) == "orig"
    assert await _current_change_key(c, item_id) == before_key


async def test_update_item_xprop_string_array_round_trips(ews: Fixture) -> None:
    """A StringArray-typed SetItemField round-trips t:Values over UpdateItem->GetItem."""
    _factory, client = ews
    c = _make_client(client)
    item_id = await _make_draft(c, "orig")
    field_uri = (
        '<t:ExtendedFieldURI DistinguishedPropertySetId="PublicStrings" '
        'PropertyName="Keywords" PropertyType="StringArray"/>'
    )
    values = "<t:Values><t:Value>alpha</t:Value><t:Value>beta</t:Value></t:Values>"
    message = await _update_raw(c, item_id, _set_xprop(field_uri, values))
    assert message.get("ResponseClass") == "Success"

    got = await c.call(_xprop_get(item_id, field_uri))
    xprop = got.find(f".//{_t('ExtendedProperty')}")
    assert xprop is not None
    assert [v.text for v in _find(xprop, _t("Values"))] == ["alpha", "beta"]
