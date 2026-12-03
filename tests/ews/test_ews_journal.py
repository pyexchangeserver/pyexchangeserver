"""The Journal folder (m2-01; provisioned since m3c-01).

Real Exchange has a Journal folder (IPF.Journal) in every mailbox ([MS-OXOSFLD] 3.1.1.1) and
macOS 27 Mail (``AppleExchangeWebServices/844 Mail/3901.100.1.1.12``) asks for it, in the same
batch GetFolder as the standard mail folders, every time it adds an account. This server had no
Journal, so ``journal`` answered ErrorFolderNotFound and Mail crash-looped on launch.

m2-01 created it on demand, the first time its owner resolved ``DistinguishedFolderId``
"journal" over EWS. m3c-01 provisions it with every new mailbox instead (and gives an older one
its Journal at startup, recognising an on-demand row by role; see test_ews_standard_folders.py),
after the roots and the original defaults so no EAS-visible id moves. It is still never
visible to ActiveSync, and looking at someone else's mailbox never writes there. This
file was ``test_ews_journal_on_demand.py``; each test below keeps its question and answers it for
a Journal that is always there.
"""

from __future__ import annotations

import base64
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from defusedxml import ElementTree as SafeET
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.folders import DISTINGUISHED_ROLE_BY_NAME, folder_for_distinguished_name
from pyexchangeserver.ews.soap import NS_M, NS_T, build_request_envelope
from pyexchangeserver.ews.transport import EWS_PATH, build_ews_app
from pyexchangeserver.store import (
    DEFAULT_FOLDERS,
    Folder,
    Mailbox,
    SpecialFolder,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
    set_delegate,
    sync_hierarchy,
)
from pyexchangeserver.store.special_folders import PROVISIONED_FOLDERS

FIXTURE = Path(__file__).parents[1] / "fixtures" / "mail844-getfolder-batch.req.xml"
MAIL_844_UA = "AppleExchangeWebServices/844_Mail/3901.100.1.1.12"

#: The DistinguishedFolderIds in the recorded batch, in the order Mail 844 sent them.
MAIL_844_NAMES = (
    "msgfolderroot",
    "inbox",
    "drafts",
    "sentitems",
    "deleteditems",
    "junkemail",
    "outbox",
    "notes",
    "tasks",
    "journal",
)


@dataclass(slots=True)
class Env:
    factory: sessionmaker[Session]
    ews: TestClient
    eas: TestClient


