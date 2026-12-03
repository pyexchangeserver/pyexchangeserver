"""Dev-instance seed data for Notes (owned by its lane): the default Notes folder and a Recipes
folder, notes the way the Mac writes them (HTML with a title, bold, lists and a link) and the way
the iPhone writes them (plain text), written through the Notes model (``store.service``)."""

from __future__ import annotations

from sqlalchemy.orm import Session

from ...eas.dataclasses.notes import BODY_HTML, BODY_PLAIN
from ...store import Mailbox
from ..apps.notes import model

WEEKEND = (
    "<html><body><div><h1>Weekend plan</h1></div>"
    "<div>Saturday: the <b>farmers market</b> at nine, then the <i>library</i>.</div>"
    "<div><br></div>"
    "<div><h2>To pack</h2></div>"
    "<ul><li>Walking boots</li><li>Waterproof jacket</li><li><u>Camera</u> and charger</li></ul>"
    '<div>Route: <a href="https://example.com/trail">the river trail</a>.</div>'
    "</body></html>"
)
MEETING = (
    "<html><body><div><h1>Project sync</h1></div>"
    "<div><h3>Decisions</h3></div>"
    "<ol><li>Ship the beta on Friday</li><li>Move the demo to Tuesday</li></ol>"
    "<div><s>Hire a designer</s> (postponed)</div>"
    "</body></html>"
)
PANCAKES = (
    "<html><body><div><h1>Pancakes</h1></div>"
    "<div>Makes about eight.</div>"
    "<ol><li>Whisk 2 eggs, 300 ml milk and 125 g flour</li><li>Rest the batter for ten minutes</li>"
    "<li>Fry in a hot, lightly oiled pan</li></ol>"
    "</body></html>"
)


def seed(session: Session, mailbox: Mailbox, *, address: str, peer: str) -> None:
    """Add the Notes fixtures to one user's mailbox: two folders, five notes."""
    recipes = model.create_notes_folder(session, mailbox.id, "Recipes")
    assert recipes is not None

    def add(fid: int, subject: str, body: str, native: int) -> None:
        assert model.add_note(session, mailbox.id, fid, subject=subject, body=body, native=native)

    add(0, "Weekend plan", WEEKEND, BODY_HTML)
    add(
        0,
        "Shopping list",
        "Shopping list\nMilk\nEggs\nSourdough bread\n\nNot the oat milk this time.",
        BODY_PLAIN,
    )
    add(0, "Project sync", MEETING, BODY_HTML)
    add(recipes.fid, "Pancakes", PANCAKES, BODY_HTML)
    add(
        recipes.fid,
        "Tomato soup",
        "Tomato soup\n1 onion, 2 cloves of garlic, a tin of tomatoes.\nSimmer for 20 minutes.",
        BODY_PLAIN,
    )
