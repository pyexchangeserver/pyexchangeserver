"""The non-IPM mailbox root, and bringing a database made without it up to date (m3b-01).

The original provisioning made ONE root row, "IPM_SUBTREE", that answered both EWS ``root`` and
``msgfolderroot``, with the Finder inside it. Exchange has two (``root``, the mailbox root, holds
``msgfolderroot`` "Top of Information Store" and the non-IPM Finder). New mailboxes are made that
way; ``upgrade_mailbox_roots`` (run once from ``main()``) brings the live database's mailboxes to
it. Pinned here: the new shape, that provisioning left every existing id alone, that the upgrade
is exact and idempotent, and -- the constraint that matters -- that an EAS device sees nothing.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver import __main__ as server_main
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as WbxmlElement
from pyexchangeserver.eas.wbxml import encode
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.state import encode_sync_state
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.security import hash_password
from pyexchangeserver.store import (
    DEFAULT_FOLDERS,
    Folder,
    Mailbox,
    SpecialFolder,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    derive_events,
    ensure_mailbox_root,
    init_schema,
    session_scope,
    update_folder,
    upgrade_mailbox_roots,
)
from pyexchangeserver.store.ids import allocate_change_number, allocate_object_id
from pyexchangeserver.store.special_folders import (
    IPM_ROOT_DISPLAY_NAME,
    MAILBOX_ROOT_DISPLAY_NAME,
)

ALICE = "alice@example.com"


# --------------------------------------------------------------------------------------------- #
# A mailbox as the ORIGINAL provisioning made it
# --------------------------------------------------------------------------------------------- #


def _legacy_user(session: Session, address: str) -> User:
    """A user whose mailbox is made EXACTLY as the single-root provisioning (before m3b) did:
    a copy of that function's body, so the upgrade is tested against what the live database
    holds rather than against a downgrade of the new code."""
    user = User(
        primary_address=address,
        password_hash=hash_password("pw"),
        display_name=address,
        given_name="",
        surname="",
        alias=address.split("@", 1)[0],
    )
    session.add(user)
    session.flush()
    mailbox = Mailbox(owner_user_id=user.id, mailbox_type="User")
    session.add(mailbox)
    session.flush()

    root_fid = allocate_object_id(session, mailbox.id)
    root_cn = allocate_change_number(session, mailbox.id)
    session.add(
        Folder(
            mailbox_id=mailbox.id,
            fid=root_fid,
            parent_fid=None,
            display_name="IPM_SUBTREE",
            folder_class="IPF.Note",
            special_role=SpecialFolder.ROOT.value,
            created_cn=root_cn,
            change_number=root_cn,
        )
    )
    for spec in DEFAULT_FOLDERS:
        cn = allocate_change_number(session, mailbox.id)
        session.add(
            Folder(
                mailbox_id=mailbox.id,
                fid=allocate_object_id(session, mailbox.id),
                parent_fid=root_fid,
                display_name=spec.display_name,
                folder_class=spec.folder_class,
                special_role=spec.role.value,
                created_cn=cn,
                change_number=cn,
            )
        )
    session.flush()
    return user


@dataclass(slots=True)
class Env:
    factory: sessionmaker[Session]
    ews: TestClient
    eas: TestClient
    epoch: str


@pytest.fixture
def legacy_factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'legacy.db'}")
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        _legacy_user(session, ALICE)
        _legacy_user(session, "bob@example.com")
    yield factory
    engine.dispose()


@pytest_asyncio.fixture
async def env(legacy_factory: sessionmaker[Session]) -> AsyncIterator[Env]:
    ews = TestClient(TestServer(build_ews_app(legacy_factory)))
    eas = TestClient(TestServer(build_eas_app(legacy_factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield Env(legacy_factory, ews, eas, _epoch(legacy_factory, ALICE))
    finally:
        await eas.close()
        await ews.close()


def _mailbox(session: Session, address: str) -> Mailbox:
    mailbox = session.scalar(select(Mailbox).where(Mailbox.owner.has(primary_address=address)))
    assert mailbox is not None
    return mailbox


def _epoch(factory: sessionmaker[Session], address: str) -> str:
    with session_scope(factory) as session:
        return _mailbox(session, address).sync_epoch


def _rows(factory: sessionmaker[Session], address: str) -> dict[str, Folder]:
    """The mailbox's folders by special role (detached; only columns are read)."""
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        rows = {
            f.special_role: f
            for f in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id))
            if f.special_role is not None
        }
        session.expunge_all()
        return rows


