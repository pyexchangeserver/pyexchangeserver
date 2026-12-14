"""The EAS folder hierarchy (X-MS-RP headers, key coverage, folder-name case, FolderCreate Type 1).

* X-MS-RP / MS-ASProtocolCommands / MS-ASProtocolVersions go on a FolderSync that asks to
  start over (SyncKey 0) or that the server refuses (Status 9), NOT on every delta: the presence
  of X-MS-RP tells a client to discard its local data ([MS-ASHTTP] 2.2.2.1.2.9, 3.1.5.1, 3.2.5.1).
* FolderCreate / FolderUpdate / FolderDelete mint a key that covers only what the phone has
  seen, so a folder another client made meanwhile still reaches it on the next FolderSync.
* The sibling-name rule is case-insensitive, like EWS's (``store.child_folder_named``).
* FolderCreate Type 1 (the generic user-created folder) is accepted ([MS-ASCMD] 2.2.3.186.2).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.query import EasQuery, build_base64_query
from pyexchangeserver.eas.transport import EAS_PATH, build_eas_app
from pyexchangeserver.eas.wbxml import Element, decode, encode
from pyexchangeserver.store import (
    Folder,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_folder,
    create_session_factory,
    create_user,
    delete_folder,
    init_schema,
    move_folder,
    roll_sync_epoch,
    session_scope,
    update_folder,
)

Fixture = tuple[sessionmaker[Session], TestClient]
TRIO = ("X-MS-RP", "MS-ASProtocolCommands", "MS-ASProtocolVersions")


@pytest_asyncio.fixture
async def eas(tmp_path: Path) -> AsyncIterator[Fixture]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'eas.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw", display_name="Alice")
    client = TestClient(TestServer(build_eas_app(factory)))
    await client.start_server()
    try:
        yield factory, client
    finally:
        await client.close()


def _phone(client: TestClient) -> EasClient:
    return EasClient(client, username="alice@example.com", password="pw")


def _text(element: Element, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _changes(response: Element, kind: str) -> list[Element]:
    changes = response.find("Changes")
    assert changes is not None
    return [c for c in changes.children if c.tag == kind]


def _names(response: Element, kind: str) -> list[str]:
    return [_text(c, "DisplayName") for c in _changes(response, kind)]


async def _raw(
    client: TestClient,
    command: str,
    request: Element,
    *,
    device_id: str = "RawDev",
    plain: bool = False,
):
    """A raw POST (the response HEADERS are the point), base64 or plain-text query form."""
    token = base64.b64encode(b"alice@example.com:pw").decode("ascii")
    if plain:
        url = f"{EAS_PATH}?Cmd={command}&User=alice&DeviceId={device_id}&DeviceType=Test"
    else:
        query = EasQuery(
            command=command, device_id=device_id, device_type="Test", protocol_version="16.1"
        )
        url = f"{EAS_PATH}?{quote(build_base64_query(query), safe='')}"
    return await client.post(
        url,
        data=encode(request),
        headers={
            "Authorization": f"Basic {token}",
            "Content-Type": "application/vnd.ms-sync.wbxml",
        },
    )


async def _raw_folder_sync(client: TestClient, sync_key: str, **kwargs):
    request = Element("FolderHierarchy", "FolderSync")
    request.add(Element("FolderHierarchy", "SyncKey", text=sync_key))
    return await _raw(client, "FolderSync", request, **kwargs)


def _mac_creates(factory: sessionmaker[Session], name: str) -> int:
    """Another client (the Mac, over EWS) creates a top-level folder in its own transaction."""
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        root = session.scalar(
            select(Folder.fid).where(Folder.special_role == SpecialFolder.ROOT.value)
        )
        assert root is not None
        folder = create_folder(session, mailbox_id=mailbox.id, parent_fid=root, display_name=name)
        return folder.fid


# --------------------------------------------------------------------------- #
# When the X-MS-RP trio is sent
# --------------------------------------------------------------------------- #


async def test_priming_folder_sync_carries_the_x_ms_rp_trio(eas: Fixture) -> None:
    _factory, client = eas
    response = await _raw_folder_sync(client, "0")
    assert response.status == 200
    for name in TRIO:
        assert name in response.headers, f"missing {name}"
    assert "16.1" in response.headers["X-MS-RP"]
    assert "FolderSync" in response.headers["MS-ASProtocolCommands"]


async def test_plain_query_priming_folder_sync_carries_the_trio_too(eas: Fixture) -> None:
    _factory, client = eas
    response = await _raw_folder_sync(client, "0", plain=True)
    assert response.status == 200
    for name in TRIO:
        assert name in response.headers


async def test_a_delta_folder_sync_carries_none_of_the_trio(eas: Fixture) -> None:
    """The headers tell a client to throw everything away: a routine delta must not send them,
    whether it carries a change or is quiet."""
    factory, client = eas
    primed = await _raw_folder_sync(client, "0")
    key = _text(decode(await primed.read()), "SyncKey")

    await asyncio.to_thread(_mac_creates, factory, "Added by the Mac")
    delta = await _raw_folder_sync(client, key)
    assert delta.status == 200
    decoded = decode(await delta.read())
    assert _names(decoded, "Add") == ["Added by the Mac"]  # a real change ...
    for name in TRIO:
        assert name not in delta.headers, f"unexpected {name}"  # ... and still no headers

    quiet = await _raw_folder_sync(client, _text(decoded, "SyncKey"))
    assert quiet.status == 200
    for name in TRIO:
        assert name not in quiet.headers


async def test_a_refused_sync_key_carries_the_trio(eas: Fixture) -> None:
    """Status 9 means "start over": the server does require a reinitialization then."""
    _factory, client = eas
    garbage = await _raw_folder_sync(client, "not-a-key")
    assert _text(decode(await garbage.read()), "Status") == "9"
    for name in TRIO:
        assert name in garbage.headers, f"missing {name}"


async def test_a_key_from_before_a_sync_epoch_roll_carries_the_trio(eas: Fixture) -> None:
    factory, client = eas
    first = await _raw_folder_sync(client, "0")
    key = _text(decode(await first.read()), "SyncKey")
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        roll_sync_epoch(session, mailbox)
    stale = await _raw_folder_sync(client, key)
    assert _text(decode(await stale.read()), "Status") == "9"
    for name in TRIO:
        assert name in stale.headers


async def test_folder_commands_carry_none_of_the_trio(eas: Fixture) -> None:
    _factory, client = eas
    primed = await _raw_folder_sync(client, "0")
    key = _text(decode(await primed.read()), "SyncKey")
    request = Element("FolderHierarchy", "FolderCreate")
    request.add(Element("FolderHierarchy", "SyncKey", text=key))
    request.add(Element("FolderHierarchy", "ParentId", text="0"))
    request.add(Element("FolderHierarchy", "DisplayName", text="Made by the phone"))
    request.add(Element("FolderHierarchy", "Type", text="12"))
    response = await _raw(client, "FolderCreate", request)
    assert _text(decode(await response.read()), "Status") == "1"
    for name in TRIO:
        assert name not in response.headers


# --------------------------------------------------------------------------- #
# The key a folder operation mints covers only what this phone has seen
# --------------------------------------------------------------------------- #


async def test_folder_create_does_not_skip_a_folder_another_client_made(eas: Fixture) -> None:
    factory, client = eas
    phone = _phone(client)
    k0 = _text(await phone.folder_sync("0"), "SyncKey")

    await asyncio.to_thread(_mac_creates, factory, "FromMac")  # after the phone's last sync
    created = await phone.folder_create(k0, "FromPhone")
    assert _text(created, "Status") == "1"

    after = await phone.folder_sync(_text(created, "SyncKey"))
    assert "FromMac" in _names(after, "Add")  # the Mac's folder is delivered, not skipped
    # The phone's own folder may be echoed (harmless: same ServerId it was just given).
    echoed = [c for c in _changes(after, "Add") if _text(c, "DisplayName") == "FromPhone"]
    assert all(_text(c, "ServerId") == _text(created, "ServerId") for c in echoed)


async def test_folder_create_with_nothing_unseen_does_not_echo_itself(eas: Fixture) -> None:
    _factory, client = eas
    phone = _phone(client)
    k0 = _text(await phone.folder_sync("0"), "SyncKey")
    created = await phone.folder_create(k0, "Only Mine")
    after = await phone.folder_sync(_text(created, "SyncKey"))
    changes = after.find("Changes")
    assert changes is not None and _text(changes, "Count") == "0"


async def test_folder_update_does_not_skip_another_clients_rename(eas: Fixture) -> None:
    factory, client = eas
    phone = _phone(client)
    k0 = _text(await phone.folder_sync("0"), "SyncKey")
    alpha = await phone.folder_create(k0, "Alpha")
    beta = await phone.folder_create(_text(alpha, "SyncKey"), "Beta")
    # The phone has seen both (FolderSync echoes nothing new once it catches up).
    caught_up = await phone.folder_sync(_text(beta, "SyncKey"))
    k1 = _text(caught_up, "SyncKey")

    def mac_renames_alpha() -> None:
        with session_scope(factory) as session:
            folder = session.scalar(
                select(Folder).where(Folder.fid == int(_text(alpha, "ServerId")))
            )
            assert folder is not None
            update_folder(session, folder, display_name="Alpha (renamed on the Mac)")

    await asyncio.to_thread(mac_renames_alpha)
    updated = await phone.folder_update(k1, _text(beta, "ServerId"), "Beta (phone)")
    assert _text(updated, "Status") == "1"

    after = await phone.folder_sync(_text(updated, "SyncKey"))
    assert "Alpha (renamed on the Mac)" in _names(after, "Update")


async def test_folder_delete_does_not_skip_another_clients_delete(eas: Fixture) -> None:
    factory, client = eas
    phone = _phone(client)
    first = await phone.folder_sync("0")
    k0 = _text(first, "SyncKey")
    made = await phone.folder_create(k0, "Doomed by the Mac")
    mac_target = _text(made, "ServerId")
    other = await phone.folder_create(_text(made, "SyncKey"), "Doomed by the phone")
    k1 = _text(other, "SyncKey")
    phone_target = _text(other, "ServerId")

    def mac_deletes() -> None:
        with session_scope(factory) as session:
            folder = session.scalar(select(Folder).where(Folder.fid == int(mac_target)))
            assert folder is not None
            delete_folder(session, folder)

    await asyncio.to_thread(mac_deletes)
    deleted = await phone.folder_delete(k1, phone_target)
    assert _text(deleted, "Status") == "1"

    after = await phone.folder_sync(_text(deleted, "SyncKey"))
    removed = {_text(d, "ServerId") for d in _changes(after, "Delete")}
    assert mac_target in removed  # the Mac's delete reaches the phone


async def test_a_second_unseen_change_is_not_lost_either(eas: Fixture) -> None:
    """Two operations in a row with another client's change in between each."""
    factory, client = eas
    phone = _phone(client)
    k0 = _text(await phone.folder_sync("0"), "SyncKey")
    await asyncio.to_thread(_mac_creates, factory, "Mac one")
    first = await phone.folder_create(k0, "Phone one")
    await asyncio.to_thread(_mac_creates, factory, "Mac two")
    second = await phone.folder_create(_text(first, "SyncKey"), "Phone two")
    after = await phone.folder_sync(_text(second, "SyncKey"))
    assert {"Mac one", "Mac two"} <= set(_names(after, "Add"))


