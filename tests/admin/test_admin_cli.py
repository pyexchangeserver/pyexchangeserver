"""Tests for the pyexchange-admin CLI."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from pyexchangeserver.admin.cli import main
from pyexchangeserver.store import (
    Device,
    Mailbox,
    OutboundMessage,
    SyncState,
    User,
    create_db_engine,
    create_session_factory,
    session_scope,
)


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