def _snapshot(factory: sessionmaker[Session], address: str) -> dict[int, tuple[object, ...]]:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        return {
            f.fid: (
                f.parent_fid,
                f.display_name,
                f.folder_class,
                f.special_role,
                f.created_cn,
                f.change_number,
            )
            for f in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id))
        }


def _counters(factory: sessionmaker[Session], address: str) -> tuple[int, int]:
    with session_scope(factory) as session:
        mailbox = _mailbox(session, address)
        session.refresh(mailbox)
        return mailbox.next_object_id, mailbox.next_change_number


# --------------------------------------------------------------------------------------------- #
# New mailboxes
# --------------------------------------------------------------------------------------------- #


def test_a_new_mailbox_is_made_with_both_roots(session: Session) -> None:
    create_user(session, ALICE, "pw")
    rows = {
        f.special_role: f for f in session.scalars(select(Folder)) if f.special_role is not None
    }
    top = rows[SpecialFolder.MAILBOX_ROOT.value]
    ipm = rows[SpecialFolder.ROOT.value]
    finder = rows[SpecialFolder.SEARCH_FOLDERS_ROOT.value]
    assert (top.parent_fid, top.display_name, top.folder_class) == (
        None,
        MAILBOX_ROOT_DISPLAY_NAME,
        "",
    )
    assert (ipm.parent_fid, ipm.display_name, ipm.folder_class) == (
        top.fid,
        IPM_ROOT_DISPLAY_NAME,
        "",
    )
    assert finder.parent_fid == top.fid  # non-IPM: outside the IPM subtree
    for spec in DEFAULT_FOLDERS:
        if not spec.non_ipm:
            assert rows[spec.role.value].parent_fid == ipm.fid, spec.display_name


def test_provisioning_leaves_every_pre_existing_id_and_change_number_alone(
    session: Session,
) -> None:
    """The mailbox root is allocated LAST, so the IPM root and the eleven defaults (the Finder is
    the last) keep the fids and change numbers the single-root provisioning gave them (1..12
    each) -- the EAS ids and the transcripts that pin them stay put. Only what is allocated
    afterwards moves up: by one for the mailbox root (m3b-01) and by the ten provisioned
    standard folders that follow it (m3c-01: 14..23, pinned in test_ews_standard_folders.py)."""
    create_user(session, ALICE, "pw")
    rows = list(session.scalars(select(Folder).order_by(Folder.fid)))
    by_role = {f.special_role: f for f in rows}
    ordered = [SpecialFolder.ROOT.value, *(spec.role.value for spec in DEFAULT_FOLDERS)]
    assert [by_role[role].fid for role in ordered] == list(range(1, 13))
    assert [by_role[role].created_cn for role in ordered] == list(range(1, 13))
    assert by_role[SpecialFolder.MAILBOX_ROOT.value].fid == 13
    assert by_role[SpecialFolder.MAILBOX_ROOT.value].created_cn == 13
    assert all(f.created_cn == f.change_number for f in rows)
    mailbox = session.scalar(select(Mailbox))
    assert mailbox is not None
    assert (mailbox.next_object_id, mailbox.next_change_number) == (24, 24)  # was (14, 14) (m3c-01)