# --------------------------------------------------------------------------- #
# Sibling names are compared ignoring case (EWS does; Exchange does)
# --------------------------------------------------------------------------- #


async def test_folder_create_rejects_a_name_differing_only_in_case(eas: Fixture) -> None:
    _factory, client = eas
    phone = _phone(client)
    k0 = _text(await phone.folder_sync("0"), "SyncKey")
    made = await phone.folder_create(k0, "Receipts")
    assert _text(made, "Status") == "1"
    clash = await phone.folder_create(_text(made, "SyncKey"), "rEcEiPtS")
    assert _text(clash, "Status") == "2"  # folder already exists
    assert clash.find("SyncKey") is None and clash.find("ServerId") is None
    # ... and a default folder counts too: "inbox" is the Inbox.
    assert _text(await phone.folder_create(_text(made, "SyncKey"), "inbox"), "Status") == "2"


async def test_folder_update_rejects_a_rename_that_collides_in_a_different_case(
    eas: Fixture,
) -> None:
    _factory, client = eas
    phone = _phone(client)
    k0 = _text(await phone.folder_sync("0"), "SyncKey")
    first = await phone.folder_create(k0, "Alpha")
    second = await phone.folder_create(_text(first, "SyncKey"), "Beta")
    clash = await phone.folder_update(_text(second, "SyncKey"), _text(second, "ServerId"), "ALPHA")
    assert _text(clash, "Status") == "2"


