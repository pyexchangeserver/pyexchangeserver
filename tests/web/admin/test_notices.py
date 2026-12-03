"""Local Inbox notices: delivered through the normal path, never outbound."""

from __future__ import annotations

import email
from datetime import UTC, datetime, timedelta
from email.message import Message
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import notices, roles
from pyexchangeserver.adminops.notices import Notice
from pyexchangeserver.store import (
    Item,
    OutboundMessage,
    SpecialFolder,
    User,
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role

from ..harness import WebFactory
from .support import elevate as web_elevate
from .support import make_admin

BOX = "box.example.invalid"


@pytest.fixture
def factory(tmp_path: Path):  # noqa: ANN201
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'notices.db'}")
    init_schema(engine)
    yield create_session_factory(engine)
    engine.dispose()


def _make(factory: sessionmaker[Session], address: str, *, admin: bool = False) -> int:
    with session_scope(factory) as session:
        user = create_user(session, address, "a password for tests")
        user.is_admin = admin
        session.flush()
        return user.id


def _inbox(factory: sessionmaker[Session], address: str) -> list[Message]:
    with session_scope(factory) as session:
        user = session.scalar(select(User).where(User.primary_address == address))
        assert user is not None and user.mailbox is not None
        inbox = folder_by_role(session, user.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        rows = session.scalars(select(Item).where(Item.folder_id == inbox.id).order_by(Item.id))
        return [email.message_from_bytes(bytes(item.mime_blob or b"")) for item in rows]


def _subjects(factory: sessionmaker[Session], address: str) -> list[str]:
    return [str(m["Subject"]) for m in _inbox(factory, address)]


def test_a_notice_lands_in_the_inbox_and_nowhere_else(factory: sessionmaker[Session]) -> None:
    _make(factory, f"alex@{BOX}", admin=True)
    with session_scope(factory) as session:
        reached = notices.notify_admins(session, Notice("test", "Hello admin", "A short body.\n"))
    assert reached == 1
    [message] = _inbox(factory, f"alex@{BOX}")
    assert message["Subject"] == "Hello admin"
    assert message["From"] == f"Server notice <postmaster@{BOX}>"
    assert message["To"] == f"alex@{BOX}"
    assert message["Auto-Submitted"] == "auto-generated"
    assert message["X-Pyexchange-Notice"] == "test"
    assert message.get_content_type() == "text/plain"
    with session_scope(factory) as session:
        assert session.scalar(select(OutboundMessage.id)) is None  # nothing to send out


def test_every_active_admin_gets_one_and_nobody_else(factory: sessionmaker[Session]) -> None:
    _make(factory, f"a@{BOX}", admin=True)
    _make(factory, f"b@{BOX}", admin=True)
    _make(factory, f"c@{BOX}")
    gone = _make(factory, f"d@{BOX}", admin=True)
    with session_scope(factory) as session:
        off = session.get(User, gone)
        assert off is not None
        off.is_active = False
        notices.notify_admins(session, Notice("t", "S", "B"))
    assert _subjects(factory, f"a@{BOX}") == ["S"] and _subjects(factory, f"b@{BOX}") == ["S"]
    assert _subjects(factory, f"c@{BOX}") == [] and _subjects(factory, f"d@{BOX}") == []


def test_a_notice_does_not_run_inbox_rules_or_hooks(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _make(factory, f"alex@{BOX}", admin=True)
    seen: list[bool] = []
    real = notices.deliver

    def spy(session, mailbox, raw, **kwargs):  # noqa: ANN001, ANN202
        seen.append(kwargs.get("hooks", True))
        return real(session, mailbox, raw, **kwargs)

    monkeypatch.setattr(notices, "deliver", spy)
    with session_scope(factory) as session:
        notices.notify_admins(session, Notice("t", "S", "B"))
    assert seen == [False]


def test_text_from_outside_cannot_forge_a_header_or_carry_markup(
    factory: sessionmaker[Session],
) -> None:
    _make(factory, f"alex@{BOX}", admin=True)
    with session_scope(factory) as session:
        user = session.scalar(select(User))
        assert user is not None
        agent = (
            "Evil/1.0\r\nBcc: attacker@evil.example\r\nSubject: forged <script>alert(1)</script>"
        )
        notices.elevation_from_new_address(session, user, "203.0.113.9\r\nX-Evil: 1", agent)
    [message] = _inbox(factory, f"alex@{BOX}")
    assert message["Bcc"] is None and message["X-Evil"] is None
    assert "\n" not in str(message["Subject"]) and "\r" not in str(message["Subject"])
    body = message.get_payload(decode=True)
    assert isinstance(body, bytes)
    text = body.decode()
    assert "Bcc: attacker" not in text.replace("Bcc: attacker@evil.example Subject", "")
    assert message.get_content_type() == "text/plain"  # plain text: a tag is only characters
    assert len(text) < 1500


def test_bidi_and_other_format_characters_are_stripped_from_text_from_outside(
    factory: sessionmaker[Session],
) -> None:
    """A rule name or user agent with a right-to-left override, an isolate or a zero-width
    character could make a line of the notice read as something else (Unicode category Cf)."""
    import unicodedata

    hostile = "ok\u202etxt.exe\u202c \u2066x\u2069 a\u200bb\ufeffc\u00add"
    cleaned = notices.clean(hostile)
    assert not [ch for ch in cleaned if unicodedata.category(ch) == "Cf"]
    assert cleaned == "oktxt.exe x abcd"
    user_id = _make(factory, f"alex@{BOX}")
    with session_scope(factory) as session:
        user = session.get(User, user_id)
        assert user is not None
        notices.sending_rules_changed(
            session,
            user,
            [f"  - {hostile}: forwards a copy to away@example.net"],
            source="webmail",
            client=f"192.0.2.1 ({hostile})",
            now=datetime.now(UTC),
        )
    [message] = _inbox(factory, f"alex@{BOX}")
    body = message.get_payload(decode=True)
    assert isinstance(body, bytes)
    assert not [ch for ch in body.decode() if unicodedata.category(ch) == "Cf"]


def test_the_ntfy_hook_sees_each_notice_once_and_its_failure_is_harmless(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _make(factory, f"a@{BOX}", admin=True)
    _make(factory, f"b@{BOX}", admin=True)
    got: list[Notice] = []
    monkeypatch.setattr(notices, "NTFY_HOOK", got.append)
    with session_scope(factory) as session:
        notices.notify_admins(session, Notice("kind1", "S", "B"))
    assert [n.kind for n in got] == ["kind1"]  # once for the notice, not once per inbox

    def broken(notice: Notice) -> None:
        raise RuntimeError("ntfy is down")

    monkeypatch.setattr(notices, "NTFY_HOOK", broken)
    with session_scope(factory) as session:
        assert notices.notify_admins(session, Notice("k", "S2", "B")) == 2
    assert _subjects(factory, f"a@{BOX}") == ["S", "S2"]


def test_a_notice_that_cannot_be_stored_is_logged_and_stops_nothing(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    a = _make(factory, f"a@{BOX}", admin=True)
    _make(factory, f"b@{BOX}", admin=True)

    def broken(*args: object, **kwargs: object) -> None:
        raise RuntimeError("the disk is full")

    monkeypatch.setattr(notices, "deliver", broken)
    with session_scope(factory) as session:
        victim = session.get(User, a)
        assert victim is not None
        assert roles.revoke_admin(session, victim)  # the revocation holds
    with session_scope(factory) as session:
        victim = session.get(User, a)
        assert victim is not None and victim.is_admin is False


# -- role changes -------------------------------------------------------------------------------


def test_granting_and_revoking_tell_every_admin_and_the_revoked_account(
    factory: sessionmaker[Session],
) -> None:
    _make(factory, f"alex@{BOX}", admin=True)
    new = _make(factory, f"sam@{BOX}")
    with session_scope(factory) as session:
        user = session.get(User, new)
        assert user is not None
        roles.grant_admin(
            session, user, strict=False, actor=roles.Actor("alex@" + BOX, 1, "198.51.100.4")
        )
    assert _subjects(factory, f"alex@{BOX}") == [f"Admin granted: sam@{BOX}"]
    assert _subjects(factory, f"sam@{BOX}") == [f"Admin granted: sam@{BOX}"]
    [granted] = _inbox(factory, f"alex@{BOX}")
    body = granted.get_payload(decode=True)
    assert isinstance(body, bytes) and f"granted by alex@{BOX} from 198.51.100.4" in body.decode()
    with session_scope(factory) as session:
        user = session.get(User, new)
        assert user is not None
        roles.revoke_admin(session, user)
    assert _subjects(factory, f"alex@{BOX}")[-1] == f"Admin revoked: sam@{BOX}"
    assert _subjects(factory, f"sam@{BOX}")[-1] == f"Admin revoked: sam@{BOX}"  # told, too


def test_a_grant_that_changes_nothing_sends_nothing(factory: sessionmaker[Session]) -> None:
    uid = _make(factory, f"alex@{BOX}", admin=True)
    with session_scope(factory) as session:
        user = session.get(User, uid)
        assert user is not None
        assert roles.grant_admin(session, user, strict=False) is False
    assert _subjects(factory, f"alex@{BOX}") == []


# -- elevation from a new address ---------------------------------------------------------------


def _elevate_row(factory: sessionmaker[Session], uid: int, ip: str, at: datetime) -> None:
    from pyexchangeserver.adminops import audit

    with session_scope(factory) as session:
        audit.record(session, action="admin-elevate", actor="x", actor_id=uid, ip=ip, now=at)


def test_only_an_address_not_seen_in_thirty_days_is_new(factory: sessionmaker[Session]) -> None:
    uid = _make(factory, f"alex@{BOX}", admin=True)
    now = datetime.now(UTC)
    _elevate_row(factory, uid, "203.0.113.9", now - timedelta(days=29))
    _elevate_row(factory, uid, "203.0.113.10", now - timedelta(days=31))
    with session_scope(factory) as session:
        user = session.get(User, uid)
        assert user is not None
        assert not notices.elevation_from_new_address(session, user, "203.0.113.9", "UA", now)
        assert notices.elevation_from_new_address(session, user, "203.0.113.10", "UA", now)
        assert notices.elevation_from_new_address(session, user, "198.51.100.1", "UA", now)
        assert notices.elevation_from_new_address(session, user, "", "UA", now)  # unknown: tell
    assert len(_subjects(factory, f"alex@{BOX}")) == 3


def test_another_accounts_elevation_from_that_address_does_not_count(
    factory: sessionmaker[Session],
) -> None:
    first = _make(factory, f"a@{BOX}", admin=True)
    second = _make(factory, f"b@{BOX}", admin=True)
    _elevate_row(factory, first, "203.0.113.9", datetime.now(UTC))
    with session_scope(factory) as session:
        user = session.get(User, second)
        assert user is not None
        assert notices.elevation_from_new_address(session, user, "203.0.113.9", "UA")


async def test_a_web_elevation_from_a_new_address_notifies_the_admins_once(
    make_web: WebFactory,
) -> None:
    admin = await make_admin(make_web)
    other = admin.harness.add_user("other@example.invalid")
    with session_scope(admin.harness.factory) as session:
        user = session.get(User, other.user_id)
        assert user is not None
        roles.grant_admin(session, user, strict=False)
    before = len(_subjects(admin.harness.factory, "other@example.invalid"))
    assert (await web_elevate(admin)).status == 303
    after = _subjects(admin.harness.factory, "other@example.invalid")
    assert len(after) == before + 1 and after[-1].startswith("Admin opened from a new address")
    assert any(
        s.startswith("Admin opened") for s in _subjects(admin.harness.factory, admin.user.address)
    )
    # a second elevation from the same address says nothing more
    from .support import set_window

    set_window(admin.harness, admin.id_hash, clear=True)
    assert (await web_elevate(admin)).status == 303
    assert len(_subjects(admin.harness.factory, "other@example.invalid")) == before + 1


async def test_a_refused_elevation_notifies_nobody(make_web: WebFactory) -> None:
    admin = await make_admin(make_web)
    before = _subjects(admin.harness.factory, admin.user.address)
    assert (await web_elevate(admin, code="000000")).status == 401
    assert _subjects(admin.harness.factory, admin.user.address) == before
