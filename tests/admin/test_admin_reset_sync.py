"""``pyexchange-admin reset-sync`` -- roll ONE mailbox's sync epoch (m5-02).

``Mailbox.sync_epoch`` is the tag every sync token carries; changing it is the backup-restore
signal, and each protocol answers a token from another epoch with a clean start-over. The command
gives an operator that signal for a single mailbox -- to clear clients that cached a bad state --
without restoring anything and without editing the database by hand. This file pins

* the command: it rolls only the named mailbox's epoch, prints what it did, resolves the address
  the way delivery does (case, aliases), refuses an unknown one (exit 1, nothing written), and
  touches no item, change number, device or sync state;
* its effect on the two client protocols, against live servers on the same database: EWS
  SyncFolderItems / SyncFolderHierarchy (full sync, then a working delta), a pull subscription's
  stale watermark, EAS Sync / FolderSync (Status 3 / 9, SyncKey ``0``, a full resync that then
  settles -- no error loop), while another mailbox's clients on the same servers are not
  disturbed at all.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from email.message import EmailMessage
from pathlib import Path
from typing import NamedTuple
from xml.etree.ElementTree import Element

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin.cli import build_parser, main
from pyexchangeserver.delivery import deliver
from pyexchangeserver.eas.client import EasClient
from pyexchangeserver.eas.transport import build_eas_app
from pyexchangeserver.eas.wbxml import Element as EasElement
from pyexchangeserver.ews.client import EwsClient
from pyexchangeserver.ews.soap import NS_M, NS_T
from pyexchangeserver.ews.transport import build_ews_app
from pyexchangeserver.store import (
    Device,
    Folder,
    Item,
    Mailbox,
    SpecialFolder,
    SyncState,
    User,
    UserAddress,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    roll_sync_epoch,
    session_scope,
)

ALICE = "alice@example.com"
BOB = "bob@example.com"
ALIAS = "a.lias@example.org"


def _t(local: str) -> str:
    return f"{{{NS_T}}}{local}"


def _m(local: str) -> str:
    return f"{{{NS_M}}}{local}"


def _mail(to: str, subject: str) -> bytes:
    msg = EmailMessage()
    msg["From"] = "Sender <sender@example.net>"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = f"<{subject.replace(' ', '-')}@example.net>"
    msg.set_content(f"body of {subject}")
    return msg.as_bytes()


class Env(NamedTuple):
    url: str
    factory: sessionmaker[Session]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    """A database with alice (mail + an alias) and bob (mail), the admin CLI pointed at it."""
    url = f"sqlite+pysqlite:///{tmp_path / 'resync.db'}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    engine = create_db_engine(url)
    init_schema(engine)
    factory = create_session_factory(engine)
    with session_scope(factory) as session:
        alice = create_user(session, ALICE, "pw", display_name="Alice Example")
        bob = create_user(session, BOB, "pw", display_name="Bob Example")
        session.add(UserAddress(user_id=alice.id, address=ALIAS))
        for user, subjects in ((alice, ("First", "Second")), (bob, ("Bob's only",))):
            assert user.mailbox is not None
            for subject in subjects:
                deliver(session, user.mailbox, _mail(user.primary_address, subject))
    return Env(url, factory)


def _epoch(factory: sessionmaker[Session], address: str) -> str:
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == address))
        assert user is not None and user.mailbox is not None
        return user.mailbox.sync_epoch


def _reset(address: str) -> int:
    return main(["reset-sync", address])


# --------------------------------------------------------------------------- #
# The command
# --------------------------------------------------------------------------- #


def test_it_is_a_registered_subcommand() -> None:
    args = build_parser().parse_args(["reset-sync", ALICE])
    assert args.command == "reset-sync"
    assert args.address == ALICE


def test_it_rolls_only_the_named_mailboxs_epoch_and_says_so(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    alice_before, bob_before = _epoch(env.factory, ALICE), _epoch(env.factory, BOB)

    assert _reset(ALICE) == 0

    alice_after = _epoch(env.factory, ALICE)
    assert alice_after != alice_before
    assert len(alice_after) == 32 and alice_after.isalnum()  # the shape the tokens embed
    assert _epoch(env.factory, BOB) == bob_before  # nobody else's clients are disturbed
    out = capsys.readouterr().out
    assert ALICE in out
    assert f"{alice_before[:8]} -> {alice_after[:8]}" in out
    assert bob_before[:8] not in out
    # ... and what each protocol will do about it (IMAP is gone: no line for it).
    assert "EAS" in out and "EWS" in out
    assert "IMAP" not in out and "UIDVALIDITY" not in out


def test_it_reports_the_device_partnerships_it_will_reset(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    with session_scope(env.factory) as session:
        alice = session.scalar(select(User).where(User.primary_address == ALICE))
        assert alice is not None
        for device_id in ("IPHONE1", "IPAD2"):
            session.add(Device(user_id=alice.id, device_id=device_id, device_type="iPhone"))

    assert _reset(ALICE) == 0

    assert "2 device partnership(s)" in capsys.readouterr().out


@pytest.mark.parametrize(
    "spelling",
    ["ALICE@Example.COM", "  alice@example.com ", ALIAS, ALIAS.upper()],
    ids=["case", "spaces", "alias", "alias-case"],
)
def test_the_address_resolves_as_delivery_resolves_it(
    env: Env, capsys: pytest.CaptureFixture[str], spelling: str
) -> None:
    before = _epoch(env.factory, ALICE)

    assert _reset(spelling) == 0

    assert _epoch(env.factory, ALICE) != before
    assert f"reset sync for {ALICE}:" in capsys.readouterr().out  # the primary address is named


@pytest.mark.parametrize("address", ["nobody@example.com", "alice@elsewhere.example", "alice", ""])
def test_an_unknown_address_is_refused_and_nothing_is_written(
    env: Env, capsys: pytest.CaptureFixture[str], address: str
) -> None:
    before = (_epoch(env.factory, ALICE), _epoch(env.factory, BOB))

    assert _reset(address) == 1

    captured = capsys.readouterr()
    assert "no such user" in captured.err
    assert address in captured.err
    assert captured.out == ""
    assert (_epoch(env.factory, ALICE), _epoch(env.factory, BOB)) == before


def test_a_user_without_a_mailbox_is_refused(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    with session_scope(env.factory) as session:
        session.add(User(primary_address="boxless@example.com", password_hash="x"))

    assert _reset("boxless@example.com") == 1

    assert "no mailbox" in capsys.readouterr().err


def test_it_changes_the_epoch_and_nothing_else(env: Env) -> None:
    """No item, change number, folder, device partnership or sync state moves: the clients find
    out from their tokens, and the store is exactly what it was."""
    with session_scope(env.factory) as session:
        alice = session.scalar(select(User).where(User.primary_address == ALICE))
        assert alice is not None
        device = Device(user_id=alice.id, device_id="IPHONE1", device_type="iPhone")
        session.add(device)
        session.flush()
        session.add(SyncState(device_id=device.id, collection_key="hierarchy", sync_key="3.5.abc"))

    def snapshot() -> dict[str, object]:
        with session_scope(env.factory) as session:
            mailbox = session.scalar(
                select(Mailbox).join(User).where(User.primary_address == ALICE)
            )
            assert mailbox is not None
            return {
                "next_change_number": mailbox.next_change_number,
                "next_object_id": mailbox.next_object_id,
                "items": sorted(
                    (item.mid, item.change_number, item.subject)
                    for item in session.scalars(select(Item).where(Item.mailbox_id == mailbox.id))
                ),
                "folders": sorted(
                    (f.fid, f.change_number)
                    for f in session.scalars(select(Folder).where(Folder.mailbox_id == mailbox.id))
                ),
                "devices": session.scalar(select(func.count()).select_from(Device)),
                "states": sorted(
                    (s.collection_key, s.sync_key, s.watermark)
                    for s in session.scalars(select(SyncState))
                ),
            }

    before = snapshot()
    assert _reset(ALICE) == 0
    assert snapshot() == before


def test_every_roll_is_a_different_epoch(env: Env) -> None:
    seen = {_epoch(env.factory, ALICE)}
    for _ in range(25):
        assert _reset(ALICE) == 0
        epoch = _epoch(env.factory, ALICE)
        assert epoch not in seen
        seen.add(epoch)


def test_a_colliding_draw_is_redrawn(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fresh draw equal to the old epoch would leave every client's token valid; the roll draws
    again."""
    import pyexchangeserver.store.epoch as epoch_module

    with session_scope(env.factory) as session:
        user = session.scalar(select(User).where(User.primary_address == ALICE))
        assert user is not None and user.mailbox is not None
        old = user.mailbox.sync_epoch
        draws = iter([old, old, "abcdef12" + "3" * 24])

        class _Uuid:
            def __init__(self, hex_: str) -> None:
                self.hex = hex_

        monkeypatch.setattr(epoch_module, "uuid4", lambda: _Uuid(next(draws)))
        previous, new = roll_sync_epoch(session, user.mailbox)

    assert previous == old
    assert new == "abcdef12" + "3" * 24