def test_the_legacy_builder_matches_what_the_old_code_produced(
    legacy_factory: sessionmaker[Session],
) -> None:
    """Self-check of the fixture: the old shape is one root, "IPF.Note", ids 1..12."""
    rows = _rows(legacy_factory, ALICE)
    assert SpecialFolder.MAILBOX_ROOT.value not in rows
    root = rows[SpecialFolder.ROOT.value]
    assert (root.parent_fid, root.display_name, root.folder_class) == (
        None,
        "IPM_SUBTREE",
        "IPF.Note",
    )
    assert rows[SpecialFolder.SEARCH_FOLDERS_ROOT.value].parent_fid == root.fid
    assert _counters(legacy_factory, ALICE) == (13, 13)


# --------------------------------------------------------------------------------------------- #
# The upgrade
# --------------------------------------------------------------------------------------------- #


def test_upgrade_brings_an_old_mailbox_to_the_two_root_shape(
    legacy_factory: sessionmaker[Session],
) -> None:
    before = _snapshot(legacy_factory, ALICE)
    assert upgrade_mailbox_roots(legacy_factory) == 2  # both mailboxes in the database
    after = _snapshot(legacy_factory, ALICE)
    rows = _rows(legacy_factory, ALICE)
    top = rows[SpecialFolder.MAILBOX_ROOT.value]
    ipm = rows[SpecialFolder.ROOT.value]
    finder = rows[SpecialFolder.SEARCH_FOLDERS_ROOT.value]

    # The new mailbox root: parentless, classless, a fresh id and a fresh change number.
    assert (top.parent_fid, top.display_name, top.folder_class) == (
        None,
        MAILBOX_ROOT_DISPLAY_NAME,
        "",
    )
    assert top.fid not in before and top.fid > max(before)
    assert top.created_cn == top.change_number > max(v[5] for v in before.values())

    # The IPM root moved under it and took its real name; the Finder moved under it.
    assert (ipm.parent_fid, ipm.display_name, ipm.folder_class) == (
        top.fid,
        IPM_ROOT_DISPLAY_NAME,
        "",
    )
    assert finder.parent_fid == top.fid
    # Each changed folder took ONE fresh change number, distinct, and kept its creation cn.
    fresh = {top.change_number, ipm.change_number, finder.change_number}
    assert len(fresh) == 3 and min(fresh) > max(v[5] for v in before.values())
    assert ipm.created_cn == before[ipm.fid][4] and finder.created_cn == before[finder.fid][4]

    # Every other folder -- all that EAS ever saw -- is byte-for-byte the same row.
    untouched = set(before) - {ipm.fid, finder.fid}
    assert len(untouched) == len(DEFAULT_FOLDERS) - 1
    assert {fid: after[fid] for fid in untouched} == {fid: before[fid] for fid in untouched}
    # Counters moved by exactly what was allocated: one fid, three change numbers.
    assert _counters(legacy_factory, ALICE) == (14, 16)


def test_upgrade_is_idempotent_and_spends_nothing_the_second_time(
    legacy_factory: sessionmaker[Session],
) -> None:
    assert upgrade_mailbox_roots(legacy_factory) == 2
    once = _snapshot(legacy_factory, ALICE)
    counters = _counters(legacy_factory, ALICE)
    assert upgrade_mailbox_roots(legacy_factory) == 0
    assert upgrade_mailbox_roots(legacy_factory) == 0
    assert _snapshot(legacy_factory, ALICE) == once
    assert _counters(legacy_factory, ALICE) == counters


