"""The Notes dev seed: two folders, a Mac-style HTML note and iPhone-style plain notes."""

from __future__ import annotations

from sqlalchemy import select

from pyexchangeserver.store import Mailbox
from pyexchangeserver.web.apps.notes import model as m
from pyexchangeserver.web.dev.notes import seed

from .conftest import Box


def test_the_seed_fills_the_notes_app(box: Box) -> None:
    with box.factory.begin() as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.id == box.mailbox_id))
        assert mailbox is not None
        seed(session, mailbox, address="alice@example.invalid", peer="bob@example.invalid")
    page = box.read(lambda s, mb: m.notes_page(s, mb))
    assert [(f.name, f.count) for f in page.folders] == [("Notes", 3), ("Recipes", 2)]
    assert page.total == 5
    by_title = {r.title: r for r in page.rows}
    assert set(by_title) == {
        "Weekend plan",
        "Shopping list",
        "Project sync",
        "Pancakes",
        "Tomato soup",
    }
    mac = box.read(m.get_note, by_title["Weekend plan"].mid)
    iphone = box.read(m.get_note, by_title["Shopping list"].mid)
    assert mac is not None and iphone is not None
    assert not mac.is_plain and iphone.is_plain  # the Mac's HTML and the iPhone's plain text
    for tag in ("<h1>", "<b>farmers market</b>", "<i>library</i>", "<ul>", "<u>Camera</u>", "<a "):
        assert tag in mac.html
    assert "<ol>" in box.read(m.get_note, by_title["Pancakes"].mid).html  # type: ignore[union-attr]
