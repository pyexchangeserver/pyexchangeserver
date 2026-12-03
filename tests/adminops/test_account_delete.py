"""Reset, disable, enable and delete of an account (adminops.accounts and the CLI)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.admin import cli
from pyexchangeserver.adminops import accounts, roles
from pyexchangeserver.adminops.accounts import AccountError
from pyexchangeserver.adminops.audit import Actor
from pyexchangeserver.delivery import deliver
from pyexchangeserver.security import hash_password
from pyexchangeserver.store import (
    Attachment,
    DelegateGrant,
    Device,
    Folder,
    InboxRule,
    Item,
    ItemProperty,
    Mailbox,
    OutboundMessage,
    OutboundState,
    SyncClientAdd,
    SyncState,
    User,
    UserAddress,
    WebSession,
    add_alias,
    blobstore,
    create_user,
    session_scope,
    set_delegate,
)
from pyexchangeserver.store.models import AdminAudit, Blob, FolderPermission, MailDomain

BOSS = Actor(address="boss@x.test", id=1000, ip="192.0.2.7")
PW = "purple-otter-lamp-92"


@pytest.fixture
def world(factory: sessionmaker[Session]) -> dict[str, int]:
    """boss (active admin), victim (disabled later), friend; mail, an attachment, a device..."""
    ids: dict[str, int] = {}
    with session_scope(factory) as s:
        s.add(MailDomain(name="x.test"))
        for name in ("boss", "victim", "friend"):
            user = create_user(s, f"{name}@x.test", PW)
            s.flush()
            ids[name] = user.id
        boss = s.get(User, ids["boss"])
        assert boss is not None
        boss.is_admin = True
    return ids


def _mail(attachment: bytes | None = None, subject: str = "hi") -> bytes:
    message = EmailMessage()
    message["From"] = "z@elsewhere.test"
    message["To"] = "victim@x.test"
    message["Subject"] = subject
    message["Message-ID"] = f"<{subject}-{len(subject)}@t.test>"
    message.set_content("body " + subject)
    if attachment is not None:
        message.add_attachment(
            attachment, maintype="application", subtype="octet-stream", filename="a.bin"
        )
    return message.as_bytes()


def _populate(factory: sessionmaker[Session], ids: dict[str, int]) -> None:
    with session_scope(factory) as s:
        victim = s.get(User, ids["victim"])
        friend = s.get(User, ids["friend"])
        assert victim is not None and friend is not None
        assert victim.mailbox is not None and friend.mailbox is not None
        add_alias(s, victim, "v2@x.test")
        shared = b"shared-attachment-bytes" * 50
        for n in range(7):
            deliver(s, victim.mailbox, _mail(shared, subject=f"m{n}"), hooks=False)
        deliver(s, victim.mailbox, _mail(b"only-victim" * 30, subject="solo"), hooks=False)
        deliver(s, friend.mailbox, _mail(shared, subject="f0"), hooks=False)  # same blob, 2 owners
        device = Device(user_id=victim.id, device_id="PHONE1")
        s.add(device)
        s.flush()
        s.add(SyncState(device_id=device.id, collection_key="5"))
        s.add(SyncClientAdd(device_id=device.id, collection_key="5", client_id="c", server_mid=1))
        set_delegate(s, victim.mailbox, friend)  # friend may act on victim's mailbox
        set_delegate(s, friend.mailbox, victim)  # victim may act on friend's mailbox
        s.add(
            InboxRule(
                mailbox_id=victim.mailbox.id,
                rule_id="r1",
                display_name="r",
                conditions_json="{}",
                actions_json="[]",
            )
        )
        s.add(
            OutboundMessage(
                mailbox_id=victim.mailbox.id,
                device_id=device.id,
                envelope_from="victim@x.test",
                envelope_to=json.dumps(["z@elsewhere.test"]),
                mime_blob=_mail(b"queued-attachment" * 40, subject="queued"),
                state=OutboundState.QUEUED,
                next_attempt_at=datetime.now(UTC) + timedelta(hours=1),  # waiting out a back-off
            )
        )
        s.add(WebSession(**_session_args(victim.id)))
        folder = s.scalar(select(Folder).where(Folder.mailbox_id == friend.mailbox.id))
        assert folder is not None
        s.add(
            FolderPermission(folder_id=folder.id, grantee="victim@x.test", access_rights="Reviewer")
        )


def _session_args(user_id: int) -> dict[str, object]:
    now = datetime.now(UTC)
    return {
        "id_hash": f"h{user_id}" * 8,
        "user_id": user_id,
        "csrf_secret": "s",
        "pw_fp": "fp",
        "created_at": now,
        "last_seen_at": now,
        "expires_at": now.replace(year=now.year + 1),
    }


def _disable(factory: sessionmaker[Session], ids: dict[str, int], name: str = "victim") -> None:
    with session_scope(factory) as s:
        user = s.get(User, ids[name])
        assert user is not None
        accounts.disable_user(s, user, actor=BOSS)


def _counts(factory: sessionmaker[Session]) -> dict[str, int]:
    with session_scope(factory) as s:
        return {
            m.__name__: s.scalar(select(func.count()).select_from(m)) or 0
            for m in (Item, Attachment, ItemProperty, Device, SyncState, DelegateGrant, InboxRule)
        }


# ---- refusals ---------------------------------------------------------------------------------


def test_delete_needs_a_disabled_account_and_the_exact_address(
    factory: sessionmaker[Session], world: dict[str, int]
) -> None:
    _populate(factory, world)
    before = _counts(factory)
    with pytest.raises(AccountError, match="Disable the account first"):
        accounts.delete_user(factory, world["victim"], confirm_address="victim@x.test", actor=BOSS)
    _disable(factory, world)
    for typed in ("", "VICTIM@x.test", " victim@x.test", "victim@x.test ", "v2@x.test", "vic"):
        with pytest.raises(AccountError, match="letter for letter"):
            accounts.delete_user(factory, world["victim"], confirm_address=typed, actor=BOSS)
    assert _counts(factory) == before  # nothing was touched
    with session_scope(factory) as s:
        assert not s.scalars(select(AdminAudit.id).where(AdminAudit.action == "user-delete")).all()


def test_nobody_deletes_or_disables_or_resets_their_own_account(
    factory: sessionmaker[Session], world: dict[str, int]
) -> None:
    me = Actor(address="victim@x.test", id=world["victim"])
    with session_scope(factory) as s:
        victim = s.get(User, world["victim"])
        assert victim is not None
        with pytest.raises(AccountError, match="your own"):
            accounts.disable_user(s, victim, actor=me)
        with pytest.raises(AccountError, match="your own"):
            accounts.reset_password(s, victim, hash_password(PW + "x"), actor=me)
        victim.is_active = False
    with pytest.raises(AccountError, match="your own"):
        accounts.delete_user(factory, world["victim"], confirm_address="victim@x.test", actor=me)


def test_the_last_active_admin_cannot_be_disabled_or_deleted(
    factory: sessionmaker[Session], world: dict[str, int]
) -> None:
    other = Actor(address="friend@x.test", id=world["friend"])
    with session_scope(factory) as s:
        boss = s.get(User, world["boss"])
        assert boss is not None
        with pytest.raises(roles.LastAdminError):
            accounts.disable_user(s, boss, actor=other)
        assert boss.is_active
    with session_scope(factory) as s:  # a disabled admin that is the only one: not deletable
        boss = s.get(User, world["boss"])
        assert boss is not None
        boss.is_active = False
    with pytest.raises(roles.LastAdminError):
        accounts.delete_user(factory, world["boss"], confirm_address="boss@x.test", actor=other)
    with session_scope(factory) as s:
        assert s.get(User, world["boss"]) is not None
        # with a second active admin it is allowed
        friend = s.get(User, world["friend"])
        assert friend is not None
        friend.is_admin = True
    accounts.delete_user(factory, world["boss"], confirm_address="boss@x.test", actor=other)


@pytest.mark.parametrize("minutes_ago", [None, 1])
def test_a_message_the_relay_has_right_now_stops_the_delete(
    factory: sessionmaker[Session], world: dict[str, int], minutes_ago: int | None
) -> None:
    """No code sets SENDING, so the old guard protected nothing. A queued row that is due
    (``next_attempt_at`` empty or past) is the relay's: it is being sent, or will be within
    seconds."""
    _populate(factory, world)
    _disable(factory, world)
    with session_scope(factory) as s:
        row = s.scalar(select(OutboundMessage))
        assert row is not None
        row.state = OutboundState.QUEUED
        row.next_attempt_at = (
            None if minutes_ago is None else datetime.now(UTC) - timedelta(minutes=minutes_ago)
        )
    with pytest.raises(AccountError, match="being sent"):
        accounts.delete_user(factory, world["victim"], confirm_address="victim@x.test", actor=BOSS)
    with session_scope(factory) as s:
        assert s.get(User, world["victim"]) is not None
        assert (s.scalar(select(func.count()).select_from(Item)) or 0) >= 8  # nothing removed


def test_a_message_waiting_out_a_back_off_does_not_stop_the_delete(
    factory: sessionmaker[Session], world: dict[str, int]
) -> None:
    _populate(factory, world)
    _disable(factory, world)
    accounts.delete_user(factory, world["victim"], confirm_address="victim@x.test", actor=BOSS)
    with session_scope(factory) as s:
        assert s.get(User, world["victim"]) is None


def test_mail_that_arrives_during_the_delete_goes_with_the_rest(
    factory: sessionmaker[Session], world: dict[str, int]
) -> None:
    """A disabled account still receives. A delivery after the last batch used to make the
    final transaction fail at the folder rows, with the account's mail already gone."""
    _populate(factory, world)
    _disable(factory, world)
    with session_scope(factory) as s:
        victim_mailbox = s.scalar(
            select(Mailbox.id).where(Mailbox.owner_user_id == world["victim"])
        )
    late = {"done": False}

    def deliver_late(line: str) -> None:
        done, _, total = line.split()[1].partition("/")
        if not late["done"] and done == total:
            late["done"] = True
            with session_scope(factory) as s:
                victim = s.get(User, world["victim"])
                assert victim is not None and victim.mailbox is not None
                deliver(s, victim.mailbox, _mail(b"late" * 50, subject="late"), hooks=False)

    result = accounts.delete_user(
        factory,
        world["victim"],
        confirm_address="victim@x.test",
        actor=BOSS,
        batch_size=3,
        progress=deliver_late,
    )
    assert late["done"]
    with session_scope(factory) as s:
        assert s.get(User, world["victim"]) is None
        assert s.scalar(select(Mailbox.id).where(Mailbox.id == victim_mailbox)) is None
        assert s.scalar(select(Item.id).where(Item.subject == "late")) is None
        row = s.scalar(select(AdminAudit).where(AdminAudit.action == "user-delete"))
        assert row is not None
    assert result.items >= 9  # the late item is counted with the rest


