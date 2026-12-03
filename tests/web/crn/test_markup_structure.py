"""The structure of what Contacts, Reminders and Notes render: no form inside a form, and no
htmx attribute passed down to an element that did not ask for it.

No form inside a form. The HTML parser (a browser's, not lxml's) drops a ``<form>`` start tag
inside a form, and the inner ``</form>`` then closes the OUTER form: whatever followed it is no
longer in the form. In Notes the editor was outside its own form
(``form.querySelector("[data-note-editor]")`` was null, so Squire never started); in Contacts the
remove button of a group member outside the address book submitted the selection form instead.

No inherited swap. htmx hands ``hx-swap`` (and ``hx-target``) of an element to everything inside it
that makes a request, unless the element says ``hx-disinherit``. The Notes editor pane
(``hx-swap="outerHTML"``) passed it to New Note and Delete Note, which target ``#pane-detail`` and
``#dialog-slot``: the swap then replaced those elements themselves and the page lost them.
"""

from __future__ import annotations

from html.parser import HTMLParser

from pyexchangeserver.web.apps.contacts import model as cm
from pyexchangeserver.web.apps.notes import model as nm
from pyexchangeserver.web.apps.reminders import model as rm

from ..harness import WebFactory
from ..helpers import parse
from .test_reminders_model import LONDON
from .web_helpers import box_of, browser_of


class _Forms(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.open: list[str] = []
        self.nested: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "form":
            name = dict(attrs).get("id") or dict(attrs).get("class") or dict(attrs).get("action")
            if self.open:
                self.nested.append(f"{name} inside {self.open[-1]}")
            self.open.append(str(name))

    def handle_endtag(self, tag: str) -> None:
        if tag == "form" and self.open:
            self.open.pop()


def nested_forms(markup: str) -> list[str]:
    """The forms of ``markup`` that sit inside another form (``inner inside outer``)."""
    parser = _Forms()
    parser.feed(markup)
    return parser.nested


def test_the_checker_finds_a_nested_form_and_only_that() -> None:
    assert nested_forms("<form id=a><div><form id=b></form></div></form>") == ["b inside a"]
    assert nested_forms("<form id=a></form><form id=b></form><p>x</p>") == []
    assert nested_forms("<div>no forms</div>") == []


async def _pages(harness) -> list[tuple[str, dict[str, str]]]:  # noqa: ANN001
    """Every kind of page and fragment the three apps answer, with data behind them."""
    box = box_of(harness)
    # Contacts: a list with a group, a card, the edit form
    grace = box.write(
        cm.create_contact,
        cm.ContactInput(first="Grace", last="Hopper", emails=[("EmailAddress1", "g@navy.example")]),
    ).contact
    group = box.write(cm.create_group, "Navy")
    box.write(cm.add_to_group, group.mid, grace.mid)
    # Reminders: a list and a reminder in it
    reminder_list = box.write(lambda s, mb: rm.create_list(s, mb, box.user_id, "Shopping", "green"))
    made = box.write(
        rm.create_reminder, LONDON, rm.ReminderInput(title="Milk", list_fid=reminder_list.fid)
    ).reminder
    # Notes: a note in a folder
    folder = box.write(nm.create_notes_folder, "Recipes")
    note = box.write(nm.add_note, folder.fid, subject="Cake", body="<div>Cake</div>", native=2)
    fragment = {"HX-Request": "true"}
    return [
        ("/contacts", {}),
        (f"/contacts?list={group.mid}", {}),
        (f"/contacts/c/{grace.mid}", {}),
        (f"/contacts/c/{grace.mid}", fragment),
        (f"/contacts/c/{grace.mid}/edit", fragment),
        ("/contacts/new", fragment),
        (f"/contacts/c/{grace.mid}/delete", fragment),
        ("/contacts/groups/new", fragment),
        (f"/contacts/groups/{group.mid}/rename", fragment),
        (f"/contacts/groups/{group.mid}/delete", fragment),
        ("/contacts/settings", {}),
        ("/reminders?list=all", {}),
        (f"/reminders?list={reminder_list.fid}", {}),
        (f"/reminders/r/{made.mid}/edit", fragment),
        (f"/reminders/r/{made.mid}/delete", fragment),
        ("/reminders/lists/new", fragment),
        (f"/reminders/lists/{reminder_list.fid}/edit", fragment),
        (f"/reminders/lists/{reminder_list.fid}/delete", fragment),
        ("/notes", {}),
        (f"/notes/n/{note.mid}", {}),
        (f"/notes/n/{note.mid}", fragment),
        (f"/notes/n/{note.mid}/delete", fragment),
        ("/notes/folders/new", fragment),
        (f"/notes/folders/{folder.fid}/rename", fragment),
        (f"/notes/folders/{folder.fid}/delete", fragment),
    ]


async def test_no_page_or_fragment_of_the_three_apps_nests_a_form(make_web: WebFactory) -> None:
    harness = await make_web()
    browser = await browser_of(harness)
    for path, headers in await _pages(harness):
        answer = await harness.client.get(path, headers=headers)
        assert answer.status == 200, f"{path} -> {answer.status}"
        assert not nested_forms(await answer.text()), path
    created = await browser.post("/notes/new", {"folder": "all"}, htmx=True)
    assert not nested_forms(await created.text())
    contact_op = await browser.post("/contacts/edit/form", {"op": "add:phone"}, htmx=True)
    assert not nested_forms(await contact_op.text())


def effective(element, name: str):  # noqa: ANN001, ANN201
    """The value htmx resolves for ``name`` on ``element``: the nearest element carrying it, an
    ancestor with ``hx-disinherit="*"`` (or naming it) ending the search (htmx 2's
    ``getClosestAttributeValue`` / ``getAttributeValueWithDisinheritance``)."""
    node = element
    while node is not None:
        if node is not element:
            disinherit = node.get("hx-disinherit") or node.get("data-hx-disinherit")
            if disinherit and (disinherit == "*" or name in disinherit.split()):
                return None
        value = node.get(name) or node.get(f"data-{name}")
        if value is not None:
            return value
        node = node.getparent()
    return None


async def test_nothing_that_makes_a_request_inherits_a_swap_it_did_not_ask_for(
    make_web: WebFactory,
) -> None:
    """``#note-live`` (hx-swap="outerHTML") passed it down to New Note and Delete Note, which
    target ``#pane-detail`` / ``#dialog-slot`` and so replaced those elements themselves."""
    harness = await make_web()
    seen = 0
    for path, headers in await _pages(harness):
        tree = parse(await (await harness.client.get(path, headers=headers)).text())
        for element in tree.xpath("//*[@hx-get or @hx-post]"):
            seen += 1
            own = element.get("hx-swap")
            inherited = effective(element, "hx-swap") if own is None else None
            assert inherited is None, (
                f"{path}: <{element.tag} {element.get('hx-get') or element.get('hx-post')}> "
                f"inherits hx-swap={inherited!r}"
            )
    assert seen > 50  # the pages do carry requests