def test_upgrade_is_a_noop_on_a_mailbox_provisioned_by_the_new_code(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as session:
        create_user(session, ALICE, "pw")
    before = _snapshot(factory, ALICE)
    counters = _counters(factory, ALICE)
    assert upgrade_mailbox_roots(factory) == 0
    assert _snapshot(factory, ALICE) == before
    assert _counters(factory, ALICE) == counters


def test_the_upgrade_is_no_notification_event_for_either_root(
    legacy_factory: sessionmaker[Session],
) -> None:
    """Push notifications are a client-visible stream too: the two root rows never appear in it
    (they never did -- the IPM root was excluded); only the Finder's move is a folder event."""
    before = _snapshot(legacy_factory, ALICE)
    watermark = max(v[5] for v in before.values())
    upgrade_mailbox_roots(legacy_factory)
    rows = _rows(legacy_factory, ALICE)
    with session_scope(legacy_factory) as session:
        mailbox = _mailbox(session, ALICE)
        events = derive_events(session, mailbox.id, watermark, folder_fids=None).events
    folder_events = {e.object_id for e in events if e.is_folder}
    assert folder_events == {rows[SpecialFolder.SEARCH_FOLDERS_ROOT.value].fid}


def test_upgrade_logs_one_info_line_per_mailbox_changed(
    legacy_factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="pyexchangeserver.store.provisioning")
    upgrade_mailbox_roots(legacy_factory)
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert len(lines) == 2
    assert sum(ALICE in line for line in lines) == 1
    assert sum("bob@example.com" in line for line in lines) == 1
    assert all(MAILBOX_ROOT_DISPLAY_NAME in line for line in lines)
    caplog.clear()
    upgrade_mailbox_roots(legacy_factory)
    assert [r for r in caplog.records if r.name == "pyexchangeserver.store.provisioning"] == []


def test_upgrade_does_not_undo_a_later_rename_of_the_ipm_root(
    legacy_factory: sessionmaker[Session],
) -> None:
    upgrade_mailbox_roots(legacy_factory)
    with session_scope(legacy_factory) as session:
        mailbox = _mailbox(session, ALICE)
        ipm = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mailbox.id, Folder.special_role == SpecialFolder.ROOT.value
            )
        )
        assert ipm is not None
        update_folder(session, ipm, display_name="Renamed on purpose")
    counters = _counters(legacy_factory, ALICE)
    assert upgrade_mailbox_roots(legacy_factory) == 0
    assert (
        _rows(legacy_factory, ALICE)[SpecialFolder.ROOT.value].display_name == "Renamed on purpose"
    )
    assert _counters(legacy_factory, ALICE) == counters


def test_a_mailbox_without_a_store_root_is_skipped(factory: sessionmaker[Session]) -> None:
    """Nothing to attach a mailbox root to: no row is invented, nothing raises."""
    with session_scope(factory) as session:
        user = User(primary_address=ALICE, password_hash="x", display_name="A", alias="a")
        session.add(user)
        session.flush()
        session.add(Mailbox(owner_user_id=user.id))
        session.flush()
        mailbox = _mailbox(session, ALICE)
        assert ensure_mailbox_root(session, mailbox.id) == []
    assert upgrade_mailbox_roots(factory) == 0