# ---- the delete of a populated mailbox --------------------------------------------------------


def test_deleting_a_populated_mailbox_leaves_the_blob_store_clean_and_the_rest_alone(
    factory: sessionmaker[Session], world: dict[str, int]
) -> None:
    _populate(factory, world)
    with session_scope(factory) as s:
        friend = s.get(User, world["friend"])
        assert friend is not None and friend.mailbox is not None
        friend_items = s.scalar(
            select(func.count()).select_from(Item).where(Item.mailbox_id == friend.mailbox.id)
        )
    _disable(factory, world)
    with session_scope(factory) as s:  # a session that appeared after the disable
        s.add(WebSession(**_session_args(world["victim"])))
    lines: list[str] = []
    result = accounts.delete_user(
        factory,
        world["victim"],
        confirm_address="victim@x.test",
        actor=BOSS,
        batch_size=3,  # several short transactions
        progress=lines.append,
    )
    assert result.items >= 8 and result.devices == 1 and result.rules == 1
    assert result.delegates == 2 and result.queue_rows == 1 and result.unsent == 1
    assert result.web_sessions == 1 and result.aliases == 1
    assert len(lines) >= 3
    with session_scope(factory) as s:
        assert s.get(User, world["victim"]) is None
        assert s.scalar(select(UserAddress.id)) is None
        assert s.scalar(select(Device.id)) is None and s.scalar(select(SyncState.id)) is None
        assert s.scalar(select(SyncClientAdd.id)) is None
        assert s.scalar(select(DelegateGrant.id)) is None and s.scalar(select(InboxRule.id)) is None
        assert (
            s.scalar(select(OutboundMessage.id)) is None
            and s.scalar(select(WebSession.id_hash)) is None
        )
        assert s.scalar(select(FolderPermission.id)) is None  # the grant to the deleted address
        friend = s.get(User, world["friend"])
        assert friend is not None and friend.mailbox is not None
        assert (
            s.scalar(
                select(func.count()).select_from(Item).where(Item.mailbox_id == friend.mailbox.id)
            )
            == friend_items
        )
        assert s.scalar(select(func.count()).select_from(Mailbox)) == 2
        # the blob the friend's copy still uses is kept, the others are garbage, none is miscounted
        report = blobstore.audit(s, deep=True)
        assert report.ok, report.lines()
        assert (s.scalar(select(func.count()).select_from(Blob).where(Blob.refs > 0)) or 0) > 0
        rows = s.scalars(select(AdminAudit).where(AdminAudit.action == "user-delete")).all()
        assert len(rows) == 1 and rows[0].target == "victim@x.test"
        assert json.loads(rows[0].detail)["items"] == result.items
    # a second delete finds nothing
    with pytest.raises(AccountError, match="does not exist"):
        accounts.delete_user(factory, world["victim"], confirm_address="victim@x.test", actor=BOSS)


