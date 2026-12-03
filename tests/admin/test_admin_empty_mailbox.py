"""``pyexchange-admin empty-mailbox`` -- delete a mailbox's items created before a cut-off.

Pins: the dry run writes nothing and prints counts only; ``--apply`` empties every kind of item in
every folder (default, hidden, system, user-made) with all that hangs off it and leaves no orphan
row in any table; an item created after the cut-off survives in each kind; another mailbox's rows
-- including its copy of a shared meeting -- are untouched; nothing is queued or sent; the sync
epoch rolls; user folders go only when old and empty; a second ``--apply`` finds nothing; a missing
``--before`` or an unknown address is refused.
"""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin.cli import build_parser, main
from pyexchangeserver.store import (
    Attachment,
    Device,
    Folder,
    FolderPermission,
    Item,
    ItemProperty,
    ItemTombstone,
    Mailbox,
    OutboundMessage,
    OutboundState,
    Recipient,
    RecipientType,
    SpecialFolder,
    SyncClientAdd,
    SyncState,
    User,
    UserAddress,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.models import Base
from pyexchangeserver.store.service import create_folder, create_item, folder_by_role

ALICE = "alice@example.com"
BOB = "bob@example.com"
CUT = datetime(2026, 10, 16, 12, 0, tzinfo=UTC)
OLD = CUT - timedelta(days=3)
NEW = CUT + timedelta(minutes=5)
CLASSES = {
    "mail": "IPM.Note",
    "calendar": "IPM.Appointment",
    "contacts": "IPM.Contact",
    "tasks": "IPM.Task",
    "notes": "IPM.StickyNote",
    "journal": "IPM.Activity",
}
ROLE_FOR = {
    "mail": SpecialFolder.INBOX,
    "calendar": SpecialFolder.CALENDAR,
    "contacts": SpecialFolder.CONTACTS,
    "tasks": SpecialFolder.TASKS,
    "notes": SpecialFolder.NOTES,
    "journal": SpecialFolder.JOURNAL,
}


class Env(NamedTuple):
    url: str
    factory: sessionmaker[Session]


def _stamp(session: Session, item: Item, when: datetime) -> None:
    session.execute(update(Item).where(Item.id == item.id).values(created_at=when))


def _add(session: Session, folder: Folder, subject: str, cls: str, when: datetime) -> Item:
    item = create_item(
        session,
        folder=folder,
        message_class=cls,
        subject=subject,
        properties=[ItemProperty(prop_key="tag:0x0037", prop_type=0x1F, value_text=subject)],
        recipients=[
            Recipient(recipient_type=RecipientType.TO, email_address=BOB, display_name="B")
        ],
        attachments=[Attachment(attach_number=1, name="a.txt", content=b"x", size=1)],
    )
    session.flush()
    _stamp(session, item, when)
    # The server-side records that name the item by mid.
    session.add(
        ItemTombstone(mailbox_id=folder.mailbox_id, folder_fid=999, mid=item.mid, change_number=1)
    )
    return item


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    url = f"sqlite+pysqlite:///{tmp_path / 'empty.db'}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        alice = create_user(session, ALICE, "pw", display_name="Alice")
        bob = create_user(session, BOB, "pw", display_name="Bob")
        session.add(UserAddress(user_id=alice.id, address="y@example.org"))
        assert alice.mailbox is not None and bob.mailbox is not None
        for mailbox, owner in ((alice.mailbox, "a"), (bob.mailbox, "b")):
            for kind, cls in CLASSES.items():
                folder = folder_by_role(session, mailbox.id, ROLE_FOR[kind])
                assert folder is not None
                _add(session, folder, f"{owner}-old-{kind}", cls, OLD)
                _add(session, folder, f"{owner}-new-{kind}", cls, NEW)
            # every other default / system folder holds an old item as well (incl. hidden)
            for role in (
                SpecialFolder.DELETED,
                SpecialFolder.SENT,
                SpecialFolder.DRAFTS,
                SpecialFolder.OUTBOX,
                SpecialFolder.JUNK,
            ):
                folder = folder_by_role(session, mailbox.id, role)
                assert folder is not None
                _add(session, folder, f"{owner}-old-{role.value}", "IPM.Note", OLD)
            inbox = folder_by_role(session, mailbox.id, SpecialFolder.INBOX)
            assert inbox is not None
            _add(
                session, inbox, f"{owner}-old-hidden", "IPM.Configuration.X", OLD
            ).is_associated = True
        # a meeting both mailboxes hold a copy of
        acal = folder_by_role(session, alice.mailbox.id, SpecialFolder.CALENDAR)
        bcal = folder_by_role(session, bob.mailbox.id, SpecialFolder.CALENDAR)
        assert acal and bcal
        _add(session, acal, "shared-meeting", "IPM.Appointment", OLD)
        _add(session, bcal, "shared-meeting", "IPM.Appointment", OLD)
    return Env(url, factory)


def _alice_user_folders(session: Session) -> tuple[Folder, Folder, Folder, Folder]:
    mailbox = session.scalar(select(Mailbox).join(User).where(User.primary_address == ALICE))
    assert mailbox is not None
    root = folder_by_role(session, mailbox.id, SpecialFolder.ROOT)
    assert root is not None
    projects = create_folder(
        session, mailbox_id=mailbox.id, parent_fid=root.fid, display_name="Projects"
    )
    sub = create_folder(session, mailbox_id=mailbox.id, parent_fid=projects.fid, display_name="Sub")
    keep = create_folder(session, mailbox_id=mailbox.id, parent_fid=root.fid, display_name="Keeps")
    fresh = create_folder(session, mailbox_id=mailbox.id, parent_fid=root.fid, display_name="Fresh")
    session.flush()
    for f, when in ((projects, OLD), (sub, OLD), (keep, OLD), (fresh, NEW)):
        session.execute(update(Folder).where(Folder.id == f.id).values(created_at=when))
    _add(session, sub, "in-sub", "IPM.Note", OLD)
    _add(session, keep, "kept-in-keeps", "IPM.Note", NEW)
    session.add(FolderPermission(folder_id=sub.id, grantee="default", access_rights="Reviewer"))
    return projects, sub, keep, fresh


def _snapshot(factory: sessionmaker[Session]) -> dict[str, list[tuple]]:
    """Every table's rows (excluding blobs of no interest), for a before/after comparison."""
    out: dict[str, list[tuple]] = {}
    with session_scope(factory) as session:
        for table in Base.metadata.sorted_tables:
            cols = list(table.c)
            out[table.name] = sorted((tuple(r) for r in session.execute(select(*cols))), key=repr)
    return out


def _run(*args: str) -> int:
    return main(["empty-mailbox", *args])


def _alice_items(factory: sessionmaker[Session]) -> list[str]:
    with session_scope(factory) as session:
        return sorted(
            session.scalars(
                select(Item.subject)
                .join(Mailbox)
                .join(User, Mailbox.owner_user_id == User.id)
                .where(User.primary_address == ALICE)
            )
        )


def _epoch(factory: sessionmaker[Session], address: str) -> str:
    with session_scope(factory) as session:
        mailbox = session.scalar(select(Mailbox).join(User).where(User.primary_address == address))
        assert mailbox is not None
        return mailbox.sync_epoch


def _orphans(factory: sessionmaker[Session]) -> list[str]:
    """Rows referring to an item/folder/mailbox that no longer exists, in every table."""
    problems: list[str] = []
    with session_scope(factory) as session:
        for row in session.execute(text("PRAGMA foreign_key_check")):
            problems.append(f"foreign_key_check {tuple(row)}")
    return problems


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("the command must not open a network connection")

    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)