# --------------------------------------------------------------------------- #
# What the clients of the mailbox do about it (live servers on the same database)
# --------------------------------------------------------------------------- #


class Live(NamedTuple):
    factory: sessionmaker[Session]
    ews: TestClient
    eas: TestClient


@pytest_asyncio.fixture
async def live(env: Env) -> AsyncIterator[Live]:
    ews = TestClient(TestServer(build_ews_app(env.factory)))
    eas = TestClient(TestServer(build_eas_app(env.factory)))
    await ews.start_server()
    await eas.start_server()
    try:
        yield Live(env.factory, ews, eas)
    finally:
        await ews.close()
        await eas.close()


def _ews(live: Live, user: str = ALICE) -> EwsClient:
    return EwsClient(live.ews, username=user, password="pw")


def _eas(live: Live, user: str = ALICE) -> EasClient:
    return EasClient(live.eas, username=user, password="pw")


async def _reset_while_serving(address: str = ALICE) -> int:
    """Run the command in a worker thread, as a second process would: the servers hold the
    database open (WAL) and keep answering."""
    return await asyncio.to_thread(_reset, address)


def _subjects(message: Element, tag: str) -> list[str]:
    """The subjects of the ``tag`` (Create / Update) items of a SyncFolderItems message."""
    return sorted(
        item.findtext(_t("Subject")) or ""
        for change in message.findall(f"{_m('Changes')}/{_t(tag)}")
        for item in change
    )