def test_the_address_of_a_deleted_account_can_be_used_again(
    factory: sessionmaker[Session], world: dict[str, int]
) -> None:
    _disable(factory, world)
    accounts.delete_user(factory, world["victim"], confirm_address="victim@x.test", actor=BOSS)
    with session_scope(factory) as s:
        again = accounts.create_account(s, address="victim@x.test", kind="User", password=PW)
        assert again.id != world["victim"]


# ---- password, disable, enable ----------------------------------------------------------------


def test_a_reset_sets_the_hash_ends_sessions_and_tells_the_user_who_did_it(
    factory: sessionmaker[Session], world: dict[str, int]
) -> None:
    from pyexchangeserver import security

    new = "tidy-walrus-ladder-41"
    with session_scope(factory) as s:
        s.add(WebSession(**_session_args(world["victim"])))
    with session_scope(factory) as s:
        victim = s.get(User, world["victim"])
        assert victim is not None
        ended = accounts.reset_password(s, victim, hash_password(new), actor=BOSS)
        assert ended == 1
    with session_scope(factory) as s:
        victim = s.get(User, world["victim"])
        assert victim is not None and security.verify_password(victim.password_hash, new)
        assert s.scalar(select(WebSession.id_hash)) is None
        assert victim.mailbox is not None
        subjects = [
            i.subject for i in s.scalars(select(Item).where(Item.mailbox_id == victim.mailbox.id))
        ]
        assert subjects == ["Your password was reset by an administrator"]
        item = s.scalar(select(Item).where(Item.mailbox_id == victim.mailbox.id))
        assert item is not None
        raw = bytes(item.mime_blob or b"")
        assert b"boss@x.test" in raw and new.encode() not in raw
        row = s.scalar(select(AdminAudit).where(AdminAudit.action == "user-password-reset"))
        assert row is not None and new not in row.detail and row.actor == "boss@x.test"


