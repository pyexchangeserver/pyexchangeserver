"""The Contacts settings sheet: Sort Order and Display Order, stored in ``web_pref`` ``contacts.*``
and applied to the list (order, letters, how a name is written) and the card."""

from __future__ import annotations

from pyexchangeserver.web.apps.contacts import model as m
from pyexchangeserver.web.core.prefs import get_prefs

from ..harness import WebFactory
from ..helpers import assert_clean_markup, parse
from .conftest import Box
from .web_helpers import box_of, browser_of, uid


def _people(box: Box) -> dict[str, int]:
    ids = {}
    for first, last in (("Grace", "Hopper"), ("Alan", "Turing"), ("Zed", "Adams")):
        saved = box.write(m.create_contact, m.ContactInput(first=first, last=last))
        ids[first] = saved.contact.mid
    return ids


def test_the_defaults_and_the_name_rules() -> None:
    names = m.Names(first="Grace", middle="B.", last="Hopper", suffix="Jr.")
    assert m.ContactsPrefs() == m.ContactsPrefs("last", "first-last")
    assert names.display_by("first-last") == "Grace B. Hopper Jr."
    assert names.display_by("last-first") == "Hopper, Grace B. Jr."
    assert m.Names(last="Hopper").display_by("last-first") == "Hopper"  # nothing to put after it
    assert m.Names(company="Acme").display_by("last-first") == "Acme"
    assert m.Names(first="Grace", last="Hopper").letter_by("first") == "G"
    assert m.Names(first="Grace", last="Hopper").letter_by("last") == "H"
    assert m.Names(company="Acme").letter_by("first") == "A"  # a company card sorts by company
    keys = [m.Names(first="Zed", last="Adams").sort_key_by(s) for s in ("last", "first")]
    assert keys[0][0] == "adams" and keys[1][0] == "zed"


def test_settings_are_stored_validated_and_default_when_unknown(box: Box) -> None:
    assert box.write(lambda s, mb: m.contacts_prefs(s, box.user_id)) == m.ContactsPrefs()
    assert box.write(lambda s, mb: m.save_contacts_prefs(s, box.user_id, "first", "last-first"))
    assert box.read(lambda s, mb: m.contacts_prefs(s, box.user_id)) == m.ContactsPrefs(
        "first", "last-first"
    )
    assert not box.write(
        lambda s, mb: m.save_contacts_prefs(s, box.user_id, "middle", "last-first")
    )
    assert not box.write(lambda s, mb: m.save_contacts_prefs(s, box.user_id, "first", "x"))
    kept = box.read(lambda s, mb: get_prefs(s, box.user_id, "contacts."))
    assert kept == {"contacts.display_order": "last-first", "contacts.sort_order": "first"}


def test_the_list_follows_the_sort_order(box: Box) -> None:
    _people(box)
    by_last = box.read(lambda s, mb: m.list_contacts(s, mb))
    assert [r.names.last for r in by_last] == ["Adams", "Hopper", "Turing"]
    by_first = box.read(lambda s, mb: m.list_contacts(s, mb, sort="first"))
    assert [r.names.first for r in by_first] == ["Alan", "Grace", "Zed"]
    assert [letter for letter, _ in m.grouped_by_letter(by_first, "first")] == ["A", "G", "Z"]
    assert [letter for letter, _ in m.grouped_by_letter(by_last, "last")] == ["A", "H", "T"]


async def test_the_sheet_saves_and_the_list_and_card_follow(make_web: WebFactory) -> None:
    harness = await make_web()
    ids = _people(box_of(harness))
    browser = await browser_of(harness)
    page = await browser.get("/contacts/settings")
    text = await page.text()
    assert page.status == 200
    assert_clean_markup(text)
    tree = parse(text)
    assert tree.xpath('//div[@class="sheet"]') and tree.xpath(
        '//*[@id="pane-list"]'
    )  # over the app
    assert tree.xpath('//select[@name="sort"]/option[@selected]')[0].get("value") == "last"
    assert tree.xpath('//select[@name="display"]/option[@selected]')[0].get("value") == "first-last"
    assert tree.xpath('//select[@name="display"]/option/text()') == ["Sam Lee", "Lee, Sam"]
    assert [o.text for o in tree.xpath('//select[@name="sort"]/option')] == [
        "First Name",
        "Last Name",
    ]
    assert tree.xpath('//a[@aria-label="Settings"]')  # the gear in the Lists sidebar

    before = parse(await (await browser.get("/contacts")).text())
    assert before.xpath('//li[@class="letter-header"]/text()') == ["A", "H", "T"]
    assert [r.text_content() for r in before.xpath('//a[@data-mid]//span[@class="contact-name"]')][
        0
    ] == ("Zed Adams")

    saved = await browser.post("/contacts/settings", {"sort": "first", "display": "last-first"})
    assert saved.status == 303 and saved.headers["Location"] == "/contacts/settings?saved=1"
    assert "Saved." in await (await browser.get("/contacts/settings?saved=1")).text()

    after = parse(await (await browser.get("/contacts")).text())
    assert after.xpath('//li[@class="letter-header"]/text()') == ["A", "G", "Z"]  # first names
    assert [
        r.text_content() for r in after.xpath('//a[@data-mid]//span[@class="contact-name"]')
    ] == [
        "Turing, Alan",
        "Hopper, Grace",
        "Adams, Zed",
    ]
    assert after.xpath('//a[@data-mid]//span[@class="surname"]')[0].text == "Turing"
    card = parse(await (await browser.get(f"/contacts/c/{ids['Grace']}", htmx=True)).text())
    assert card.xpath('//div[@class="card-title"]/h2')[0].text == "Hopper, Grace"
    live = parse(await (await browser.get("/contacts/list", htmx=True)).text())
    assert [r.text_content() for r in live.xpath('//a[@data-mid]//span[@class="contact-name"]')][
        0
    ] == ("Turing, Alan")  # the live list follows too

    assert (await browser.post("/contacts/settings", {"sort": "x", "display": "y"})).status == 422
    assert box_of(harness).read(lambda s, mb: m.contacts_prefs(s, uid(harness))).sort == "first"
