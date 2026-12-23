"""One item no reader can handle does not keep the others from the devices.

The date bugs of ``test_dates_at_the_calendars_ends.py`` had one effect in common: a single stored
item raised while a whole folder was being answered, the answer became an HTTP 500, and the device
asked again for ever. Those causes are gone; this is what the devices get should another turn up
(:mod:`pyexchangeserver.unreadable`). The item that cannot be read is made here by a reader that
fails for it, whatever it holds.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import pytest
from sqlalchemy.exc import OperationalError

from apple_clients import SyncCollection, sync_request
from pyexchangeserver.eas.client import EasClientError
from pyexchangeserver.eas.commands import sync as eas_sync
from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews import serializers
from pyexchangeserver.ews.operations import getitem
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.store import Item
from scenarios.devices import World

ODD = "Odd"


def _failing(reader: Callable, error: Exception) -> Callable:
    """``reader``, but failing for the item called :data:`ODD` when more than its id is asked."""

    def read(*args: object, **kwargs: object) -> object:
        for argument in args:
            if isinstance(argument, Item) and argument.subject == ODD and "IdOnly" not in args:
                raise error
        return reader(*args, **kwargs)

    return read


@pytest.fixture
def unreadable(monkeypatch: pytest.MonkeyPatch) -> Callable[[Exception], None]:
    def make(error: Exception) -> None:
        for module, name in (
            (eas_sync, "serialize_for_request"),
            (serializers, "serialize_item"),
            (getitem, "serialize_item"),
        ):
            monkeypatch.setattr(module, name, _failing(getattr(module, name), error))

    return make


async def _three_letters(world: World) -> None:
    for subject in ("First", ODD, "Last"):
        await world.deliver_mail(subject)


async def test_the_iphone_gets_the_rest_of_the_folder(
    world: World, unreadable: Callable[[Exception], None], caplog: pytest.LogCaptureFixture
) -> None:
    unreadable(OverflowError("date value out of range"))
    await _three_letters(world)
    with caplog.at_level(logging.ERROR):
        await world.iphone.sync("Inbox")
    assert {mail.subject for mail in world.iphone.view("Inbox")} == {"First", "Last"}
    (record,) = [r for r in caplog.records if "cannot be read" in r.getMessage()]
    assert record.exc_info is not None  # with its traceback: it is a bug to be found

    await world.deliver_mail("Later")
    await world.iphone.sync("Inbox")
    assert {mail.subject for mail in world.iphone.view("Inbox")} == {"First", "Last", "Later"}


async def test_the_item_arrives_as_new_once_it_can_be_read_and_changes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The phone was not given it, so it must not be told of a change to something it holds."""
    with monkeypatch.context() as broken:
        broken.setattr(
            eas_sync,
            "serialize_for_request",
            _failing(eas_sync.serialize_for_request, ValueError("odd")),
        )
        await _three_letters(world)
        await world.iphone.sync("Inbox")
        await world.iphone.sync("Inbox")  # (the phone acknowledges the answer it got)
    odd = next(mail for mail in await world.mac.items("inbox") if mail.subject == ODD)
    await world.mac.mark_read(odd, True)

    result = await world.iphone.sync("Inbox")
    assert ([mail.subject for mail in result.added], result.changed) == ([ODD], [])


async def test_it_arrives_as_new_in_the_folder_the_phone_filed_it_in(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MoveItems gave the phone the new id, and the folder's Add would have brought the message."""
    await world.deliver_mail(ODD)
    (mail,) = (await world.iphone.sync("Inbox")).added
    await world.mac.create_folder("Receipts")
    await world.iphone.refresh_folders()
    await world.iphone.sync("Receipts")
    with monkeypatch.context() as broken:
        broken.setattr(
            eas_sync,
            "serialize_for_request",
            _failing(eas_sync.serialize_for_request, ValueError("odd")),
        )
        await world.iphone.move(mail.server_id, "Inbox", "Receipts")
        await world.iphone.sync("Receipts")
        await world.iphone.sync("Receipts")  # (the phone acknowledges the answer it got)
    await world.mac.mark_read(await world.mac.item("Receipts", ODD), True)

    result = await world.iphone.sync("Receipts")
    assert ([mail.subject for mail in result.added], result.changed) == ([ODD], [])


async def test_a_fetch_of_it_answers_for_it_alone(
    world: World, unreadable: Callable[[Exception], None]
) -> None:
    await _three_letters(world)
    await world.iphone.sync("Inbox")
    held = {mail.subject: mail.server_id for mail in world.iphone.view("Inbox")}
    unreadable(KeyError("odd"))
    commands = Element("AirSync", "Commands")
    for subject in ("First", ODD):
        fetch = commands.add(Element("AirSync", "Fetch"))
        fetch.add(Element("AirSync", "ServerId", text=held[subject]))
    folder = world.iphone.folder_id("Inbox")
    key = world.iphone._keys[folder]
    answer = await world.iphone.eas.send(
        "Sync", sync_request([SyncCollection(folder, key, "Email", commands=commands)])
    )
    assert answer is not None
    responses = answer.children[0].children[0].find("Responses")
    assert responses is not None
    status = {
        leaf.text: next(node.text for node in fetch.children if node.tag == "Status")
        for fetch in responses.children
        for leaf in fetch.children
        if leaf.tag == "ServerId"
    }
    assert status == {held["First"]: "1", held[ODD]: "6"}


async def test_the_mac_is_told_which_item_cannot_be_read(
    world: World, unreadable: Callable[[Exception], None]
) -> None:
    unreadable(OverflowError("date value out of range"))
    await _three_letters(world)
    shape = "<m:ItemShape><t:BaseShape>AllProperties</t:BaseShape></m:ItemShape>"
    listed = await world.mac_2013.ews.call(
        f"<m:SyncFolderItems>{shape}"
        '<m:SyncFolderId><t:DistinguishedFolderId Id="inbox"/></m:SyncFolderId>'
        "<m:MaxChangesReturned>100</m:MaxChangesReturned></m:SyncFolderItems>"
    )
    found = await world.mac_2013.ews.call(
        f'<m:FindItem Traversal="Shallow">{shape}'
        '<m:ParentFolderIds><t:DistinguishedFolderId Id="inbox"/></m:ParentFolderIds></m:FindItem>'
    )
    ids = [node.get("Id") for node in listed.iter(f"{{{NS_T}}}ItemId")]
    assert len(ids) == 3 and set(ids) == {
        node.get("Id") for node in found.iter(f"{{{NS_T}}}ItemId")
    }
    for answer in (listed, found):
        subjects = {node.text for node in answer.iter(f"{{{NS_T}}}Subject")}
        assert subjects == {"First", "Last"}  # the third by its id alone

    read = await world.mac_2013.ews.call(
        f"<m:GetItem>{shape}<m:ItemIds>"
        + "".join(f'<t:ItemId Id="{item_id}"/>' for item_id in ids)
        + "</m:ItemIds></m:GetItem>"
    )
    codes = [node.text for node in read.iter(f"{{{NS_M}}}ResponseCode")]
    assert sorted(codes) == ["ErrorItemCorrupt", "NoError", "NoError"]


async def test_a_database_error_is_not_the_items(
    world: World, unreadable: Callable[[Exception], None]
) -> None:
    """It fails the request, and the phone, whose key has not moved, sends it again."""
    unreadable(OperationalError("SELECT", {}, Exception("database is locked")))
    await _three_letters(world)
    with pytest.raises(EasClientError, match="500"):
        await world.iphone.sync("Inbox")