def test_disable_ends_sessions_keeps_mail_flowing_and_enable_undoes_it(
    factory: sessionmaker[Session], world: dict[str, int]
) -> None:
    with session_scope(factory) as s:
        s.add(WebSession(**_session_args(world["victim"])))
    with session_scope(factory) as s:
        victim = s.get(User, world["victim"])
        assert victim is not None
        assert accounts.disable_user(s, victim, actor=BOSS) is True
        assert accounts.disable_user(s, victim, actor=BOSS) is False
    with session_scope(factory) as s:
        victim = s.get(User, world["victim"])
        assert victim is not None and not victim.is_active
        assert s.scalar(select(WebSession.id_hash)) is None
        assert victim.mailbox is not None
        deliver(s, victim.mailbox, _mail(subject="still arrives"), hooks=False)  # no refusal
        assert accounts.enable_user(s, victim, actor=BOSS) is True
        assert accounts.enable_user(s, victim, actor=BOSS) is False
        actions = s.scalars(select(AdminAudit.action).order_by(AdminAudit.id)).all()
        assert actions == ["user-disable", "user-enable"]


# ---- the CLI ----------------------------------------------------------------------------------


def test_the_cli_disables_enables_and_deletes_through_the_same_functions(
    factory: sessionmaker[Session],
    world: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", str(factory.kw["bind"].url))
    assert cli.main(["delete-user", "victim@x.test", "--confirm", "victim@x.test"]) == 1
    assert "Disable the account first" in capsys.readouterr().err
    assert cli.main(["disable-user", "victim@x.test"]) == 0
    assert "is disabled" in capsys.readouterr().out
    assert cli.main(["disable-user", "nobody@x.test"]) == 1
    assert cli.main(["enable-user", "victim@x.test"]) == 0
    assert cli.main(["enable-user", "victim@x.test"]) == 0
    assert "not disabled" in capsys.readouterr().out
    assert cli.main(["disable-user", "boss@x.test"]) == 1  # the last admin
    assert "last active admin" in capsys.readouterr().err
    assert cli.main(["disable-user", "victim@x.test"]) == 0
    capsys.readouterr()
    assert cli.main(["delete-user", "victim@x.test", "--confirm", "Victim@x.test"]) == 1
    assert cli.main(["delete-user", "victim@x.test", "--confirm", "victim@x.test"]) == 0
    assert "deleted victim@x.test" in capsys.readouterr().out
    with session_scope(factory) as s:
        assert s.get(User, world["victim"]) is None
        rows = s.scalars(select(AdminAudit).order_by(AdminAudit.id)).all()
        assert [r.action for r in rows][-1] == "user-delete" and rows[-1].actor == "cli"
