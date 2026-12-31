"""Tests for the pyexchange-admin CLI."""

from __future__ import annotations

import email
import email.policy
import io
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from email.message import EmailMessage
from pathlib import Path

import pytest
from sqlalchemy import select

from alert_service import AlertService, alert_service
from pyexchangeserver.admin.cli import main
from pyexchangeserver.adminops import notices, pushhook
from pyexchangeserver.store import (
    Device,
    Item,
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    SyncState,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.models import WebTotp
from pyexchangeserver.store.service import folder_by_role


@pytest.fixture
def db_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    url = f"sqlite+pysqlite:///{tmp_path / 'cli.db'}"
    monkeypatch.setenv("PYEXCHANGE_DATABASE_URL", url)
    return url


def _seed_devices(db_url: str, address: str, *device_ids: str) -> None:
    """Create device partnerships (each with one sync state) for the user."""
    factory = create_session_factory(create_db_engine(db_url))
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == address))
        assert user is not None
        for device_id in device_ids:
            device = Device(user_id=user.id, device_id=device_id, device_type="TestClient")
            session.add(device)
            session.flush()
            session.add(SyncState(device_id=device.id, collection_key="hierarchy", sync_key="3"))


def _device_and_state_counts(db_url: str) -> tuple[int, int]:
    factory = create_session_factory(create_db_engine(db_url))
    with session_scope(factory) as session:
        devices = session.scalars(select(Device)).all()
        states = session.scalars(select(SyncState)).all()
        return len(devices), len(states)


def test_add_user_then_list(db_env: str, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["add-user", "alice@example.com", "--password", "pw", "--display-name", "Alice"])
    assert rc == 0
    assert "created user alice@example.com" in capsys.readouterr().out

    rc = main(["list-users"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "alice@example.com" in out
    assert "Alice" in out


def test_add_room_mailbox_is_resource(db_env: str, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["add-user", "room1@example.com", "--mailbox-type", "Room", "--password", "pw"])
    assert rc == 0
    assert "created room room1@example.com" in capsys.readouterr().out

    factory = create_session_factory(create_db_engine(db_env))
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == "room1@example.com"))
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        assert mailbox.mailbox_type == "Room"
        assert mailbox.is_resource is True


def test_add_user_defaults_to_non_resource_mailbox(db_env: str) -> None:
    assert main(["add-user", "person@example.com", "--password", "pw"]) == 0
    factory = create_session_factory(create_db_engine(db_env))
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == "person@example.com"))
        assert user is not None
        mailbox = session.scalar(select(Mailbox).where(Mailbox.owner_user_id == user.id))
        assert mailbox is not None
        assert mailbox.mailbox_type == "User"
        assert mailbox.is_resource is False


def test_add_room_rejects_unknown_mailbox_type(db_env: str) -> None:
    # argparse rejects an out-of-choices --mailbox-type with a SystemExit(2).
    with pytest.raises(SystemExit):
        main(["add-user", "x@example.com", "--mailbox-type", "Bogus", "--password", "pw"])


def test_set_password_unknown_user(db_env: str) -> None:
    main(["init-db"])
    rc = main(["set-password", "ghost@example.com", "--password", "x"])
    assert rc == 1


def test_add_duplicate_user_raises(db_env: str) -> None:
    main(["add-user", "bob@example.com", "--password", "pw"])
    with pytest.raises(ValueError, match="already exists"):
        main(["add-user", "bob@example.com", "--password", "pw"])


# --------------------------------------------------------------------------- #
# remove-device
# --------------------------------------------------------------------------- #


def test_remove_device_all(db_env: str, capsys: pytest.CaptureFixture[str]) -> None:
    main(["add-user", "carol@example.com", "--password", "pw"])
    _seed_devices(db_env, "carol@example.com", "DEV1", "DEV2")

    rc = main(["remove-device", "carol@example.com"])
    assert rc == 0
    assert "removed 2 device partnership(s) (all devices)" in capsys.readouterr().out
    assert _device_and_state_counts(db_env) == (0, 0)  # sync state cascades


def test_remove_device_by_id_leaves_others(db_env: str, capsys: pytest.CaptureFixture[str]) -> None:
    main(["add-user", "carol@example.com", "--password", "pw"])
    _seed_devices(db_env, "carol@example.com", "DEV1", "DEV2")

    rc = main(["remove-device", "carol@example.com", "--device-id", "DEV1"])
    assert rc == 0
    assert "removed 1 device partnership(s) (device 'DEV1')" in capsys.readouterr().out
    assert _device_and_state_counts(db_env) == (1, 1)