def test_it_is_a_registered_subcommand() -> None:
    args = build_parser().parse_args(["empty-mailbox", ALICE, "--before", "2026-10-16"])
    assert args.command == "empty-mailbox" and args.apply is False


def test_before_is_required(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _run(ALICE)
    assert exc.value.code == 2
    assert "--before" in capsys.readouterr().err


def test_a_bad_before_is_refused(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    before = _snapshot(env.factory)
    assert _run(ALICE, "--before", "yesterday", "--apply") == 1
    assert "bad --before" in capsys.readouterr().err
    assert _snapshot(env.factory) == before


@pytest.mark.parametrize("address", ["nobody@example.com", "", "alice"])
def test_an_unknown_address_is_refused(
    env: Env, capsys: pytest.CaptureFixture[str], address: str
) -> None:
    before = _snapshot(env.factory)
    assert _run(address, "--before", CUT.isoformat(), "--apply") == 1
    assert "no such user" in capsys.readouterr().err
    assert _snapshot(env.factory) == before


def test_the_dry_run_changes_nothing_and_prints_counts_only(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    with session_scope(env.factory) as session:
        _alice_user_folders(session)
    before = _snapshot(env.factory)

    assert _run(ALICE, "--before", CUT.isoformat()) == 0

    assert _snapshot(env.factory) == before
    out = capsys.readouterr().out
    assert "DRY RUN" in out and "nothing was written" in out
    assert "Inbox: mail" in out and "Projects/Sub" in out
    for secret in ("a-old-mail", "shared-meeting", "in-sub", BOB, "Alice"):
        assert secret not in out  # counts, never subjects / names / addresses
    assert "devices 0" in out and "inbox rules 0" in out


def test_the_json_dry_run_reports_per_folder_and_kind(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(ALICE, "--before", CUT.isoformat(), "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["apply"] is False
    assert report["items_by_kind"]["mail"] >= 1 and report["items_by_kind"]["other"] == 1
    assert report["items_by_folder"]["Inbox"]["mail"] == 1


def test_apply_empties_every_kind_in_every_folder_and_keeps_the_new_ones(
    env: Env, no_network: None
) -> None:
    with session_scope(env.factory) as session:
        _alice_user_folders(session)

    assert _run(ALICE, "--before", CUT.isoformat(), "--apply", "--batch-size", "3") == 0

    left = _alice_items(env.factory)
    assert left == sorted([f"a-new-{k}" for k in CLASSES] + ["kept-in-keeps"]), (
        left
    )  # exactly the post-cut-off item of each kind (+ the one in a user folder)


def test_no_orphan_rows_remain_and_every_child_table_is_cleaned(env: Env) -> None:
    with session_scope(env.factory) as session:
        _alice_user_folders(session)
    assert _run(ALICE, "--before", CUT.isoformat(), "--apply") == 0
    assert _orphans(env.factory) == []
    with session_scope(env.factory) as session:
        for model in (ItemProperty, Recipient, Attachment):
            count = session.scalar(
                select(func.count()).select_from(model).where(model.item_id.not_in(select(Item.id)))
            )
            assert count == 0, model
        # the survivors keep their children (7: six kinds + the kept one, in alice's box)
        survivors = session.scalars(
            select(Item)
            .join(Mailbox)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(User.primary_address == ALICE)
        ).all()
        assert survivors and all(i.attachments and i.recipients and i.properties for i in survivors)


def _bob_state(factory: sessionmaker[Session]) -> tuple[list[tuple], list[tuple], int]:
    with session_scope(factory) as session:
        bob_box = session.scalar(select(Mailbox).join(User).where(User.primary_address == BOB))
        assert bob_box is not None
        items = [
            tuple(r)
            for r in session.execute(
                select(Item.id, Item.subject, Item.change_number).where(
                    Item.mailbox_id == bob_box.id
                )
            )
        ]
        folders = [
            tuple(r)
            for r in session.execute(
                select(Folder.id, Folder.fid).where(Folder.mailbox_id == bob_box.id)
            )
        ]
        ids = select(Item.id).where(Item.mailbox_id == bob_box.id)
        children = sum(
            session.scalar(select(func.count()).select_from(m).where(m.item_id.in_(ids))) or 0
            for m in (ItemProperty, Recipient, Attachment)
        )
        return sorted(items), sorted(folders), children


def test_other_mailboxes_are_untouched_including_a_shared_meeting(env: Env) -> None:
    with session_scope(env.factory) as session:
        _alice_user_folders(session)
    before = _snapshot(env.factory)
    bob_before = _bob_state(env.factory)
    bob_epoch = _epoch(env.factory, BOB)

    assert _run(ALICE, "--before", CUT.isoformat(), "--apply") == 0

    after = _snapshot(env.factory)
    assert _bob_state(env.factory) == bob_before
    assert any(subject == "shared-meeting" for _i, subject, _c in bob_before[0])
    assert _epoch(env.factory, BOB) == bob_epoch
    # the user rows, aliases and bob's whole mailbox row survive unchanged
    assert after["user"] == before["user"] and after["user_address"] == before["user_address"]
    assert [r for r in after["mailbox"] if r[0] != 1] == [r for r in before["mailbox"] if r[0] != 1]


def test_nothing_is_queued_or_sent(env: Env, no_network: None) -> None:
    # An old queued send of alice's goes (a stale test send); everything else in the queue stays.
    with session_scope(env.factory) as session:
        alice = session.scalar(select(User).where(User.primary_address == ALICE))
        bob = session.scalar(select(User).where(User.primary_address == BOB))
        assert alice and bob and alice.mailbox and bob.mailbox
        for mailbox, state, when in (
            (alice.mailbox, OutboundState.QUEUED, OLD),  # removed
            (alice.mailbox, OutboundState.QUEUED, NEW),  # a real send after the cut-off
            (alice.mailbox, OutboundState.SENT, OLD),  # a dedupe record
            (alice.mailbox, OutboundState.FAILED, OLD),
            (bob.mailbox, OutboundState.QUEUED, OLD),  # someone else's
        ):
            session.add(
                OutboundMessage(
                    mailbox_id=mailbox.id,
                    envelope_from=ALICE,
                    envelope_to="[]",
                    state=state,
                    mime_blob=b"x",
                    created_at=when,
                )
            )
    with session_scope(env.factory) as session:
        n_items_bob = session.scalar(select(func.count()).select_from(Item)) or 0

    assert _run(ALICE, "--before", CUT.isoformat(), "--apply") == 0

    with session_scope(env.factory) as session:
        rows = session.execute(
            select(OutboundMessage.mailbox_id, OutboundMessage.state, OutboundMessage.created_at)
        ).all()
        assert len(rows) == 4  # only alice's old queued row is gone
        assert sum(1 for _m, s, _c in rows if s == OutboundState.QUEUED) == 2
        # no message of any kind was created in any mailbox by the command
        assert (session.scalar(select(func.count()).select_from(Item)) or 0) < n_items_bob
        assert not session.scalars(
            select(Item).where(
                Item.message_class.like("REPORT.%") | Item.message_class.like("IPM.Schedule.%")
            )
        ).all()


def test_the_epoch_rolls_and_a_second_apply_finds_nothing(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _epoch(env.factory, ALICE)
    assert _run(ALICE, "--before", CUT.isoformat(), "--apply") == 0
    rolled = _epoch(env.factory, ALICE)
    assert rolled != before
    assert f"{before[:8]} -> {rolled[:8]}" in capsys.readouterr().out

    snap = _snapshot(env.factory)
    assert _run(ALICE, "--before", CUT.isoformat(), "--apply") == 0
    assert _snapshot(env.factory) == snap  # nothing found, nothing rolled
    assert _epoch(env.factory, ALICE) == rolled


def test_user_folders_go_only_when_old_and_empty(env: Env) -> None:
    with session_scope(env.factory) as session:
        projects, sub, keep, fresh = _alice_user_folders(session)
        names = {f.id: f.display_name for f in (projects, sub, keep, fresh)}
    assert _run(ALICE, "--before", CUT.isoformat(), "--apply") == 0
    with session_scope(env.factory) as session:
        left = {f.display_name for f in session.scalars(select(Folder)) if f.id in names}
        assert left == {"Keeps", "Fresh"}  # Projects/Sub emptied and removed; Keeps has a survivor
        mailbox = session.scalar(select(Mailbox).join(User).where(User.primary_address == ALICE))
        assert mailbox is not None
        # all the default folders are still there
        roles = {
            f.special_role
            for f in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id))
        }
        assert {
            "inbox",
            "calendar",
            "contacts",
            "tasks",
            "notes",
            "deleted",
            "sent",
            "root",
            "mailboxroot",
        } <= roles
        assert session.scalar(select(func.count()).select_from(FolderPermission)) == 0
    assert _orphans(env.factory) == []


def test_devices_are_kept_and_the_per_folder_sync_state_of_a_removed_folder_goes(env: Env) -> None:
    with session_scope(env.factory) as session:
        projects, sub, keep, fresh = _alice_user_folders(session)
        alice = session.scalar(select(User).where(User.primary_address == ALICE))
        assert alice is not None
        dev = Device(user_id=alice.id, device_id="D1", device_type="iPhone")
        session.add(dev)
        session.flush()
        session.add(SyncState(device_id=dev.id, collection_key=str(sub.fid)))
        session.add(SyncState(device_id=dev.id, collection_key=str(keep.fid)))
        session.add(
            SyncClientAdd(
                device_id=dev.id, collection_key=str(keep.fid), client_id="c", server_mid=1
            )
        )
    assert _run(ALICE, "--before", CUT.isoformat(), "--apply") == 0
    with session_scope(env.factory) as session:
        assert session.scalar(select(func.count()).select_from(Device)) == 1
        assert session.scalar(select(func.count()).select_from(SyncState)) == 1