def test_upgrade_rolls_a_failing_mailbox_back_whole_and_carries_on(
    legacy_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pyexchangeserver.store import provisioning

    real = provisioning.ensure_mailbox_root
    calls: list[int] = []

    def flaky(session: Session, mailbox_id: int) -> list[Folder]:
        calls.append(mailbox_id)
        changed = real(session, mailbox_id)
        if len(calls) == 1:
            raise RuntimeError("boom after writing")
        return changed

    monkeypatch.setattr(provisioning, "ensure_mailbox_root", flaky)
    before = _snapshot(legacy_factory, ALICE)  # Alice is the first mailbox
    assert upgrade_mailbox_roots(legacy_factory) == 1  # only Bob's went through
    assert _snapshot(legacy_factory, ALICE) == before  # rolled back, nothing half-done
    assert any(r.levelno == logging.ERROR for r in caplog.records)
    monkeypatch.setattr(provisioning, "ensure_mailbox_root", real)
    assert upgrade_mailbox_roots(legacy_factory) == 1  # the next start finishes the job


def test_main_upgrades_before_it_serves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    url = f"sqlite+pysqlite:///{tmp_path / 'main.db'}"
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        _legacy_user(session, ALICE)
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    monkeypatch.setattr(server_main, "_configure_logging", lambda _config: None)
    caplog.set_level(logging.INFO, logger="pyexchangeserver.store.provisioning")
    seen_at_serve: list[bool] = []

    def run_app(_app: web.Application, **_kw: object) -> None:
        # By the time the server would start serving, the mailbox has its root.
        seen_at_serve.append(SpecialFolder.MAILBOX_ROOT.value in _rows(factory, ALICE))

    monkeypatch.setattr(server_main.web, "run_app", run_app)
    assert server_main.main([]) == 0
    assert seen_at_serve == [True]
    assert len([r for r in caplog.records if ALICE in r.getMessage()]) == 1
    # A second start finds nothing to do.
    caplog.clear()
    assert server_main.main([]) == 0
    assert [r for r in caplog.records if r.name == "pyexchangeserver.store.provisioning"] == []
    engine.dispose()


# --------------------------------------------------------------------------------------------- #
# EAS never sees the difference
# --------------------------------------------------------------------------------------------- #


def _eas(env: Env, device: str = "iPhone1") -> EasClient:
    return EasClient(env.eas, username=ALICE, password="pw", device_id=device)


def _wire(response: WbxmlElement | None) -> bytes:
    """The response as sent, but for the SyncKey's per-mint random nonce (``epoch.watermark``
    is kept: the watermark is exactly what must not move)."""
    assert response is not None
    key = response.find("SyncKey")
    assert key is not None and key.text
    key.text = key.text.rsplit(".", 1)[0]
    return encode(response)


def _display_names(response: WbxmlElement) -> list[str]:
    changes = response.find("Changes")
    assert changes is not None
    return [
        child.text or ""
        for add in changes.children
        for child in add.children
        if child.tag == "DisplayName"
    ]


async def test_an_eas_device_that_synced_before_the_upgrade_sees_nothing_change(env: Env) -> None:
    """The iPhone's FolderSync is byte-identical across the upgrade -- the priming baseline for a
    new device, and the incremental answer for one that synced before -- and its Ping does not
    ask for a FolderSync (Status 7)."""
    phone = _eas(env)
    primed_before = await phone.folder_sync("0")
    status = primed_before.find("Status")
    key_el = primed_before.find("SyncKey")
    assert status is not None and status.text == "1" and key_el is not None and key_el.text
    key = key_el.text
    quiet_before = _wire(await phone.folder_sync(key))
    primed_wire = _wire(primed_before)

    assert upgrade_mailbox_roots(env.factory) == 2

    # The device that synced before: the very same answer to the very same request.
    assert _wire(await phone.folder_sync(key)) == quiet_before
    # A device syncing for the first time after the upgrade gets the very same baseline.
    newcomer = await _eas(env, "iPhone2").folder_sync("0")
    names = _display_names(newcomer)
    assert _wire(newcomer) == primed_wire
    assert {"Inbox", "Calendar", "Contacts", "Tasks", "Notes"} <= set(names)
    for hidden in ("Finder", IPM_ROOT_DISPLAY_NAME, MAILBOX_ROOT_DISPLAY_NAME, "IPM_SUBTREE"):
        assert hidden not in names

    # And the Ping: the hierarchy is not stale.
    inbox_fid = _rows(env.factory, ALICE)[SpecialFolder.INBOX.value].fid
    first = await phone.sync(str(inbox_fid), "0")
    inbox_key = first.find("SyncKey")
    assert inbox_key is not None and inbox_key.text
    await phone.sync_poll(str(inbox_fid), inbox_key.text, body_type=1)
    ping = await phone.ping((str(inbox_fid), "Email"), heartbeat=1)
    ping_status = ping.find("Status")
    assert ping_status is not None and ping_status.text == "1"


async def test_eas_parent_ids_are_still_zero_for_the_ipm_children(env: Env) -> None:
    upgrade_mailbox_roots(env.factory)
    primed = await _eas(env).folder_sync("0")
    changes = primed.find("Changes")
    assert changes is not None
    parents = {
        next(c.text for c in add.children if c.tag == "ParentId")
        for add in changes.children
        if add.tag == "Add"
    }
    assert parents == {"0"}


# --------------------------------------------------------------------------------------------- #
# An EWS client that synced before the upgrade is told exactly what changed
# --------------------------------------------------------------------------------------------- #


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _ews(env: Env) -> EwsClient:
    return EwsClient(env.ews, username=ALICE, password="pw")


async def test_an_ews_client_holding_a_pre_upgrade_state_is_told_the_finder_left(env: Env) -> None:
    """Mail 844 had synced the unscoped hierarchy -- Finder included -- and holds a state the old
    server issued (``s1``: epoch + the last change number it delivered). After the upgrade its
    next SyncFolderHierarchy gets exactly one change: the Finder is no longer in the IPM
    subtree, so it is a Delete. Nothing about the roots, which it never held."""
    rows = _rows(env.factory, ALICE)
    finder = rows[SpecialFolder.SEARCH_FOLDERS_ROOT.value]
    legacy_state = encode_sync_state(env.epoch, finder.change_number)  # the old prime's state
    client = _ews(env)

    upgrade_mailbox_roots(env.factory)
    (message,) = await client.sync_folder_hierarchy(legacy_state)
    assert message.get("ResponseClass") == "Success"
    changes = message.find(_m("Changes"))
    assert changes is not None
    (change,) = list(changes)
    assert change.tag == _t("Delete")
    deleted = change.find(_t("FolderId"))
    assert deleted is not None
    (found,) = await client.get_folder("searchfolders", shape="IdOnly")
    finder_id = found.find(f"{_m('Folders')}/{_t('Folder')}/{_t('FolderId')}")
    assert finder_id is not None and deleted.get("Id") == finder_id.get("Id")
    # ChangeKey: the Finder's current one -- that is the version the client is told to drop.
    assert (
        deleted.get("ChangeKey") == f"CK{_rows(env.factory, ALICE)['searchfolders'].change_number}"
    )

    # The state it gets back is the new, scope-bound one; syncing again is quiet.
    new_state = message.findtext(_m("SyncState"))
    assert new_state and new_state != legacy_state
    (quiet,) = await client.sync_folder_hierarchy(new_state)
    quiet_changes = quiet.find(_m("Changes"))
    assert quiet_changes is not None and list(quiet_changes) == []


async def test_a_pre_upgrade_state_gets_a_create_and_the_finder_delete_together(env: Env) -> None:
    """A folder the user made after the client's last sync and before the upgrade is a Create,
    next to the Finder's Delete."""
    finder = _rows(env.factory, ALICE)[SpecialFolder.SEARCH_FOLDERS_ROOT.value]
    legacy_state = encode_sync_state(env.epoch, finder.change_number)
    client = _ews(env)
    (created,) = await client.create_folder("msgfolderroot", "Projects")
    assert created.get("ResponseClass") == "Success"

    upgrade_mailbox_roots(env.factory)
    (message,) = await client.sync_folder_hierarchy(legacy_state)
    changes = message.find(_m("Changes"))
    assert changes is not None
    kinds = {change.tag: change for change in changes}
    assert sorted(kinds) == [_t("Create"), _t("Delete")]
    assert kinds[_t("Create")].findtext(f"{_t('Folder')}/{_t('DisplayName')}") == "Projects"


async def test_a_pre_upgrade_state_is_not_valid_for_another_scope(env: Env) -> None:
    """The old token described the whole mailbox; it is only a faithful description of the IPM
    subtree's sync, so asking for any other scope with it is refused rather than guessed at."""
    finder = _rows(env.factory, ALICE)[SpecialFolder.SEARCH_FOLDERS_ROOT.value]
    legacy_state = encode_sync_state(env.epoch, finder.change_number)
    upgrade_mailbox_roots(env.factory)
    client = _ews(env)
    for scope in ("inbox", "root", "searchfolders"):
        (message,) = await client.sync_folder_hierarchy(legacy_state, sync_folder_id=scope)
        assert message.findtext(_m("ResponseCode")) == "ErrorInvalidSyncStateData", scope
    (message,) = await client.sync_folder_hierarchy(legacy_state, sync_folder_id="msgfolderroot")
    assert message.findtext(_m("ResponseCode")) == "NoError"  # the IPM subtree itself is fine