def test_remove_device_detaches_queued_outbound_mail(
    db_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    # OutboundMessage.device_id is an FK with no ON DELETE; removal must
    # detach queued mail (device_id -> NULL), not trip the constraint or
    # drop the message.
    main(["add-user", "carol@example.com", "--password", "pw"])
    _seed_devices(db_env, "carol@example.com", "DEV1")
    factory = create_session_factory(create_db_engine(db_env))
    with session_scope(factory) as session:
        device = session.scalar(select(Device))
        assert device is not None
        session.add(
            OutboundMessage(
                device_id=device.id,
                client_id="client-1",
                envelope_from="carol@example.com",
                envelope_to='["dave@example.com"]',
                mime_blob=b"From: carol@example.com\r\n\r\nqueued",
            )
        )

    rc = main(["remove-device", "carol@example.com"])
    assert rc == 0
    assert "removed 1 device partnership(s)" in capsys.readouterr().out
    assert _device_and_state_counts(db_env) == (0, 0)
    with session_scope(factory) as session:
        message = session.scalar(select(OutboundMessage))
        assert message is not None  # the queued mail survives...
        assert message.device_id is None  # ...detached from the partnership


def test_remove_device_none_is_success(db_env: str, capsys: pytest.CaptureFixture[str]) -> None:
    # The stock SUT script returns true with zero devices; the CLI matches.
    main(["add-user", "carol@example.com", "--password", "pw"])
    rc = main(["remove-device", "carol@example.com"])
    assert rc == 0
    assert "removed 0 device partnership(s)" in capsys.readouterr().out


def test_remove_device_unknown_user(db_env: str, capsys: pytest.CaptureFixture[str]) -> None:
    main(["init-db"])
    rc = main(["remove-device", "ghost@example.com"])
    assert rc == 1
    assert "no such user" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# get-/set-folder-permission
# --------------------------------------------------------------------------- #


def test_get_folder_permission_implicit_defaults(
    db_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["add-user", "dave@example.com", "--password", "pw"])
    capsys.readouterr()

    # Calendar's Default principal sees free/busy out of the box...
    rc = main(["get-folder-permission", "dave@example.com"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "AvailabilityOnly"

    # ...every other folder (and any named grantee) starts at None.
    rc = main(["get-folder-permission", "dave@example.com", "--folder", "inbox"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "None"
    rc = main(["get-folder-permission", "dave@example.com", "--grantee", "eve@example.com"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "None"


def test_get_folder_permission_unknown_user(db_env: str) -> None:
    main(["init-db"])
    assert main(["get-folder-permission", "ghost@example.com"]) == 1


def test_set_folder_permission_roundtrip_s13_shape(
    db_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The exact MS-ASCMD S13/TC21 sequence: read, set None, read, restore."""
    main(["add-user", "dave@example.com", "--password", "pw"])
    capsys.readouterr()

    main(["get-folder-permission", "dave@example.com"])
    original = capsys.readouterr().out.strip()
    assert original  # the caller asserts non-empty

    assert main(["set-folder-permission", "dave@example.com", "None"]) == 0
    capsys.readouterr()
    main(["get-folder-permission", "dave@example.com"])
    assert capsys.readouterr().out.strip() == "None"

    assert main(["set-folder-permission", "dave@example.com", original]) == 0
    capsys.readouterr()
    main(["get-folder-permission", "dave@example.com"])
    assert capsys.readouterr().out.strip() == original


def test_set_folder_permission_grantees_independent(
    db_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["add-user", "dave@example.com", "--password", "pw"])
    # Case-insensitive inputs; grantee addresses canonicalize to lowercase.
    main(["set-folder-permission", "dave@example.com", "reviewer", "--grantee", "Eve@Example.com"])
    capsys.readouterr()

    main(["get-folder-permission", "dave@example.com", "--grantee", "eve@example.com"])
    assert capsys.readouterr().out.strip() == "Reviewer"
    main(["get-folder-permission", "dave@example.com"])  # Default principal untouched
    assert capsys.readouterr().out.strip() == "AvailabilityOnly"


def test_set_folder_permission_rejects_unknown_role(
    db_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["add-user", "dave@example.com", "--password", "pw"])
    rc = main(["set-folder-permission", "dave@example.com", "Superuser"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "unknown access-rights role" in err
    assert "Reviewer" in err  # the message lists the valid roles


# --------------------------------------------------------------------------- #
# Delegation (add/list/remove-delegate)
# --------------------------------------------------------------------------- #


def test_add_list_remove_delegate(db_env: str, capsys: pytest.CaptureFixture[str]) -> None:
    main(["add-user", "boss@example.com", "--password", "pw"])
    main(["add-user", "asst@example.com", "--password", "pw"])
    capsys.readouterr()

    rc = main(["add-delegate", "boss@example.com", "asst@example.com", "--can-impersonate"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "delegate asst@example.com on boss@example.com" in out
    assert "impersonate=True" in out and "send-on-behalf=True" in out

    rc = main(["list-delegates", "boss@example.com"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "asst@example.com" in out and "impersonate=True" in out

    # add-delegate is idempotent on (grantor, grantee): re-run flips a flag.
    main(["add-delegate", "boss@example.com", "asst@example.com", "--no-send-on-behalf"])
    capsys.readouterr()
    main(["list-delegates", "boss@example.com"])
    out = capsys.readouterr().out
    assert out.count("asst@example.com") == 1  # still one grant
    assert "send-on-behalf=False" in out

    rc = main(["remove-delegate", "boss@example.com", "asst@example.com"])
    assert rc == 0
    assert "removed delegate asst@example.com" in capsys.readouterr().out
    main(["list-delegates", "boss@example.com"])
    assert "(no delegates)" in capsys.readouterr().out


def test_remove_delegate_absent_is_reported(
    db_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["add-user", "boss@example.com", "--password", "pw"])
    main(["add-user", "asst@example.com", "--password", "pw"])
    capsys.readouterr()
    rc = main(["remove-delegate", "boss@example.com", "asst@example.com"])
    assert rc == 0
    assert "is not a delegate" in capsys.readouterr().out


def test_add_delegate_unknown_user(db_env: str, capsys: pytest.CaptureFixture[str]) -> None:
    main(["add-user", "boss@example.com", "--password", "pw"])
    capsys.readouterr()
    rc = main(["add-delegate", "boss@example.com", "ghost@example.com"])
    assert rc == 1
    assert "no such user: ghost@example.com" in capsys.readouterr().err


# --- web-sessions-revoke ---------------------------------------------------------


def _seed_web_sessions(db_url: str) -> dict[str, int]:
    """alice (alias ali@) has two web sessions and a pending sign-in; bob has one session."""
    from datetime import UTC, datetime, timedelta

    from pyexchangeserver.store import WebPending, WebSession, add_alias

    factory = create_session_factory(create_db_engine(db_url))
    now = datetime.now(UTC)
    ids: dict[str, int] = {}
    with session_scope(factory) as session:
        for address in ("alice@example.com", "bob@example.com"):
            user = session.scalar(select(User).where(User.primary_address == address))
            assert user is not None
            ids[address] = user.id
        alice = session.get(User, ids["alice@example.com"])
        assert alice is not None
        add_alias(session, alice, "ali@example.com")
        for n, (address, keep) in enumerate(
            [("alice@example.com", False), ("alice@example.com", True), ("bob@example.com", False)]
        ):
            session.add(
                WebSession(
                    id_hash=f"{n:064d}",
                    user_id=ids[address],
                    expires_at=now + timedelta(days=30),
                    keep=keep,
                    csrf_secret="0" * 64,
                    pw_fp="0" * 32,
                )
            )
        session.add(WebPending(id_hash="f" * 64, user_id=ids["alice@example.com"], expires_at=now))
    return ids


def _web_rows(db_url: str) -> tuple[list[int], list[int]]:
    from pyexchangeserver.store import WebPending, WebSession

    factory = create_session_factory(create_db_engine(db_url))
    with session_scope(factory) as session:
        sessions = [
            s.user_id for s in session.scalars(select(WebSession).order_by(WebSession.id_hash))
        ]
        pending = [p.user_id for p in session.scalars(select(WebPending))]
    return sessions, pending


@pytest.fixture
def web_db(db_env: str) -> str:
    assert main(["add-user", "alice@example.com", "--password", "pw"]) == 0
    assert main(["add-user", "bob@example.com", "--password", "pw"]) == 0
    return db_env


def test_web_sessions_revoke_ends_one_users_sessions_only(
    web_db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = _seed_web_sessions(web_db)
    capsys.readouterr()
    assert main(["web-sessions-revoke", "alice@example.com"]) == 0
    assert "ended 3 web session(s) for alice@example.com" in capsys.readouterr().out
    assert _web_rows(web_db) == ([ids["bob@example.com"]], [])  # bob's is untouched


def test_web_sessions_revoke_accepts_an_alias(
    web_db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = _seed_web_sessions(web_db)
    capsys.readouterr()
    assert main(["web-sessions-revoke", "ALI@example.com"]) == 0
    assert "for alice@example.com" in capsys.readouterr().out
    assert _web_rows(web_db) == ([ids["bob@example.com"]], [])


def test_web_sessions_revoke_all(web_db: str, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_web_sessions(web_db)
    capsys.readouterr()
    assert main(["web-sessions-revoke", "--all"]) == 0
    assert "ended 4 web session(s) for all users" in capsys.readouterr().out
    assert _web_rows(web_db) == ([], [])
    assert main(["web-sessions-revoke", "--all"]) == 0  # idempotent
    assert "ended 0 web session(s)" in capsys.readouterr().out


@pytest.mark.parametrize("arguments", [[], ["alice@example.com", "--all"]])
def test_web_sessions_revoke_needs_exactly_an_address_or_all(
    web_db: str, arguments: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_web_sessions(web_db)
    assert main(["web-sessions-revoke", *arguments]) == 1
    assert "address or --all" in capsys.readouterr().err
    assert len(_web_rows(web_db)[0]) == 3  # nothing was touched


def test_web_sessions_revoke_for_an_unknown_user_changes_nothing(
    web_db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_web_sessions(web_db)
    assert main(["web-sessions-revoke", "nobody@example.com"]) == 1
    assert "no such user: nobody@example.com" in capsys.readouterr().err
    assert len(_web_rows(web_db)[0]) == 3


# --- web-totp-reset --------------------------------------------------------------


def _seed_totp(db_url: str, address: str) -> None:
    from pyexchangeserver.store import WebTotp

    factory = create_session_factory(create_db_engine(db_url))
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == address))
        assert user is not None
        session.add(WebTotp(user_id=user.id, secret="A" * 32, recovery_hashes='["x"]'))


def _totp_users(db_url: str) -> list[int]:
    from pyexchangeserver.store import WebTotp

    factory = create_session_factory(create_db_engine(db_url))
    with session_scope(factory) as session:
        return [t.user_id for t in session.scalars(select(WebTotp).order_by(WebTotp.user_id))]


def test_web_totp_reset_turns_two_step_off_and_ends_that_users_web_sign_ins_only(
    web_db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = _seed_web_sessions(web_db)  # alice: 2 sessions + 1 pending; bob: 1 session
    _seed_totp(web_db, "alice@example.com")
    _seed_totp(web_db, "bob@example.com")
    capsys.readouterr()
    assert main(["web-totp-reset", "alice@example.com"]) == 0
    out = capsys.readouterr().out
    assert "two-step sign-in turned off for alice@example.com" in out
    assert "ended 3 web session(s)" in out
    assert _totp_users(web_db) == [ids["bob@example.com"]]  # bob keeps his
    assert _web_rows(web_db) == ([ids["bob@example.com"]], [])


def test_web_totp_reset_accepts_an_alias_and_is_idempotent(
    web_db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_web_sessions(web_db)  # adds the alias ali@example.com
    _seed_totp(web_db, "alice@example.com")
    capsys.readouterr()
    assert main(["web-totp-reset", "ALI@example.com"]) == 0
    assert "turned off for alice@example.com" in capsys.readouterr().out
    assert _totp_users(web_db) == []
    assert main(["web-totp-reset", "alice@example.com"]) == 0
    assert "was not on for alice@example.com; ended 0 web session(s)" in capsys.readouterr().out


def test_web_totp_reset_of_an_unknown_user_changes_nothing(
    web_db: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _seed_totp(web_db, "alice@example.com")
    capsys.readouterr()
    assert main(["web-totp-reset", "ghost@example.com"]) == 1
    assert "no such user: ghost@example.com" in capsys.readouterr().err
    assert len(_totp_users(web_db)) == 1


# ---- audit rows with actor cli, and the domain row ---------------------------------


def _audit(db_url: str) -> list[tuple[str, str, str]]:
    from pyexchangeserver.store.models import AdminAudit

    factory = create_session_factory(create_db_engine(db_url))
    with session_scope(factory) as session:
        rows = session.scalars(select(AdminAudit).order_by(AdminAudit.id))
        return [(r.actor, r.action, r.target) for r in rows]


def test_add_user_set_password_and_the_alias_commands_write_audit_rows_as_cli_and_make_the_domain(
    db_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    from pyexchangeserver.store.models import MailDomain

    assert main(["init-db"]) == 0
    assert main(["add-user", "alice@fresh.test", "--password", "pw"]) == 0
    assert main(["set-password", "alice@fresh.test", "--password", "other"]) == 0
    assert main(["add-alias", "alice@fresh.test", "a@second.test", "--no-dns"]) == 0
    assert main(["remove-alias", "a@second.test"]) == 0
    assert main(["add-user", "bob@fresh.test", "--password", "pw"]) == 0
    rows = _audit(db_env)
    assert [(a, act) for a, act, _t in rows] == [
        ("cli", "domain-add"),
        ("cli", "user-create"),
        ("cli", "admin-first-user"),
        ("cli", "admin-enrol-code"),  # the first account has no two-step
        ("cli", "user-password-reset"),
        ("cli", "domain-add"),
        ("cli", "alias-add"),
        ("cli", "alias-remove"),
        ("cli", "user-create"),
    ]
    assert [t for _a, act, t in rows if act == "domain-add"] == ["fresh.test", "second.test"]
    factory = create_session_factory(create_db_engine(db_env))
    with session_scope(factory) as session:
        names = sorted(session.scalars(select(MailDomain.name)))
        assert names == ["fresh.test", "second.test"]
    assert "pw" not in " ".join(f"{a}{b}{c}" for a, b, c in rows).replace("password", "")
    capsys.readouterr()


def test_a_failed_set_password_writes_no_audit_row(
    db_env: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["init-db"]) == 0
    assert main(["set-password", "nobody@x.test", "--password", "pw"]) == 1
    assert _audit(db_env) == []
    capsys.readouterr()


# ---- what the admins, the person concerned and the phone are told ------------------------------

ALEX, SAM, PAT = "alex@home.test", "sam@home.test", "pat@home.test"


def _notices(db_url: str, address: str) -> list[EmailMessage]:
    """The server's notices in the Inbox of ``address``, oldest first."""
    factory = create_session_factory(create_db_engine(db_url))
    with session_scope(factory) as session:
        user = user_by_address(session, address)
        assert user is not None and user.mailbox is not None
        inbox = folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        items = session.scalars(select(Item).where(Item.folder_id == inbox.id).order_by(Item.id))
        found = [
            email.message_from_bytes(bytes(item.mime_blob or b""), policy=email.policy.default)
            for item in items
        ]
        return [m for m in found if isinstance(m, EmailMessage) and m["X-Pyexchange-Notice"]]


def _subjects(db_url: str, address: str) -> list[str]:
    return [str(message["Subject"]) for message in _notices(db_url, address)]


@pytest.fixture
def home(db_env: str) -> str:
    """A server that is set up: alex and sam are admins, alex with two-step sign-in; pat has an
    account."""
    assert main(["init-db"]) == 0
    factory = create_session_factory(create_db_engine(db_env))
    with session_scope(factory) as session:
        alex = create_user(session, ALEX, "a password for tests")
        create_user(session, SAM, "a password for tests").is_admin = True
        create_user(session, PAT, "a password for tests")
        alex.is_admin = True
        session.flush()
        session.add(WebTotp(user_id=alex.id, secret="s"))
    return db_env


@pytest.fixture
def phone(monkeypatch: pytest.MonkeyPatch) -> Iterator[AlertService]:
    """The commands run in a container whose monitor.env names this alert service."""
    with alert_service() as service:
        monkeypatch.setenv("PYEXCHANGE_DEPLOYMENT", "docker")
        monkeypatch.setenv("PYX_NTFY_URL", service.url)
        yield service


IN_THE_INBOX = "There is a new notice in the admin Inbox."


@pytest.mark.parametrize(
    ("command", "subject", "pushed"),
    [
        (["grant-admin", PAT], f"Admin granted: {PAT}", "An admin role was granted."),
        (["revoke-admin", SAM], f"Admin revoked: {SAM}", "An admin role was taken away."),
        (
            ["add-user", "kim@home.test", "--password-stdin"],
            "Account created: kim@home.test",
            IN_THE_INBOX,
        ),
        (
            ["add-user", "reports@home.test", "--no-login"],
            "Account created: reports@home.test",
            IN_THE_INBOX,
        ),
        (
            ["add-alias", PAT, "Sales@home.test", "--no-dns"],
            f"Alias sales@home.test added to {PAT}",
            IN_THE_INBOX,
        ),
    ],
)
def test_a_change_made_here_is_told_to_every_admin_and_to_the_phone(
    home: str,
    phone: AlertService,
    monkeypatch: pytest.MonkeyPatch,
    command: list[str],
    subject: str,
    pushed: str,
) -> None:
    """As one made in the admin panel is (docs/operations.md, Notices). The process ends with the
    command, so the push has arrived by then."""
    monkeypatch.setattr("sys.stdin", io.StringIO("a rather long pass phrase\n"))
    assert main(command) == 0
    assert phone.texts == [pushed]
    assert _subjects(home, ALEX) == [subject] and _subjects(home, SAM) == [subject]
    body = _notices(home, ALEX)[0].get_content()
    assert "with pyexchange-admin on the server (cli) at " in body and "audit log" in body
    assert notices.NTFY_HOOK is None  # (the hook was the command's)


def test_an_alias_that_moves_is_told_to_both_accounts_and_the_admins(
    home: str, phone: AlertService
) -> None:
    assert main(["add-alias", SAM, "sales@home.test", "--no-dns"]) == 0
    assert main(["remove-alias", " SALES@home.test"]) == 0
    assert main(["add-alias", PAT, "sales@home.test", "--no-dns"]) == 0
    added, removed = f"Alias sales@home.test added to {SAM}", f"removed from {SAM}"
    moved = [added, f"Alias sales@home.test {removed}", f"Alias sales@home.test added to {PAT}"]
    assert _subjects(home, ALEX) == moved and _subjects(home, SAM) == moved  # (sam: each once)
    assert _subjects(home, PAT) == moved[2:]
    assert phone.texts == [IN_THE_INBOX] * 3


def test_a_domain_that_comes_with_an_address_is_named_in_the_notice(
    home: str, phone: AlertService
) -> None:
    """The command line adds the domain of a new address by itself; the panel has its own page and
    its own notice for that."""
    added = "was added to this server's mail domains with it."
    assert main(["add-user", "kim@home.test", "--no-login"]) == 0
    assert main(["add-alias", PAT, "pat@shop.test", "--no-dns"]) == 0
    assert main(["add-alias", PAT, "sales@shop.test", "--no-dns"]) == 0
    assert main(["add-user", "lee@branch.test", "--no-login"]) == 0
    bodies = [message.get_content() for message in _notices(home, ALEX)]
    assert [line for body in bodies for line in body.splitlines() if added in line] == [
        f"home.test {added}",  # (the first address the command line made there)
        f"shop.test {added}",
        f"branch.test {added}",
    ]
    assert added not in bodies[2]
    assert len(phone.texts) == 4  # one for each command, not one more for the domain


def test_a_password_reset_here_is_told_to_the_user(
    home: str, phone: AlertService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("a rather long pass phrase\n"))
    assert main(["set-password", PAT, "--password-stdin"]) == 0
    [message] = _notices(home, PAT)
    assert message["Subject"] == "Your password was reset by an administrator"
    assert f"The password of {PAT} was reset with pyexchange-admin" in message.get_content()
    assert "pass phrase" not in message.get_content()
    assert _subjects(home, ALEX) == []  # as from the panel: the audit log has it
    assert phone.texts == ["An admin reset a user's password."]


def test_what_changes_nothing_is_told_to_nobody(
    home: str, phone: AlertService, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["grant-admin", ALEX]) == 0  # is one already
    assert main(["revoke-admin", PAT]) == 0  # is none
    assert main(["revoke-admin", SAM]) == 0
    assert main(["revoke-admin", ALEX]) == 1  # the last one: refused
    assert main(["add-alias", PAT, ALEX, "--no-dns"]) == 1  # taken
    assert main(["remove-alias", "nobody@home.test"]) == 1
    assert main(["set-password", "nobody@home.test", "--password", "pw"]) == 1
    assert main(["list-users"]) == 0
    assert _subjects(home, ALEX) == [f"Admin revoked: {SAM}"]
    assert phone.texts == ["An admin role was taken away."]
    capsys.readouterr()


def test_accounts_made_while_the_server_is_being_set_up_are_no_news(
    db_env: str, phone: AlertService
) -> None:
    """Whoever makes the first accounts from a terminal is the admin. A list of them is not what a
    new Inbox should begin with, and a test bed that counts what is in its first account's Inbox
    makes its accounts this way. It ends when that admin has set up two-step sign-in."""
    for address in (ALEX, PAT, SAM):
        assert main(["add-user", address, "--password", "pw"]) == 0
    assert main(["add-alias", ALEX, "sales@home.test", "--no-dns"]) == 0
    assert main(["remove-alias", "sales@home.test"]) == 0
    assert _subjects(db_env, ALEX) == [] and phone.texts == []

    factory = create_session_factory(create_db_engine(db_env))
    with session_scope(factory) as session:
        alex = user_by_address(session, ALEX)
        assert alex is not None and alex.is_admin
        session.add(WebTotp(user_id=alex.id, secret="s"))
    assert main(["add-user", "kim@home.test", "--password", "pw"]) == 0
    assert _subjects(db_env, ALEX) == ["Account created: kim@home.test"]
    assert phone.texts == [IN_THE_INBOX]
    # an admin added meanwhile who has yet to start is told as well
    assert main(["grant-admin", SAM]) == 0
    assert main(["add-user", "lee@home.test", "--password", "pw"]) == 0
    assert _subjects(db_env, SAM) == [f"Admin granted: {SAM}", "Account created: lee@home.test"]


def test_a_new_code_for_the_only_admin_counts_as_setting_up_again(
    home: str, phone: AlertService, capsys: pytest.CaptureFixture[str]
) -> None:
    """Until it is used nobody can open the admin, as at the start (docs/operations.md, Notices)."""
    assert main(["revoke-admin", SAM]) == 0
    assert main(["web-totp-reset", ALEX]) == 0
    assert main(["add-user", "kim@home.test", "--no-login"]) == 0
    assert main(["admin-enrol-code", ALEX]) == 0
    assert main(["add-user", "lee@home.test", "--no-login"]) == 0
    assert _subjects(home, ALEX) == [f"Admin revoked: {SAM}", "Account created: kim@home.test"]
    assert phone.texts == ["An admin role was taken away.", IN_THE_INBOX]
    capsys.readouterr()


def test_an_alert_service_that_is_down_changes_nothing_about_the_command(home: str) -> None:
    """The real program, for its two streams: the change stands, it says what it always said, and
    one line on stderr has the reason and not the address."""
    with alert_service(status=503) as service:
        done = subprocess.run(  # noqa: S603
            [sys.executable, "-m", "pyexchangeserver.admin.cli", "revoke-admin", SAM],
            env={
                **os.environ,
                "PYEXCHANGE_DATABASE_URL": home,
                "PYEXCHANGE_DEPLOYMENT": "docker",
                "PYX_NTFY_URL": service.url,
            },
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    assert service.texts == ["An admin role was taken away."]
    assert (done.returncode, done.stdout) == (0, f"{SAM} is no longer an admin\n")
    assert done.stderr == ("an alert was not sent to the phone: the alert server answered 503\n")
    assert _subjects(home, SAM) == [f"Admin revoked: {SAM}"]


def test_an_alert_service_that_does_not_answer_holds_a_command_up_for_a_moment_only(
    home: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("PYEXCHANGE_DEPLOYMENT", "docker")
    monkeypatch.setattr(pushhook, "POST_LIMIT", 0.3)
    with alert_service(hold=True) as service:
        monkeypatch.setenv("PYX_NTFY_URL", service.url)
        begun = time.monotonic()
        assert main(["revoke-admin", SAM]) == 0
        assert time.monotonic() - begun < pushhook.COMMAND_LIMIT
    [warning] = [r for r in caplog.records if r.name == pushhook.__name__]
    assert warning.getMessage() == (
        "an alert was not sent to the phone: the alert server did not answer in time"
    )
    assert _subjects(home, ALEX) == [f"Admin revoked: {SAM}"]
