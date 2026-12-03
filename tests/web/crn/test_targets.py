"""Every htmx target a Contacts / Reminders / Notes page or fragment names is an element that
exists where the response lands (a missing one is a silent ``htmx:targetError`` in the browser).

A full page is checked alone. A fragment (an htmx GET) is checked against its own ids plus those
of the app's main page, which is the page it is swapped into. Checked: ``hx-target`` and
``hx-swap-oob`` selectors that start with ``#``, ``href="#..."`` anchors and ``for``-style
``aria-controls``/``aria-labelledby`` ids.
"""

from __future__ import annotations

import re
from typing import Any

from pyexchangeserver.web.apps.contacts import model as contacts
from pyexchangeserver.web.apps.reminders import model as reminders
from pyexchangeserver.web.apps.reminders.model import ReminderInput

from ..harness import WebFactory
from ..helpers import parse
from .web_helpers import Browser, box_of, browser_of, uid

_ID = re.compile(r"#([A-Za-z][\w:.-]*)")


def selectors_of(tree: Any) -> list[tuple[str, str]]:
    """``(attribute, id)`` for every id an element of ``tree`` points at."""
    wanted: list[tuple[str, str]] = []
    for element in tree.iter():
        if not isinstance(element.tag, str):
            continue
        for attribute in ("hx-target", "hx-swap-oob"):
            value = element.get(attribute)
            if value:
                wanted += [(attribute, found) for found in _ID.findall(value.split(":", 1)[-1])]
        href = element.get("href") or ""
        if href.startswith("#") and len(href) > 1:
            wanted.append(("href", href[1:]))
        for attribute in ("aria-controls", "aria-labelledby", "aria-describedby"):
            for token in (element.get(attribute) or "").split():
                wanted.append((attribute, token))
    return wanted


def ids_of(tree: Any) -> set[str]:
    return {element.get("id") for element in tree.iter() if element.get("id")}


async def assert_every_target_exists(
    browser: Browser,
    main_page: str,
    paths: list[str],
    *,
    fragments: tuple[str, ...] | list[str] = (),
) -> None:
    """``paths`` are fetched as whole pages, ``fragments`` as htmx requests."""
    main = parse(await (await browser.get(main_page)).text())
    known = ids_of(main)
    problems: list[str] = []
    for path in paths + list(fragments):
        is_fragment = path in fragments
        response = await browser.get(path, htmx=is_fragment)
        assert response.status == 200, (path, response.status)
        text = await response.text()
        if not text.strip():
            continue
        tree = parse(text)
        available = ids_of(tree) | (known if is_fragment else set())
        for attribute, wanted in selectors_of(tree):
            if wanted not in available:
                problems.append(f"{path}: {attribute} -> #{wanted} is not on the page")
    assert not problems, "\n".join(problems)


async def test_every_contacts_target_exists(make_web: WebFactory) -> None:
    harness = await make_web()
    box = box_of(harness)
    ids = []
    for first, last, email in (("Grace", "Hopper", "grace@navy.example"), ("Alan", "Turing", "")):
        saved = box.write(
            contacts.create_contact,
            contacts.ContactInput(
                first=first, last=last, emails=[("EmailAddress1", email)] if email else []
            ),
        )
        ids.append(saved.contact.mid)
    group = box.write(contacts.create_group, "Navy")
    box.write(contacts.add_to_group, group.mid, ids[0])
    browser = await browser_of(harness)
    await assert_every_target_exists(
        browser,
        "/contacts",
        [
            "/contacts",
            f"/contacts?list={group.mid}",
            f"/contacts/c/{ids[0]}",
            f"/contacts/c/{ids[0]}/edit",
            f"/contacts/c/{ids[1]}",
            "/contacts/new",
            "/contacts/settings",
        ],
        fragments=[
            "/contacts/list",
            f"/contacts/list?list={group.mid}",
            f"/contacts/c/{ids[0]}",
            f"/contacts/c/{ids[0]}/edit",
            f"/contacts/c/{ids[1]}",
            "/contacts/new",
            "/contacts/groups/new",
            f"/contacts/groups/{group.mid}/rename",
            f"/contacts/groups/{group.mid}/delete",
            f"/contacts/c/{ids[0]}/delete",
        ],
    )


async def test_every_reminders_target_exists(make_web: WebFactory) -> None:
    harness = await make_web()
    box = box_of(harness)
    zone = reminders.ZoneInfo("Europe/London")
    shopping = box.write(reminders.create_list, uid(harness), "Shopping", "green")
    one = box.write(
        reminders.create_reminder,
        zone,
        ReminderInput(title="Milk", list_fid=shopping.fid, due_date="2026-01-02"),
    ).reminder
    browser = await browser_of(harness)
    await assert_every_target_exists(
        browser,
        "/reminders",
        [
            "/reminders",
            "/reminders?list=today",
            "/reminders?list=all",
            "/reminders?list=completed",
            f"/reminders?list={shopping.fid}",
        ],
        fragments=[
            "/reminders/list?list=today",
            f"/reminders/list?list={shopping.fid}",
            f"/reminders/r/{one.mid}/edit?list=all",
            f"/reminders/r/{one.mid}/delete?list=all",
            "/reminders/lists/new",
            f"/reminders/lists/{shopping.fid}/edit",
            f"/reminders/lists/{shopping.fid}/delete",
        ],
    )


async def test_every_seeded_contact_opens_and_edits_with_valid_targets(
    make_web: WebFactory,
) -> None:
    from sqlalchemy import select

    from pyexchangeserver.store import Mailbox
    from pyexchangeserver.web.dev.contacts import seed

    harness = await make_web()
    box = box_of(harness)
    with box.factory.begin() as session:
        mailbox = session.scalar(select(Mailbox).where(Mailbox.id == box.mailbox_id))
        assert mailbox is not None
        seed(session, mailbox, address="alice@example.invalid", peer="bob@example.invalid")
    rows = box.read(contacts.list_contacts)
    browser = await browser_of(harness)
    paths = [f"/contacts/c/{row.mid}" for row in rows]
    paths += [f"/contacts/c/{row.mid}/edit" for row in rows]
    await assert_every_target_exists(browser, "/contacts", [], fragments=paths)


async def test_every_notes_target_exists(make_web: WebFactory) -> None:
    from pyexchangeserver.web.apps.notes import model as notes

    harness = await make_web()
    box = box_of(harness)
    recipes = box.write(notes.create_notes_folder, "Recipes")
    item = box.write(
        notes.add_note,
        recipes.fid,
        subject="Pancakes",
        body="<html><body><div>Pancakes</div></body></html>",
        native=2,
    )
    browser = await browser_of(harness)
    mid = item.mid
    await assert_every_target_exists(
        browser,
        "/notes",
        ["/notes", f"/notes?folder={recipes.fid}", f"/notes/n/{mid}", f"/notes/n/{mid}?folder=all"],
        fragments=[
            "/notes/list",
            f"/notes/list?folder={recipes.fid}",
            f"/notes/n/{mid}",
            f"/notes/n/{mid}/delete",
            "/notes/folders/new",
            f"/notes/folders/{recipes.fid}/rename",
            f"/notes/folders/{recipes.fid}/delete",
        ],
    )