@pytest_asyncio.fixture
async def env(tmp_path: Path) -> AsyncIterator[Env]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'journal.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        create_user(session, "alice@example.com", "pw")  # the account that asks
        create_user(session, "ctrl@example.com", "pw")  # a control that never asks
        boss = create_user(session, "boss@example.com", "pw")
        asst = create_user(session, "asst@example.com", "pw")
        carol = create_user(session, "carol@example.com", "pw")
        create_user(session, "dave@example.com", "pw")  # no relationship to anyone
        session.flush()
        assert boss.mailbox is not None
        set_delegate(session, boss.mailbox, asst, can_impersonate=True)  # asst may act as boss
        set_delegate(session, boss.mailbox, carol, can_impersonate=False)  # carol is a delegate
    ews = TestClient(TestServer(build_ews_app(factory)))
    eas = TestClient(TestServer(build_eas_app(factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield Env(factory, ews, eas)
    finally:
        await eas.close()
        await ews.close()


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _ews(env: Env, user: str = "alice") -> EwsClient:
    return EwsClient(env.ews, username=f"{user}@example.com", password="pw")


def _eas(env: Env, user: str = "alice") -> EasClient:
    return EasClient(env.eas, username=f"{user}@example.com", password="pw")


def _code(message: Element) -> str:
    return message.findtext(_m("ResponseCode")) or ""


def _only_folder(message: Element) -> Element:
    folders = message.find(_m("Folders"))
    assert folders is not None and len(folders) == 1
    return folders[0]


def _folder_id(folder: Element) -> str:
    identifier = folder.find(_t("FolderId"))
    assert identifier is not None and identifier.get("Id")
    return identifier.get("Id") or ""


def _changes(message: Element) -> list[Element]:
    changes = message.find(_m("Changes"))
    assert changes is not None
    return list(changes)


def _mailbox(session: Session, address: str) -> Mailbox:
    mailbox = session.scalar(
        select(Mailbox).where(Mailbox.owner.has(primary_address=f"{address}@example.com"))
    )
    assert mailbox is not None
    return mailbox


def _journals(factory: sessionmaker[Session], address: str) -> list[Folder]:
    """The mailbox's rows with the journal role (detached copies are fine: only columns read)."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        rows = list(
            session.scalars(
                select(Folder).where(
                    Folder.mailbox_id == mailbox.id,
                    Folder.special_role == SpecialFolder.JOURNAL.value,
                )
            )
        )
        session.expunge_all()
        return rows


def _all_folders(factory: sessionmaker[Session], address: str) -> list[Folder]:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        rows = list(session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id)))
        session.expunge_all()
        return rows


async def _post_raw(
    client: TestClient, body: bytes, *, user: str = "alice", ua: str | None = None
) -> bytes:
    token = base64.b64encode(f"{user}@example.com:pw".encode()).decode("ascii")
    headers = {"Authorization": f"Basic {token}", "Content-Type": "text/xml; charset=utf-8"}
    if ua is not None:
        headers["User-Agent"] = ua
    response = await client.post(EWS_PATH, data=body, headers=headers)
    assert response.status == 200
    return await response.read()


async def _call(
    env: Env, body_xml: str, *, user: str = "alice", impersonate: str | None = None
) -> Element:
    """POST one operation as ``user`` (optionally impersonating) and return the response body's
    first child -- the same thing :meth:`EwsClient.call` returns, plus the impersonation header."""
    envelope = build_request_envelope(body_xml, impersonate=impersonate)
    payload = await _post_raw(env.ews, envelope.encode("utf-8"), user=user)
    root = SafeET.fromstring(payload)
    body = root.find("{http://schemas.xmlsoap.org/soap/envelope/}Body")
    assert body is not None and len(body) == 1
    return body[0]


def _get_folder_xml(ref_xml: str, shape: str = "IdOnly") -> str:
    return (
        "<m:GetFolder>"
        f"<m:FolderShape><t:BaseShape>{shape}</t:BaseShape></m:FolderShape>"
        f"<m:FolderIds>{ref_xml}</m:FolderIds></m:GetFolder>"
    )


def _eas_listing(response: WbxmlElement) -> list[tuple[str, str, str, str]]:
    """(ServerId, ParentId, DisplayName, Type) of every Add in a FolderSync response."""
    changes = response.find("Changes")
    assert changes is not None
    listing = []
    for add in changes.children:
        if add.tag != "Add":
            continue
        fields = {child.tag: child.text or "" for child in add.children}
        listing.append(
            (fields["ServerId"], fields["ParentId"], fields["DisplayName"], fields["Type"])
        )
    return sorted(listing)


# --------------------------------------------------------------------------------------------- #
# The recorded Mail 844 batch
# --------------------------------------------------------------------------------------------- #


async def test_mail_844_batch_get_folder_answers_all_ten_in_order(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    """The exact bytes Mail 844 sent: ten DistinguishedFolderIds, the tenth ``journal``."""
    caplog.set_level(logging.INFO, logger="pyexchangeserver.ews.folders")
    payload = await _post_raw(env.ews, FIXTURE.read_bytes(), ua=MAIL_844_UA)
    response = SafeET.fromstring(payload).find(
        f".//{_m('GetFolderResponse')}/{_m('ResponseMessages')}"
    )
    assert response is not None
    messages = list(response)
    assert [m.tag for m in messages] == [_m("GetFolderResponseMessage")] * len(MAIL_844_NAMES)
    assert [(m.get("ResponseClass"), _code(m)) for m in messages] == [("Success", "NoError")] * len(
        MAIL_844_NAMES
    )

    # In request order: each answer is the folder that name resolves to on its own.
    client = _ews(env)
    for name, message in zip(MAIL_844_NAMES, messages, strict=True):
        folder = _only_folder(message)
        (alone,) = await client.get_folder(name, shape="IdOnly")
        assert _folder_id(folder) == _folder_id(_only_folder(alone)), name
        assert [child.tag for child in folder] == [_t("FolderId")], name  # IdOnly

    # `journal` is a plain Folder whose Default and AllProperties shapes say what it is.
    for shape in ("Default", "AllProperties"):
        (full,) = await client.get_folder("journal", shape=shape)
        journal = _only_folder(full)
        assert journal.tag == _t("Folder")
        assert journal.findtext(_t("FolderClass")) == "IPF.Journal"
        assert journal.findtext(_t("DisplayName")) == "Journal"
        assert _folder_id(journal) == _folder_id(_only_folder(messages[-1]))

    assert not [r for r in caplog.records if "distinguished folder not found" in r.getMessage()]


async def test_the_journal_is_a_child_of_the_message_root(env: Env) -> None:
    client = _ews(env)
    (message,) = await client.get_folder("journal", shape="AllProperties")
    journal = _only_folder(message)
    (root,) = await client.get_folder("msgfolderroot", shape="IdOnly")
    parent = journal.find(_t("ParentFolderId"))
    assert parent is not None
    assert parent.get("Id") == _folder_id(_only_folder(root))
    (row,) = _journals(env.factory, "alice")
    assert (row.display_name, row.folder_class, row.special_role) == (
        "Journal",
        "IPF.Journal",
        "journal",
    )
    assert row.created_cn == row.change_number
    others = [f for f in _all_folders(env.factory, "alice") if f.fid != row.fid]
    defaults = {spec.role.value for spec in DEFAULT_FOLDERS} | {
        SpecialFolder.ROOT.value,
        SpecialFolder.MAILBOX_ROOT.value,
    }
    # Provisioned right after the roots and the original defaults: a change number of its own,
    # past every one of them (so none of their ids moved).
    assert row.change_number > max(f.change_number for f in others if f.special_role in defaults)
    assert row.change_number not in {f.change_number for f in others}
    root_row = next(f for f in others if f.special_role == SpecialFolder.ROOT.value)
    assert row.parent_fid == root_row.fid


async def test_the_name_is_case_insensitive_like_the_others(env: Env) -> None:
    (message,) = await _ews(env).get_folder("Journal", shape="IdOnly")
    assert _code(message) == "NoError"
    assert DISTINGUISHED_ROLE_BY_NAME["journal"] is SpecialFolder.JOURNAL


# --------------------------------------------------------------------------------------------- #
# Idempotent
# --------------------------------------------------------------------------------------------- #


async def test_repeated_lookups_return_the_same_single_folder(env: Env) -> None:
    client = _ews(env)
    ids = []
    for _ in range(3):
        (message,) = await client.get_folder("journal")
        ids.append(_folder_id(_only_folder(message)))
    # The same name twice in ONE batch, in two spellings, creates it once too.
    batch = await client.get_folder("journal", "JOURNAL", "inbox")
    ids += [_folder_id(_only_folder(m)) for m in batch[:2]]
    assert len(set(ids)) == 1
    (row,) = _journals(env.factory, "alice")  # exactly one row
    created_cn = row.created_cn

    (again,) = await client.get_folder("journal")
    assert _folder_id(_only_folder(again)) == ids[0]
    (row_after,) = _journals(env.factory, "alice")
    assert (row_after.fid, row_after.change_number) == (row.fid, created_cn)  # untouched


async def test_other_operations_resolve_it_the_same_way(env: Env) -> None:
    """Every operation reaches a DistinguishedFolderId through one resolver, so FindFolder
    (here with ``journal`` as the parent) finds -- not duplicates -- the same folder."""
    client = _ews(env)
    (found,) = await client.find_folder("journal", "Shallow", shape="IdOnly")
    assert _code(found) == "NoError"
    (message,) = await client.get_folder("journal", shape="IdOnly")
    assert _code(message) == "NoError"
    assert len(_journals(env.factory, "alice")) == 1


# --------------------------------------------------------------------------------------------- #
# EWS SyncFolderHierarchy sees exactly one Create
# --------------------------------------------------------------------------------------------- #


async def test_sync_folder_hierarchy_from_empty_lists_the_journal_once(env: Env) -> None:
    client = _ews(env)
    (message,) = await client.get_folder("journal", shape="IdOnly")
    journal_id = _folder_id(_only_folder(message))
    (root,) = await client.get_folder("msgfolderroot", shape="IdOnly")
    root_id = _folder_id(_only_folder(root))

    (primed,) = await client.sync_folder_hierarchy()
    journals = [
        change for change in _changes(primed) if change[0].findtext(_t("DisplayName")) == "Journal"
    ]
    assert len(journals) == 1
    (journal_change,) = journals
    assert journal_change.tag == _t("Create")
    assert _folder_id(journal_change[0]) == journal_id
    assert journal_change[0].findtext(_t("FolderClass")) == "IPF.Journal"
    parent = journal_change[0].find(_t("ParentFolderId"))
    assert parent is not None and parent.get("Id") == root_id
    assert [c.tag for c in _changes(primed)] == [_t("Create")] * len(_changes(primed))


async def test_sync_folder_hierarchy_incrementally_reports_nothing_for_asking(env: Env) -> None:
    """The Journal was created with the mailbox, so asking for it is not a change an EWS client
    has to be told about (it was once a Create, when it was made on demand)."""
    client = _ews(env)
    (before,) = await client.sync_folder_hierarchy()
    state = before.findtext(_m("SyncState")) or ""
    assert state
    primed = [
        c[0].findtext(_t("DisplayName"))
        for c in _changes(before)
        if c[0].findtext(_t("DisplayName")) == "Journal"
    ]
    assert primed == ["Journal"]  # already in the baseline

    await client.get_folder("journal", shape="IdOnly")
    (quiet,) = await client.sync_folder_hierarchy(state)
    assert _changes(quiet) == []  # nothing changed

    # Asking again changes nothing, so a further sync is empty too.
    await client.get_folder("journal")
    (quiet_again,) = await client.sync_folder_hierarchy(quiet.findtext(_m("SyncState")) or "")
    assert _changes(quiet_again) == []


async def test_find_folder_deep_lists_it_once_whether_or_not_it_was_asked_for(env: Env) -> None:
    client = _ews(env)
    (before,) = await client.find_folder("msgfolderroot", "Deep")
    assert [n.text for n in before.iter(_t("DisplayName"))].count("Journal") == 1
    await client.get_folder("journal")
    (after,) = await client.find_folder("msgfolderroot", "Deep")
    assert [n.text for n in after.iter(_t("DisplayName"))].count("Journal") == 1


# --------------------------------------------------------------------------------------------- #
# EAS never sees it
# --------------------------------------------------------------------------------------------- #


async def test_eas_folder_sync_is_unchanged_by_the_journal(env: Env) -> None:
    """Alice's FolderSync equals the control mailbox's, which never asked for a Journal --
    same folders, same ids, same types, no Journal."""
    control = _eas(env, "ctrl")
    expected = _eas_listing(await control.folder_sync("0"))

    key = (await _eas(env).folder_sync("0")).find("SyncKey")
    assert key is not None and key.text
    primed_key = key.text

    await _ews(env).get_folder("journal")
    assert len(_journals(env.factory, "alice")) == 1

    # A fresh device's priming FolderSync after the Journal exists...
    fresh = EasClient(env.eas, username="alice@example.com", password="pw", device_id="Fresh1")
    listing = _eas_listing(await fresh.folder_sync("0"))
    assert listing == expected
    assert "Journal" not in {name for _sid, _pid, name, _type in listing}
    assert "16" not in {type_ for _sid, _pid, _name, type_ in listing}  # EAS Type 16 = Journal

    # ...and the device that synced BEFORE it existed has nothing new to fetch.
    update = await _eas(env).folder_sync(primed_key)
    status = update.find("Status")
    assert status is not None and status.text == "1"
    changes = update.find("Changes")
    assert changes is None or not [c for c in changes.children if c.tag != "Count"]


async def test_eas_ping_does_not_report_the_journal_as_a_hierarchy_change(env: Env) -> None:
    client = _eas(env)
    await client.folder_sync("0")
    inbox_fid = next(f.fid for f in _all_folders(env.factory, "alice") if f.special_role == "inbox")
    key = (await client.sync(str(inbox_fid), "0")).find("SyncKey")
    assert key is not None and key.text
    await client.sync_poll(str(inbox_fid), key.text, body_type=1)

    await _ews(env).get_folder("journal")

    response = await client.ping((str(inbox_fid), "Email"), heartbeat=1)
    status = response.find("Status")
    assert status is not None and status.text == "1"  # not 7: no FolderSync is required


async def test_eas_hierarchy_view_of_the_store_excludes_the_journal(env: Env) -> None:
    await _ews(env).get_folder("journal")
    with session_scope(env.factory) as session:
        mailbox = _mailbox(session, "alice")
        names = lambda **kw: {  # noqa: E731
            d.folder.display_name
            for d in sync_hierarchy(session, mailbox.id, 0, **kw).folder_changes
            if d.folder is not None
        }
        eas = names()
        assert "Journal" not in eas and "Finder" not in eas and len(eas) == 10
        # Each EWS-only folder is opted into separately. (The EWS-only set grew with m3c-01: the
        # Sync Issues family and the Recoverable Items tree are EWS-only too.)
        ews_only = {spec.display_name for spec in PROVISIONED_FOLDERS}
        assert names(include_search_root=True) == eas | {"Finder"}
        assert names(include_ews_only=True) == eas | ews_only
        assert names(include_search_root=True, include_ews_only=True) == eas | ews_only | {"Finder"}


# --------------------------------------------------------------------------------------------- #
# Provisioning
# --------------------------------------------------------------------------------------------- #


async def test_a_fresh_mailbox_has_its_journal_from_the_start(env: Env) -> None:
    assert SpecialFolder.JOURNAL not in {spec.role for spec in DEFAULT_FOLDERS}  # past the defaults
    assert SpecialFolder.JOURNAL in {spec.role for spec in PROVISIONED_FOLDERS}
    # Alice has asked for nothing yet: she has exactly the provisioned set, the Journal included.
    rows = _all_folders(env.factory, "alice")
    assert {f.special_role for f in rows} == (
        {SpecialFolder.ROOT.value, SpecialFolder.MAILBOX_ROOT.value}
        | {spec.role.value for spec in DEFAULT_FOLDERS}
        | {spec.role.value for spec in PROVISIONED_FOLDERS}
    )
    (journal,) = _journals(env.factory, "alice")
    assert journal.fid > max(f.fid for f in rows if f.special_role in {"root", "mailboxroot"})

    # Syncing the hierarchy, or resolving names, does not make another one.
    client = _ews(env)
    await client.sync_folder_hierarchy()
    await client.get_folder("inbox", "msgfolderroot", "searchfolders", "journal")
    assert len(_journals(env.factory, "alice")) == 1


async def test_asking_changes_nothing_in_any_mailbox(env: Env) -> None:
    """Folder ids and change numbers allocated at provisioning are the same in every mailbox,
    and asking for the Journal writes nothing -- the one that asked stays identical to the
    control (it was once the only difference between them)."""
    before = {f.fid: (f.parent_fid, f.display_name) for f in _all_folders(env.factory, "ctrl")}
    assert {f.fid: (f.parent_fid, f.display_name) for f in _all_folders(env.factory, "alice")} == (
        before
    )
    counters = {f.fid: f.change_number for f in _all_folders(env.factory, "alice")}
    await _ews(env).get_folder("journal")
    after = {f.fid: (f.parent_fid, f.display_name) for f in _all_folders(env.factory, "alice")}
    assert after == before
    assert {f.fid: f.change_number for f in _all_folders(env.factory, "alice")} == counters
    (journal,) = _journals(env.factory, "alice")
    assert journal.fid in before
    # The control is untouched too.
    assert {f.fid: (f.parent_fid, f.display_name) for f in _all_folders(env.factory, "ctrl")} == (
        before
    )
    assert len(_journals(env.factory, "ctrl")) == 1


# --------------------------------------------------------------------------------------------- #
# Another mailbox is never written to
# --------------------------------------------------------------------------------------------- #


def _cross_mailbox_journal(owner: str) -> str:
    return _get_folder_xml(
        '<t:DistinguishedFolderId Id="journal"><t:Mailbox>'
        f"<t:EmailAddress>{owner}@example.com</t:EmailAddress>"
        "</t:Mailbox></t:DistinguishedFolderId>"
    )


@pytest.mark.parametrize("asker", ["carol", "dave"])
async def test_reading_another_mailboxs_journal_writes_nothing_and_grants_nothing(
    env: Env, asker: str
) -> None:
    """A delegate (carol) and a stranger (dave) both name boss's mailbox; no folder ACL grants
    them its Journal, so the answer is the one it always was, and nothing is written in either
    mailbox (boss's Journal is the provisioned one, untouched)."""
    boss_before = _journals(env.factory, "boss")
    response = await _call(env, _cross_mailbox_journal("boss"), user=asker)
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    assert (message.get("ResponseClass"), _code(message)) == ("Error", "ErrorFolderNotFound")
    (before,) = boss_before
    (after,) = _journals(env.factory, "boss")
    assert (after.fid, after.change_number) == (before.fid, before.change_number)
    assert len(_journals(env.factory, asker)) == 1  # the asker's own, as ever, not a second one


async def test_a_delegate_still_cannot_read_a_journal_the_owner_has_made(env: Env) -> None:
    await _ews(env, "boss").get_folder("journal")
    assert len(_journals(env.factory, "boss")) == 1
    response = await _call(env, _cross_mailbox_journal("boss"), user="carol")
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    assert _code(message) == "ErrorFolderNotFound"  # no folder ACL grants carol anything
    assert len(_journals(env.factory, "boss")) == 1


async def test_naming_your_own_mailbox_in_the_reference_is_still_your_own(env: Env) -> None:
    response = await _call(env, _cross_mailbox_journal("carol"), user="carol")
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    assert _code(message) == "NoError"
    assert len(_journals(env.factory, "carol")) == 1
    assert len(_journals(env.factory, "boss")) == 1  # boss's own, untouched


async def test_impersonation_acts_as_the_owner_so_it_answers_with_the_targets_journal(
    env: Env,
) -> None:
    """ExchangeImpersonation retargets the whole request to the grantor's mailbox with full owner
    rights, so the 'acting' mailbox is boss's: it answers with boss's Journal, and the
    impersonator's own is not the one returned. (Creating an on-demand folder in the impersonated
    mailbox is pinned in test_ews_standard_folders.py.)"""
    (boss_journal,) = _journals(env.factory, "boss")
    (asst_journal,) = _journals(env.factory, "asst")
    ref = _get_folder_xml('<t:DistinguishedFolderId Id="journal"/>')
    response = await _call(env, ref, user="asst", impersonate="boss@example.com")
    (message,) = response.findall(f"{_m('ResponseMessages')}/{_m('GetFolderResponseMessage')}")
    assert _code(message) == "NoError"
    answered = _folder_id(_only_folder(message))
    expected = (await _ews(env, "boss").get_folder("journal", shape="IdOnly"))[0]
    assert answered == _folder_id(_only_folder(expected))
    assert len(_journals(env.factory, "boss")) == 1 and len(_journals(env.factory, "asst")) == 1
    # Provisioning is deterministic, so both Journals have the same fid; the opaque FolderId
    # carries the mailbox, which is what tells the answer is boss's and not asst's.
    assert boss_journal.fid == asst_journal.fid
    asst_own = await _ews(env, "asst").get_folder("journal", shape="IdOnly")
    assert answered != _folder_id(_only_folder(asst_own[0]))


async def test_the_resolver_never_makes_a_second_journal(env: Env) -> None:
    """``folder_for_distinguished_name`` finds the provisioned Journal with or without the
    on-demand flag, and never creates a second one (or any folder for a role that is not
    creatable)."""
    with session_scope(env.factory) as session:
        mailbox = _mailbox(session, "dave")
        plain = folder_for_distinguished_name(session, mailbox, "journal")
        assert plain is not None
        assert folder_for_distinguished_name(session, mailbox, "journal") is plain
        assert (
            folder_for_distinguished_name(session, mailbox, "archive", create_on_demand=True)
            is None
        )
    (only,) = _journals(env.factory, "dave")
    with session_scope(env.factory) as session:
        mailbox = _mailbox(session, "dave")
        first = folder_for_distinguished_name(session, mailbox, "journal", create_on_demand=True)
        second = folder_for_distinguished_name(session, mailbox, "journal", create_on_demand=True)
        assert first is not None and first is second
        assert first.fid == only.fid
    assert len(_journals(env.factory, "dave")) == 1


async def test_a_users_own_folder_named_journal_is_not_mistaken_for_it(env: Env) -> None:
    """The folder is matched by its special role, never by name. (The user's folder lives under
    the Inbox: beside the real Journal, at the root, it would be a duplicate sibling name, which
    CreateFolder refuses with ErrorFolderExists.)"""
    client = _ews(env)
    (twin,) = await client.create_folder("msgfolderroot", "Journal", "IPF.Note")
    assert _code(twin) == "ErrorFolderExists"
    (created,) = await client.create_folder("inbox", "Journal", "IPF.Note")
    assert _code(created) == "NoError"
    (message,) = await client.get_folder("journal", shape="AllProperties")
    assert _code(message) == "NoError"
    mine = created.find(f".//{_t('FolderId')}")
    assert mine is not None
    assert _folder_id(_only_folder(message)) != mine.get("Id")
    assert _only_folder(message).findtext(_t("FolderClass")) == "IPF.Journal"
    assert len(_journals(env.factory, "alice")) == 1