async def test_folder_update_may_change_only_the_case_of_its_own_name(eas: Fixture) -> None:
    _factory, client = eas
    phone = _phone(client)
    k0 = _text(await phone.folder_sync("0"), "SyncKey")
    made = await phone.folder_create(k0, "projects")
    renamed = await phone.folder_update(_text(made, "SyncKey"), _text(made, "ServerId"), "Projects")
    assert _text(renamed, "Status") == "1"  # a folder is not its own sibling


# --------------------------------------------------------------------------- #
# FolderCreate Type 1
# --------------------------------------------------------------------------- #


async def test_folder_create_accepts_the_generic_user_folder_type(eas: Fixture) -> None:
    _factory, client = eas
    phone = _phone(client)
    k0 = _text(await phone.folder_sync("0"), "SyncKey")
    made = await phone.folder_create(k0, "Generic", folder_type="1")
    assert _text(made, "Status") == "1"
    assert _text(made, "ServerId")
    after = await phone.folder_sync(_text(made, "SyncKey"))
    assert after.find("Status") is not None and _text(after, "Status") == "1"
    # A default-folder Type is still refused.
    refused = await phone.folder_create(_text(made, "SyncKey"), "Not an Inbox", folder_type="2")
    assert _text(refused, "Status") == "10"


def _moves(factory: sessionmaker[Session], name: str, *, to_role: SpecialFolder) -> None:
    """The Mac (EWS MoveFolder) moves the folder called ``name`` under the ``to_role`` folder."""
    with session_scope(factory) as session:
        folder = session.scalar(select(Folder).where(Folder.display_name == name))
        parent = session.scalar(select(Folder).where(Folder.special_role == to_role.value))
        assert folder is not None and parent is not None
        move_folder(session, folder, parent.fid)


