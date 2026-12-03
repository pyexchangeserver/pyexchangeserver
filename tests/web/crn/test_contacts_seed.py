"""The Contacts dev seed: about fifteen cards, photos, groups, a company card, an IM, birthdays."""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver.store import Mailbox
from pyexchangeserver.web.apps.contacts import model as m
from pyexchangeserver.web.dev.contacts import seed

from .conftest import Box


def test_the_seed_fills_the_contacts_app(box: Box) -> None:
    with box.factory.begin() as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.id == box.mailbox_id))
        assert mailbox is not None
        seed(session, mailbox, address="alice@example.invalid", peer="bob@example.invalid")
    rows = box.read(m.list_contacts)
    assert 14 <= len(rows) <= 17
    assert sum(r.has_photo for r in rows) >= 4
    groups = box.read(m.list_groups)
    assert {g.name for g in groups} == {"Work", "Pioneers", "Family"}
    assert all(g.members for g in groups)
    contacts = [box.read(m.get_contact, r.mid) for r in rows]
    assert any(c.is_company_only for c in contacts)  # the company card
    assert any(c.messaging for c in contacts)  # an IM address
    assert sum(c.birthday is not None for c in contacts) >= 8
    assert any(c.anniversary for c in contacts)
    assert [letter for letter, _ in m.grouped_by_letter(tuple(rows))][-1] == "#"
    for row in rows:
        photo = box.read(m.contact_photo, row.mid)
        assert (photo is not None) == row.has_photo
        if photo:
            assert len(photo[0]) < 36_000  # base64 stays under the phone's 48 KB