def _sync_state(message: Element) -> str:
    return message.findtext(_m("SyncState")) or ""


def _folder_names(message: Element, tag: str) -> list[str]:
    return sorted(
        folder.findtext(_t("DisplayName")) or ""
        for change in message.findall(f"{_m('Changes')}/{_t(tag)}")
        for folder in change
    )


async def test_ews_sync_folder_items_starts_over_and_then_resumes(live: Live) -> None:
    client = _ews(live)
    (first,) = await client.sync_folder_items("inbox")
    assert _subjects(first, "Create") == ["First", "Second"]
    state = _sync_state(first)
    (quiet,) = await client.sync_folder_items("inbox", state)
    assert _subjects(quiet, "Create") == [] and _subjects(quiet, "Update") == []
    state = _sync_state(quiet)

    assert await _reset_while_serving() == 0

    # The old SyncState is a token of another epoch: a full sync from zero, every item a Create.
    (again,) = await client.sync_folder_items("inbox", state)
    assert again.get("ResponseClass") == "Success"
    assert _subjects(again, "Create") == ["First", "Second"]
    assert _subjects(again, "Update") == []
    assert again.findtext(_m("IncludesLastItemInRange")) == "true"
    new_state = _sync_state(again)
    assert new_state and new_state != state
    # ... and the new state is a working delta, not a loop: nothing more, then a real change.
    (settled,) = await client.sync_folder_items("inbox", new_state)
    assert _subjects(settled, "Create") == []
    with session_scope(live.factory) as session:
        mailbox = session.scalar(select(Mailbox).join(User).where(User.primary_address == ALICE))
        assert mailbox is not None
        deliver(session, mailbox, _mail(ALICE, "Third"))
    (delta,) = await client.sync_folder_items("inbox", _sync_state(settled))
    assert _subjects(delta, "Create") == ["Third"]


