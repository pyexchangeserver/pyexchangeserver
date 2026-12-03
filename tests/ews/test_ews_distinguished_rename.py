"""A distinguished folder CAN be renamed over EWS; only its class is fixed.

UpdateFolder used to refuse a rename of any special-role folder. Device evidence
says that is wrong for this server: macOS 27 Reminders (ExchangeSync) syncs the name of its default
list by sending ``UpdateFolder`` / ``SetFolderField folder:DisplayName`` on the DISTINGUISHED Tasks
folder, and a refusal makes the client fail loudly. [MS-OXWSCDATA] ResponseCodeType has
ErrorMoveDistinguishedFolder and ErrorDeleteDistinguishedFolder but no rename-refusal code, and
Exchange identifies a default folder by role / entry id, never by name -- as every path here does
(delivery, EAS FolderSync's Type, the startup upgrade, the folder audit). Moving and
deleting one stay refused (``tests/ews/test_ews_folders.py``); a re-class stays
ErrorAccessDenied.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin.cli import main as admin_main
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    DistinguishedFolderError,
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    User,
    audit_folder_sets,
    create_db_engine,
    create_session_factory,
    create_user,
    folder_set_problems,
    init_schema,
    session_scope,
    update_folder,
    upgrade_mailboxes,
)
from pyexchangeserver.store.service import ensure_standard_folder, folder_by_role

ALICE = "alice@example.com"


@dataclass(slots=True)
class Env:
    factory: sessionmaker[Session]
    ews: TestClient
    eas: TestClient

    def client(self) -> EwsClient:
        return EwsClient(self.ews, username=ALICE, password="pw")


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'rename.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
    ews = TestClient(TestServer(build_ews_app(factory)))
    eas = TestClient(TestServer(build_eas_app(factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield Env(factory, ews, eas)
    finally:
        await eas.close()
        await ews.close()
        engine.dispose()


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _mailbox_id(env: Env) -> int:
    with session_scope(env.factory) as session:
        mailbox_id = session.scalar(
            select(Mailbox.id)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(User.primary_address == ALICE)
        )
        assert mailbox_id is not None
        return mailbox_id


def _row(env: Env, role: SpecialFolder) -> tuple[int, int | None, str, str, int]:
    """``(fid, parent_fid, display_name, folder_class, change_number)`` of the ``role`` folder."""
    with session_scope(env.factory) as session:
        folder = folder_by_role(session, _mailbox_id(env), role)
        assert folder is not None
        return (
            folder.fid,
            folder.parent_fid,
            folder.display_name,
            folder.folder_class,
            folder.change_number,
        )


async def _folder(env: Env, name: str) -> Element:
    """The one folder GetFolder (Default shape) answers for a distinguished name."""
    (message,) = await env.client().get_folder(name)
    assert _code(message) == "NoError", (name, _code(message))
    folder = message.find(f"{_m('Folders')}/*")
    assert folder is not None
    return folder


def _id(folder: Element) -> str:
    identifier = folder.find(_t("FolderId"))
    assert identifier is not None and identifier.get("Id")
    return identifier.get("Id") or ""


async def _rename(env: Env, name: str, new_name: str) -> Element:
    """UpdateFolder SetFolderField folder:DisplayName on the distinguished folder ``name`` -- the
    exact request macOS Reminders sends for its default list."""
    folder_id = _id(await _folder(env, name))
    (message,) = await env.client().update_folder(folder_id, display_name=new_name)
    return message


def _summary(message: Element) -> list[tuple[str, str]]:
    """(Create/Update/Delete, DisplayName -- or FolderId for a Delete) of a hierarchy sync."""
    assert _code(message) == "NoError", _code(message)
    changes = message.find(_m("Changes"))
    assert changes is not None
    result = []
    for change in changes:
        kind = change.tag.rsplit("}", 1)[1]
        if kind == "Delete":
            folder_id = change.find(_t("FolderId"))
            assert folder_id is not None
            result.append((kind, folder_id.get("Id") or ""))
        else:
            result.append((kind, change[0].findtext(_t("DisplayName")) or ""))
    return result


def _mail(subject: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "ext@example.net"
    msg["To"] = ALICE
    msg["Subject"] = subject
    msg.set_content("hello")
    return msg.as_bytes()


def _count(env: Env, *conditions: ColumnElement[bool]) -> int:
    with session_scope(env.factory) as session:
        return session.scalar(select(func.count()).select_from(Folder).where(*conditions)) or 0


# --------------------------------------------------------------------------------------------- #
# What Reminders does: rename the distinguished Tasks folder
# --------------------------------------------------------------------------------------------- #


async def test_tasks_renamed_by_reminders_is_accepted_and_still_the_distinguished_tasks(
    env: Env,
) -> None:
    client = env.client()
    (first,) = await client.sync_folder_hierarchy()
    before = _summary(first)
    assert ("Create", "Tasks") in before
    state = first.findtext(_m("SyncState"))
    assert state
    tasks_before = _row(env, SpecialFolder.TASKS)

    message = await _rename(env, "tasks", "My Reminders")
    assert (message.get("ResponseClass"), _code(message)) == ("Success", "NoError")

    # GetFolder by id and by the distinguished name: the new name, the same folder, the same class.
    tasks = await _folder(env, "tasks")
    assert tasks.findtext(_t("DisplayName")) == "My Reminders"
    assert tasks.tag == _t("TasksFolder")
    assert tasks.findtext(_t("FolderClass")) == "IPF.Task"
    (by_id,) = await client.get_folder(_id(tasks), shape="IdOnly")  # the opaque id still works
    assert _code(by_id) == "NoError"
    fid, parent_fid, name, folder_class, change_number = _row(env, SpecialFolder.TASKS)
    assert (fid, parent_fid, folder_class) == (tasks_before[0], tasks_before[1], "IPF.Task")
    assert name == "My Reminders" and change_number > tasks_before[4]

    # The change reaches a client that already synced the hierarchy: one Update, nothing else.
    (second,) = await client.sync_folder_hierarchy(state)
    assert _summary(second) == [("Update", "My Reminders")]

    # Renaming it again (the user renames the list once more) and back works the same way.
    again = await _rename(env, "tasks", "Tasks")
    assert _code(again) == "NoError"
    assert (await _folder(env, "tasks")).findtext(_t("DisplayName")) == "Tasks"


async def test_saying_the_name_it_already_has_is_no_error(env: Env) -> None:
    """The capture: Reminders sends the UNCHANGED name "Tasks" (four times on the test mailbox)."""
    message = await _rename(env, "tasks", "Tasks")
    assert (message.get("ResponseClass"), _code(message)) == ("Success", "NoError")
    assert _row(env, SpecialFolder.TASKS)[2] == "Tasks"


@pytest.mark.parametrize(
    ("role", "name", "new_name"),
    [
        (SpecialFolder.INBOX, "inbox", "Mail"),
        (SpecialFolder.DRAFTS, "drafts", "Work In Progress"),
        (SpecialFolder.SENT, "sentitems", "Sent Mail"),
        (SpecialFolder.DELETED, "deleteditems", "Bin"),
        (SpecialFolder.CALENDAR, "calendar", "Home"),
        (SpecialFolder.CONTACTS, "contacts", "People"),
        (SpecialFolder.NOTES, "notes", "Memos"),
        (SpecialFolder.JOURNAL, "journal", "Diary"),
        (SpecialFolder.CONFLICTS, "conflicts", "Clashes"),  # a provisioned standard folder
        (SpecialFolder.ROOT, "msgfolderroot", "Mailbox"),  # the IPM subtree root
    ],
)
async def test_any_distinguished_folder_renames_and_keeps_its_role(
    env: Env, role: SpecialFolder, name: str, new_name: str
) -> None:
    before = _row(env, role)
    message = await _rename(env, name, new_name)
    assert (message.get("ResponseClass"), _code(message)) == ("Success", "NoError")
    after = _row(env, role)
    assert (after[0], after[1], after[3]) == (before[0], before[1], before[3])
    assert after[2] == new_name
    assert (await _folder(env, name)).findtext(_t("DisplayName")) == new_name


# --------------------------------------------------------------------------------------------- #
# The same rules as any folder
# --------------------------------------------------------------------------------------------- #


async def test_renaming_a_distinguished_folder_onto_a_sibling_is_folder_exists(env: Env) -> None:
    sent_before = _row(env, SpecialFolder.SENT)
    inbox_before = _row(env, SpecialFolder.INBOX)
    for taken in ("Sent Items", "sent items", "  SENT ITEMS  ", "Drafts"):
        message = await _rename(env, "inbox", taken)
        assert (message.get("ResponseClass"), _code(message)) == ("Error", "ErrorFolderExists")
    assert _row(env, SpecialFolder.INBOX) == inbox_before  # nothing written
    assert _row(env, SpecialFolder.SENT) == sent_before
    # A user folder next to it counts as a sibling too.
    (made,) = await env.client().create_folder("msgfolderroot", "Projects")
    assert _code(made) == "NoError"
    clash = await _rename(env, "tasks", "projects")
    assert _code(clash) == "ErrorFolderExists"
    # ... but a case-only rename of the folder itself is no clash; nor is a name free elsewhere.
    assert _code(await _rename(env, "inbox", "INBOX")) == "NoError"
    assert _row(env, SpecialFolder.INBOX)[2] == "INBOX"
    assert _code(await _rename(env, "inbox", "Calendar")) == "ErrorFolderExists"  # a sibling
    assert _code(await _rename(env, "inbox", "Mail")) == "NoError"  # a free name


@pytest.mark.parametrize("name", ["", "   "])
async def test_renaming_a_distinguished_folder_to_an_empty_name_is_invalid_argument(
    env: Env, name: str
) -> None:
    before = _row(env, SpecialFolder.TASKS)
    message = await _rename(env, "tasks", name)
    assert (message.get("ResponseClass"), _code(message)) == ("Error", "ErrorInvalidArgument")
    assert _row(env, SpecialFolder.TASKS) == before


async def test_reclassing_a_distinguished_folder_is_still_access_denied(env: Env) -> None:
    folder_id = _id(await _folder(env, "calendar"))
    before = _row(env, SpecialFolder.CALENDAR)
    response = await env.client().call(
        '<m:UpdateFolder ConflictResolution="AlwaysOverwrite"><m:FolderChanges><t:FolderChange>'
        f'<t:FolderId Id="{folder_id}"/><t:Updates><t:SetFolderField>'
        '<t:FieldURI FieldURI="folder:FolderClass"/>'
        "<t:Folder><t:FolderClass>IPF.Note</t:FolderClass></t:Folder>"
        "</t:SetFolderField></t:Updates></t:FolderChange></m:FolderChanges></m:UpdateFolder>"
    )
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('UpdateFolderResponseMessage')}")
    assert (message.get("ResponseClass"), _code(message)) == ("Error", "ErrorAccessDenied")
    assert _row(env, SpecialFolder.CALENDAR) == before
    # Saying the class it already has is no change, hence no error.
    same = await env.client().call(
        '<m:UpdateFolder ConflictResolution="AlwaysOverwrite"><m:FolderChanges><t:FolderChange>'
        f'<t:FolderId Id="{folder_id}"/><t:Updates><t:SetFolderField>'
        '<t:FieldURI FieldURI="folder:FolderClass"/>'
        "<t:Folder><t:FolderClass>IPF.Appointment</t:FolderClass></t:Folder>"
        "</t:SetFolderField></t:Updates></t:FolderChange></m:FolderChanges></m:UpdateFolder>"
    )
    (same_message,) = same.findall(f"{_m('ResponseMessages')}/{_m('UpdateFolderResponseMessage')}")
    assert _code(same_message) == "NoError"


def test_the_store_refuses_a_reclass_but_allows_a_rename(env: Env) -> None:
    with session_scope(env.factory) as session:
        tasks = folder_by_role(session, _mailbox_id(env), SpecialFolder.TASKS)
        assert tasks is not None
        with pytest.raises(DistinguishedFolderError):
            update_folder(session, tasks, folder_class="IPF.Note")
        assert tasks.folder_class == "IPF.Task"
        update_folder(session, tasks, display_name="My Reminders")
        assert (tasks.display_name, tasks.special_role) == ("My Reminders", "tasks")
        update_folder(session, tasks, folder_class="IPF.Task")  # unchanged: fine


async def test_move_and_delete_of_a_renamed_distinguished_folder_stay_refused(env: Env) -> None:
    """The dangerous half is untouched: a rename does not make a default folder movable."""
    client = env.client()
    assert _code(await _rename(env, "inbox", "Mail")) == "NoError"
    (made,) = await client.create_folder("msgfolderroot", "Archive2")
    made_id = made.find(f".//{_t('FolderId')}")
    assert made_id is not None and made_id.get("Id")
    (moved,) = await client.move_folder("inbox", to_folder=made_id.get("Id") or "")
    assert _code(moved) == "ErrorMoveDistinguishedFolder"
    (deleted,) = await client.delete_folder("inbox")
    assert _code(deleted) == "ErrorDeleteDistinguishedFolder"


# --------------------------------------------------------------------------------------------- #
# Nothing looks a default folder up by name: a rename damages nothing
# --------------------------------------------------------------------------------------------- #


async def test_the_folder_audit_and_the_startup_upgrade_see_a_renamed_mailbox_as_healthy(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    renames = {
        "inbox": "Mail",
        "drafts": "Scribbles",
        "sentitems": "Out",
        "deleteditems": "Bin",
        "junkemail": "Spam",
        "calendar": "Home",
        "contacts": "People",
        "tasks": "My Reminders",
        "notes": "Memos",
        "journal": "Diary",
        "msgfolderroot": "Everything",
        "root": "Container",
    }
    for name, new_name in renames.items():
        assert _code(await _rename(env, name, new_name)) == "NoError", name
    # The three on-demand/provisioned standard folders: create, then rename.
    await env.client().get_folder("conversationhistory", shape="IdOnly")
    assert _code(await _rename(env, "conversationhistory", "Chats")) == "NoError"

    with session_scope(env.factory) as session:
        assert folder_set_problems(session, _mailbox_id(env)) == []
    assert audit_folder_sets(env.factory) == {}
    # The startup upgrade finds every role it needs by role: nothing is recreated or changed.
    folders_before = _count(env, Folder.mailbox_id == _mailbox_id(env))
    assert upgrade_mailboxes(env.factory) == 0
    assert _count(env, Folder.mailbox_id == _mailbox_id(env)) == folders_before
    assert _count(env, Folder.special_role == SpecialFolder.JOURNAL.value) == 1
    assert _count(env, Folder.special_role == SpecialFolder.ROOT.value) == 1
    assert _count(env, Folder.special_role == SpecialFolder.MAILBOX_ROOT.value) == 1
    # ... and neither does the on-demand creation: a renamed Conversation History is THE one.
    with session_scope(env.factory) as session:
        again = ensure_standard_folder(
            session, _mailbox_id(env), SpecialFolder.CONVERSATION_HISTORY
        )
        assert again is not None and again.display_name == "Chats"
    assert _count(env, Folder.special_role == SpecialFolder.CONVERSATION_HISTORY.value) == 1
    (still,) = await env.client().get_folder("conversationhistory", shape="IdOnly")
    assert _code(still) == "NoError"
    assert _count(env, Folder.special_role == SpecialFolder.CONVERSATION_HISTORY.value) == 1

    # pyexchange-admin check-folders: every mailbox has its default folders.
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(env.factory.kw["bind"].url))
    assert admin_main(["check-folders"]) == 0
    assert "every mailbox has its default folders" in capsys.readouterr().out


async def test_mail_delivered_after_the_inbox_is_renamed_still_lands_in_it(env: Env) -> None:
    assert _code(await _rename(env, "inbox", "Mail")) == "NoError"
    with session_scope(env.factory) as session:
        mailbox = session.get(Mailbox, _mailbox_id(env))
        assert mailbox is not None
        item = deliver(session, mailbox, _mail("after the rename"))
        inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None and inbox.display_name == "Mail"
        assert item.folder_id == inbox.id
        assert (
            session.scalar(select(func.count()).select_from(Item).where(Item.folder_id == inbox.id))
            == 1
        )
        # Nothing grew a second "Inbox" to receive it.
        assert (
            session.scalar(
                select(func.count()).select_from(Folder).where(Folder.display_name == "Inbox")
            )
            == 0
        )


async def test_eas_sees_the_new_name_with_the_same_type_and_still_refuses_to_rename(
    env: Env,
) -> None:
    """EAS is unchanged: FolderSync carries the (renamed) default folder under its Type, and
    FolderUpdate on a special folder stays Status 2 ([MS-ASCMD] 2.2.3.162.5)."""
    eas = EasClient(env.eas, username=ALICE, password="pw", device_id="iPhone1")
    primed = await eas.folder_sync("0")
    key_el = primed.find("SyncKey")
    assert key_el is not None and key_el.text
    key = key_el.text
    assert _code(await _rename(env, "tasks", "My Reminders")) == "NoError"
    update = await eas.folder_sync(key)
    changes = update.find("Changes")
    assert changes is not None
    updates = [c for c in changes.children if c.tag == "Update"]
    assert len(updates) == 1
    fields = {child.tag: child.text or "" for child in updates[0].children}
    assert (fields["DisplayName"], fields["Type"]) == ("My Reminders", "7")
    key2_el = update.find("SyncKey")
    assert key2_el is not None and key2_el.text
    key2 = key2_el.text
    tasks_fid = _row(env, SpecialFolder.TASKS)[0]
    response = await eas.folder_update(key2, str(tasks_fid), "Renamed Again", parent_id="0")
    status = response.find("Status")
    assert status is not None and status.text == "2"
    assert _row(env, SpecialFolder.TASKS)[2] == "My Reminders"