def _server_ids(response: Element, kind: str) -> list[str]:
    return sorted(_text(c, "ServerId") for c in _changes(response, kind))


async def test_a_subtree_moved_out_of_the_ipm_subtree_and_back_is_a_delete_then_an_add(
    eas: Fixture,
) -> None:
    """The device sees the IPM subtree only. A subtree the Mac moves to the mailbox root leaves
    it: a Delete for the folder AND each folder beneath it (a move reparents only the top one).
    Moved back, every folder of it is new to a device that was told it was gone: an Add each."""
    factory, client = eas
    parent_fid = await asyncio.to_thread(_mac_creates, factory, "Parent")
    child_fid = await asyncio.to_thread(_mac_child, factory, parent_fid, "Child")
    primed = decode(await (await _raw_folder_sync(client, "0")).read())
    assert {"Parent", "Child"} <= set(_names(primed, "Add"))
    both = sorted([str(parent_fid), str(child_fid)])

    await asyncio.to_thread(_moves, factory, "Parent", to_role=SpecialFolder.MAILBOX_ROOT)
    out = decode(await (await _raw_folder_sync(client, _text(primed, "SyncKey"))).read())
    assert _server_ids(out, "Delete") == both
    assert not _changes(out, "Add") and not _changes(out, "Update")
    quiet = decode(await (await _raw_folder_sync(client, _text(out, "SyncKey"))).read())
    nothing = quiet.find("Changes")
    assert nothing is not None and _text(nothing, "Count") == "0"

    await asyncio.to_thread(_moves, factory, "Parent", to_role=SpecialFolder.ROOT)
    back = decode(await (await _raw_folder_sync(client, _text(quiet, "SyncKey"))).read())
    assert sorted(_names(back, "Add")) == ["Child", "Parent"]
    assert not _changes(back, "Delete") and not _changes(back, "Update")


def _mac_child(factory: sessionmaker[Session], parent_fid: int, name: str) -> int:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox))
        assert mailbox is not None
        return create_folder(
            session, mailbox_id=mailbox.id, parent_fid=parent_fid, display_name=name
        ).fid


async def test_a_rename_of_a_folder_in_the_ipm_subtree_stays_an_update(eas: Fixture) -> None:
    """Only a move across the IPM boundary makes folders new: an ordinary move or rename of a
    folder the device holds is still an Update."""
    factory, client = eas
    fid = await asyncio.to_thread(_mac_creates, factory, "Plain")
    primed = decode(await (await _raw_folder_sync(client, "0")).read())
    with session_scope(factory) as session:
        folder = session.scalar(select(Folder).where(Folder.fid == fid))
        assert folder is not None
        update_folder(session, folder, display_name="Renamed")

    delta = decode(await (await _raw_folder_sync(client, _text(primed, "SyncKey"))).read())
    assert _names(delta, "Update") == ["Renamed"] and not _changes(delta, "Add")