async def test_ews_sync_folder_hierarchy_starts_over_and_then_resumes(live: Live) -> None:
    client = _ews(live)
    (first,) = await client.sync_folder_hierarchy()
    everything = _folder_names(first, "Create")
    assert "Inbox" in everything and "Calendar" in everything
    state = _sync_state(first)
    (quiet,) = await client.sync_folder_hierarchy(state)
    assert _folder_names(quiet, "Create") == []

    assert await _reset_while_serving() == 0

    (again,) = await client.sync_folder_hierarchy(state)
    assert again.get("ResponseClass") == "Success"
    assert _folder_names(again, "Create") == everything  # the client's folders, all re-sent
    assert _folder_names(again, "Delete") == []
    (settled,) = await client.sync_folder_hierarchy(_sync_state(again))
    assert _folder_names(settled, "Create") == [] and _folder_names(settled, "Update") == []


async def test_ews_a_state_that_was_never_ours_is_still_invalid(live: Live) -> None:
    """The roll makes OLD tokens start over; it does not make garbage acceptable."""
    assert await _reset_while_serving() == 0
    (garbage,) = await _ews(live).sync_folder_items("inbox", "not-a-sync-state")
    assert garbage.findtext(_m("ResponseCode")) == "ErrorInvalidSyncStateData"


async def test_ews_a_pull_subscriptions_old_watermark_is_refused_and_a_new_one_works(
    live: Live,
) -> None:
    client = _ews(live)
    subscribe = (
        '<m:Subscribe><m:PullSubscriptionRequest SubscribeToAllFolders="true">'
        "<t:EventTypes><t:EventType>NewMailEvent</t:EventType></t:EventTypes>"
        "<t:Timeout>10</t:Timeout></m:PullSubscriptionRequest></m:Subscribe>"
    )

    def parsed(response: Element) -> tuple[str, str]:
        message = response.find(f".//{_m('SubscribeResponseMessage')}")
        assert message is not None
        return (
            message.findtext(_m("SubscriptionId")) or "",
            message.findtext(_m("Watermark")) or "",
        )

    subscription, watermark = parsed(await client.call(subscribe))

    async def get_events(sub: str, mark: str) -> str:
        response = await client.call(
            f"<m:GetEvents><m:SubscriptionId>{sub}</m:SubscriptionId>"
            f"<m:Watermark>{mark}</m:Watermark></m:GetEvents>"
        )
        message = response.find(f".//{_m('GetEventsResponseMessage')}")
        assert message is not None
        return message.findtext(_m("ResponseCode")) or ""

    assert await get_events(subscription, watermark) == "NoError"
    assert await _reset_while_serving() == 0

    assert await get_events(subscription, watermark) == "ErrorInvalidWatermark"
    # The client's remedy is the ordinary one: subscribe again.
    fresh_subscription, fresh_watermark = parsed(await client.call(subscribe))
    assert await get_events(fresh_subscription, fresh_watermark) == "NoError"


def _text(element: EasElement, tag: str) -> str:
    node = element.find(tag)
    assert node is not None and node.text is not None, f"missing <{tag}>"
    return node.text


def _adds(collection: EasElement) -> list[str]:
    commands = collection.find("Commands")
    if commands is None:
        return []
    return sorted(
        _text(data, "Subject")
        for add in commands.children
        if add.tag == "Add"
        for data in [add.find("ApplicationData")]
        if data is not None
    )


def _inbox_fid(factory: sessionmaker[Session], address: str = ALICE) -> str:
    with session_scope(factory) as session:
        folder = session.scalar(
            select(Folder)
            .join(Mailbox)
            .join(User, Mailbox.owner_user_id == User.id)
            .where(
                User.primary_address == address, Folder.special_role == SpecialFolder.INBOX.value
            )
        )
        assert folder is not None
        return str(folder.fid)


