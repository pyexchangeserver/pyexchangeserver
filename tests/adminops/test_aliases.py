"""Aliases (shared by the CLI and the Users panel) and the MX warning."""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.adminops import aliases
from pyexchangeserver.adminops.accounts import AccountError
from pyexchangeserver.adminops.audit import Actor
from pyexchangeserver.config import Config
from pyexchangeserver.store import UserAddress, create_user, session_scope
from pyexchangeserver.store.models import AdminAudit

ADMIN = Actor(address="boss@x.test", id=5, ip="192.0.2.9")
ZONES = {
    ("x.test", "MX"): ["10 mail.x.test."],
    ("a.test", "MX"): ["10 mail.x.test."],
    ("elsewhere.test", "MX"): ["10 mx.other.test."],
    ("mail.x.test", "A"): ["192.0.2.1"],
    ("mx.other.test", "A"): ["198.51.100.9"],
}


def lookup(name: str, rdtype: str) -> list[str]:
    return ZONES.get((name, rdtype), [])


def test_the_mx_warning_says_what_is_wrong_and_nothing_when_all_is_well() -> None:
    config = Config()
    assert aliases.mx_warning(config, "u@x.test", "u@a.test", lookup) is None
    assert "does not point at this server" in (
        aliases.mx_warning(config, "u@x.test", "u@elsewhere.test", lookup) or ""
    )
    assert "no MX record" in (aliases.mx_warning(config, "u@x.test", "u@nomx.test", lookup) or "")


def test_add_and_remove_write_one_audit_row_each_and_touch_only_the_owners_alias(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        one = create_user(s, "one@x.test", "pw")
        two = create_user(s, "two@x.test", "pw")
        s.flush()
        assert aliases.add(s, one, "  Fancy@A.test ", actor=ADMIN) == "fancy@a.test"
        for taken in ("fancy@a.test", "ONE@x.test", "two@x.test"):
            with pytest.raises(AccountError):
                aliases.add(s, two, taken, actor=ADMIN)
        with pytest.raises(AccountError):
            aliases.add(s, two, "bad address", actor=ADMIN)
        with pytest.raises(AccountError, match="No such alias"):
            aliases.remove(s, "fancy@a.test", owner=two, actor=ADMIN)  # someone else's
        with pytest.raises(AccountError, match="No such alias"):
            aliases.remove(s, "one@x.test", owner=one, actor=ADMIN)  # a primary address
        assert aliases.remove(s, "FANCY@a.test", owner=one, actor=ADMIN) == "fancy@a.test"
        assert s.scalar(select(UserAddress.id)) is None
        rows = s.scalars(select(AdminAudit).order_by(AdminAudit.id)).all()
        assert [(r.action, r.target) for r in rows] == [
            ("domain-add", "a.test"),  # x2: an alias makes its domain's row
            ("alias-add", "fancy@a.test"),
            ("alias-remove", "fancy@a.test"),
        ]


def test_the_panel_is_refused_an_alias_in_a_domain_with_no_row_and_nothing_is_written(
    factory: sessionmaker[Session],
) -> None:
    with session_scope(factory) as s:
        user = create_user(s, "u@x.test", "pw")
        s.flush()
        for bad in ("a@nodomain.test", "A@NoDomain.Test"):
            with pytest.raises(aliases.MissingDomainError) as refused:
                aliases.add(s, user, bad, actor=ADMIN, create_domain=False)
            assert refused.value.domain == "nodomain.test"
        with pytest.raises(AccountError):  # junk is still the ordinary refusal
            aliases.add(s, user, "no at sign", actor=ADMIN, create_domain=False)
        assert not list(s.scalars(select(UserAddress)))
        assert not list(s.scalars(select(AdminAudit)))


def test_the_command_line_makes_the_domain_row_with_no_key_and_says_so_in_the_audit(
    factory: sessionmaker[Session],
) -> None:
    from pyexchangeserver.store.models import MailDomain

    with session_scope(factory) as s:
        user = create_user(s, "u@x.test", "pw")
        s.flush()
        aliases.add(s, user, "a@new.test")  # create_domain defaults on: the CLI
        aliases.add(s, user, "b@new.test")  # the row exists now: no second one
        (row,) = s.scalars(select(MailDomain).where(MailDomain.name == "new.test"))
        assert (row.selector, row.key_path) == ("", "")
        actions = list(s.scalars(select(AdminAudit.action).order_by(AdminAudit.id)))
        assert actions == ["domain-add", "alias-add", "alias-add"]
        assert all(r.actor == "cli" for r in s.scalars(select(AdminAudit)))