async def test_eas_sync_and_foldersync_re_prime_and_settle(live: Live) -> None:
    client = _eas(live)
    fid = _inbox_fid(live.factory)
    folders = await client.folder_sync("0")
    assert _text(folders, "Status") == "1"
    folder_key = _text(folders, "SyncKey")
    primed = await client.sync(fid, "0")
    first = await client.sync(fid, _text(primed, "SyncKey"))
    assert _adds(first) == ["First", "Second"]
    cached_key = _text(first, "SyncKey")
    live_poll = await client.sync_poll(fid, cached_key)  # a live key: an ordinary quiet poll
    assert live_poll is None or _text(live_poll, "Status") == "1"

    assert await _reset_while_serving() == 0

    # 1. The cached item key is invalid (Status 3, "start from 0"), never silence: the device is
    #    told to start over, not left holding a key that answers an empty body forever.
    stale = await client.sync_poll(fid, cached_key)
    assert stale is not None
    assert _text(stale, "Status") == "3"
    assert _text(stale, "SyncKey") == "0"
    # 2. It re-primes, and the full set comes back.
    reprimed = await client.sync(fid, "0")
    assert _text(reprimed, "Status") == "1"
    everything = await client.sync(fid, _text(reprimed, "SyncKey"))
    assert _text(everything, "Status") == "1"
    assert _adds(everything) == ["First", "Second"]
    # 3. And that settles: the next sync under the new key is an ordinary one, not another reset.
    settled = await client.sync_poll(fid, _text(everything, "SyncKey"))
    assert settled is None or (_text(settled, "Status") == "1" and _adds(settled) == [])

    # The folder hierarchy goes the same way: Status 9, key 0, all folders again, then quiet.
    stale_folders = await client.folder_sync(folder_key)
    assert _text(stale_folders, "Status") == "9"
    refolders = await client.folder_sync("0")
    assert _text(refolders, "Status") == "1"
    assert int(_text(_child(refolders, "Changes"), "Count")) > 5
    quiet = await client.folder_sync(_text(refolders, "SyncKey"))
    assert _text(quiet, "Status") == "1"
    assert _text(_child(quiet, "Changes"), "Count") == "0"


def _child(element: EasElement, tag: str) -> EasElement:
    node = element.find(tag)
    assert node is not None, f"missing <{tag}>"
    return node


async def test_the_other_mailboxes_clients_are_not_disturbed(live: Live) -> None:
    """One mailbox's reset is invisible to its neighbours -- EAS and EWS alike."""
    bob_eas, bob_ews = _eas(live, BOB), _ews(live, BOB)
    bob_fid = _inbox_fid(live.factory, BOB)
    primed = await bob_eas.sync(bob_fid, "0")
    bob_key = _text(await bob_eas.sync(bob_fid, _text(primed, "SyncKey")), "SyncKey")
    (bob_items,) = await bob_ews.sync_folder_items("inbox")
    bob_state = _sync_state(bob_items)

    assert await _reset_while_serving(ALICE) == 0

    still = await bob_eas.sync_poll(bob_fid, bob_key)
    assert still is None or _text(still, "Status") == "1"  # not 3: his key is good
    (resumed,) = await bob_ews.sync_folder_items("inbox", bob_state)
    assert _subjects(resumed, "Create") == []  # a delta from where he was, not a full sync


async def test_a_second_reset_starts_the_clients_over_once_more(live: Live) -> None:
    """The command is repeatable: each run is another start-over, never a wedge."""
    client = _ews(live)
    (first,) = await client.sync_folder_items("inbox")
    assert await _reset_while_serving() == 0
    (second,) = await client.sync_folder_items("inbox", _sync_state(first))
    assert _subjects(second, "Create") == ["First", "Second"]
    assert await _reset_while_serving() == 0
    (third,) = await client.sync_folder_items("inbox", _sync_state(second))
    assert _subjects(third, "Create") == ["First", "Second"]


def test_all_rolls_every_mailbox_after_a_restore(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    """A restored database keeps its old epochs: one command makes every client start over."""
    before = {a: _epoch(env.factory, a) for a in (ALICE, BOB)}

    assert main(["reset-sync", "--all"]) == 0

    for address, old in before.items():
        assert _epoch(env.factory, address) != old
    out = capsys.readouterr().out
    assert ALICE in out and BOB in out


def test_all_and_an_address_together_are_refused(env: Env) -> None:
    with pytest.raises(SystemExit):
        main(["reset-sync", "--all", ALICE])
    with pytest.raises(SystemExit):
        main(["reset-sync"])
