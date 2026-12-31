"""The composer as a person uses it: the shipped ``compose.js`` on the panel the server sent, its
requests made on the real server (``composer.py``). What the panel says has to be what is stored
and what is sent, whatever order the answers come in and whatever goes wrong on the way.

The cause behind most of these tests is one: every request of the panel reads and writes the same
draft, and each went its own way. Now they take turns."""

from __future__ import annotations

import json
import re
from email import message_from_bytes, policy
from typing import Any

import pytest
from sqlalchemy import select

from pyexchangeserver.store import (
    Item,
    OutboundMessage,
    SpecialFolder,
    User,
    delete_item,
    session_scope,
    touch_item,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail.sanitize import body_document
from pyexchangeserver.web.core.static import STATIC_ROOT

from ..harness import WebFactory, dev_config
from ..jsrunner import NO_RUNTIME, NODE
from . import composer as tab
from .composer import ATTACH, DISCARD, REMOVE, SAVE, SCHEDULE, SEND, SUGGEST, Composer, composer
from .helpers import Mail, add_contacts, tomorrow

pytestmark = pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)

FAR = "far@example.invalid"
LETTER = "<div>Dear Ann, the photo is attached.</div>"
MORE = LETTER + "<div>The house has four rooms.</div>"
FILES = [("offer.pdf", "application/pdf", b"offer"), ("salaries.xlsx", "text/plain", b"salaries")]
PHONE = "<p>Written on the phone</p>"
#: Where the focus goes differs between them, and with it what the panel does by itself.
ENGINES = pytest.mark.parametrize("engine", ["chromium", "webkit", "safari"])


def stored(mail: Mail, role: SpecialFolder = SpecialFolder.DRAFTS) -> list[dict[str, Any]]:
    """The messages in a role folder: the draft as every device has it, or what was sent."""
    with session_scope(mail.harness.factory) as session:
        folder = folder_by_role(session, mail.mailbox_id, role)
        assert folder is not None
        return [
            {
                "mid": item.mid,
                "subject": item.subject,
                "body": item.body or "",
                "to": [r.email_address for r in item.recipients if int(r.recipient_type) == 1],
                "files": [a.name for a in sorted(item.attachments, key=lambda a: a.attach_number)],
            }
            for item in session.scalars(
                select(Item).where(Item.folder_id == folder.id).order_by(Item.id)
            )
        ]


def sent(mail: Mail) -> list[dict[str, Any]]:
    return stored(mail, SpecialFolder.SENT)


def write_elsewhere(mail: Mail, page: Composer, body: str = PHONE) -> None:
    """The draft of the page is written on another device."""
    with session_scope(mail.harness.factory) as session:
        item = mail.item(session, page.mid)
        item.body = body
        touch_item(session, item)


def delete_elsewhere(mail: Mail, page: Composer) -> None:
    with session_scope(mail.harness.factory) as session:
        delete_item(session, mail.item(session, page.mid))


async def begin(page: Composer, text: str = LETTER) -> None:
    """A mail to one person, saved as a draft."""
    await page.to(FAR)
    await page.write(text)
    await page.tick(6)
    assert page.status == "Draft saved"


async def test_a_mail_with_a_file_is_written_saved_and_sent(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await page.subject("Lunch")
        await begin(page, "<div>Noon?</div>")
        assert [(d["subject"], d["to"]) for d in stored(mail)] == [("Lunch", [FAR])]
        await page.attach(("menu.pdf", b"%PDF menu"), kind="application/pdf")
        assert page.attached == ["menu.pdf"]
        await page.press("send")
        assert page.toasts == ["Message sent"] and not page.open
    assert stored(mail) == []
    (message,) = sent(mail)
    assert message["files"] == ["menu.pdf"] and "Noon?" in message["body"]
    with session_scope(harness.factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        assert json.loads(queued.envelope_to) == [FAR]


async def test_the_name_and_the_type_of_a_file_go_up_in_fields_of_their_own(mail_web) -> None:
    """What a browser does to a name in the header of the file's part cannot be undone. (It is there
    as well: a server that was set back to the version before reads it nowhere else.)"""
    harness, mail = mail_web
    name = '24" monitor; new; "best".pdf'
    async with composer(harness) as page:
        await page.to(FAR)
        await page.attach((name, b"%PDF"), kind="application/pdf")
        (upload,) = page.posted(ATTACH)
        assert upload.parts[-1][0] == "file" and upload.parts[-1][1]["name"] == name
        assert (upload.fields["file_name"], upload.fields["file_type"]) == (name, "application/pdf")
        assert page.attached == [name]
    assert stored(mail)[0]["files"] == [name]


# --------------------------------------------------------------------------------------------
# Who it goes to
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["Moor, Ben", "Sales: Anna", "10:30", 'Jo "JJ" Reed', "(c) [d] @e"]
)
async def test_a_name_arrives_as_it_was_written(mail_web, name) -> None:
    """In what goes out, in the copy in Sent and in the draft before that."""
    harness, mail = mail_web
    typed = '"' + name.replace('"', r"\"") + f'" <{FAR}>'
    async with composer(harness) as page:
        await page.to(typed)
        await page.write(LETTER)
        await page.press("save")
        assert page.chips["to"] == [name]
        mid = page.mid
    async with composer(harness, f"draft={mid}") as page:
        assert page.chips["to"] == [name]
        await page.write(MORE)
        await page.press("send")
        assert page.toasts == ["Message sent"]
    with session_scope(harness.factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        out = message_from_bytes(bytes(queued.mime_blob), policy=policy.default)
        assert [(a.display_name, a.addr_spec) for a in out["To"].addresses] == [(name, FAR)]


ANNA, JOANN = "anna@example.com", "joann@example.net"
BOOK = [("Joann", "Smith", "", JOANN), ("Anna", "Bell", "Bell, Anna", ANNA)]


def chosen(page: Composer) -> tuple[list[str], str]:
    """The chips in To, and what still stands in the field."""
    return page.chips["to"], page.typed["to"]


@pytest.mark.parametrize("key", ["Tab", "Enter", ",", ";"])
@pytest.mark.parametrize("looked", [True, False], ids=["the list is there", "typed on"])
async def test_an_address_is_the_one_that_was_typed(mail_web, looked, key) -> None:
    """The list has whoever has the text somewhere, and its first line is marked by itself:
    ann@example.net and Tab put Joann into To. So did anna@example.org, typed briskly, with the
    list for "anna@example." still there."""
    harness, mail = mail_web
    add_contacts(mail, *BOOK)
    async with composer(harness) as page:
        typed = "ann@example.net" if looked else "anna@example.org"
        for letter in typed if looked else "anna@example.":
            await page.type(letter)
            await page.tick(0.2)
        assert page.suggestions == ([JOANN] if looked else [f"> {ANNA}"])
        if not looked:
            await page.type("org")
            assert page.suggestions == [], "nobody in the list has what stands there now"
        assert await page.key(key, "#compose-to") is False
        assert chosen(page) == ([typed], "") and page.suggestions == []


@pytest.mark.parametrize("key", ["Tab", "Enter"])
async def test_a_part_of_a_name_takes_the_first_suggestion(mail_web, key) -> None:
    """Also when it is one letter further than the list that is on the screen."""
    harness, mail = mail_web
    add_contacts(mail, *BOOK)
    async with composer(harness) as page:
        await page.type("an")
        await page.tick(0.2)
        assert page.suggestions == [f"> {ANNA}", JOANN]
        await page.type("na b")
        assert page.suggestions == [f"> {ANNA}"]
        await page.key(key, "#compose-to")
        assert chosen(page) == (["Anna Bell"], "")
        # nobody of that name: it is what was typed, in red
        await page.type("zoe")
        await page.tick(0.2)
        assert page.suggestions == []
        await page.key(key, "#compose-to")
        assert chosen(page) == (["Anna Bell", "red zoe"], "")
        # and with nothing typed Tab goes to the next field
        await page.type("a")
        await page.tick(0.2)
        await page._do("fill", selector="#compose-to", text="")
        assert page.suggestions == []
        assert await page.key("Tab", "#compose-to") is True
        assert len(page.chips["to"]) == 2


@pytest.mark.parametrize("key", ["Tab", "Enter", ","])
async def test_whoever_moves_to_a_suggestion_means_it(mail_web, key) -> None:
    harness, mail = mail_web
    ball, bell = "anna@mail.test.example", "anna@mail.testing.example"
    add_contacts(mail, ("Anna", "Bell", "", bell), ("Anna", "Ball", "", ball))
    async with composer(harness) as page:
        await page.type("anna@mail.test")
        await page.tick(0.2)
        assert page.suggestions == [f"> {ball}", bell]
        await page.key("ArrowDown", "#compose-to")
        assert page.suggestions == [ball, f"> {bell}"]
        await page.key(key, "#compose-to")
        assert chosen(page) == (["Anna Bell"], "")
        # who goes on typing after that means the text again
        await page.type("anna@mail.test")
        await page.tick(0.2)
        await page.key("ArrowUp", "#compose-to")
        assert page.suggestions == [ball, f"> {bell}"]
        await page.type("i")
        assert page.suggestions == [f"> {bell}"]
        await page.type("ng.test")
        await page.key(key, "#compose-to")
        assert chosen(page) == (["Anna Bell", "anna@mail.testing.test"], "")


@pytest.mark.parametrize("key", [",", ";"])
async def test_a_comma_takes_no_suggestion(mail_web, key) -> None:
    """It ends what was typed. (Whoever is meant is chosen with Enter, or with the arrow keys.)"""
    harness, mail = mail_web
    add_contacts(mail, *BOOK)
    async with composer(harness) as page:
        await page.type("an")
        await page.tick(0.2)
        assert page.suggestions == [f"> {ANNA}", JOANN]
        await page.key(key, "#compose-to")
        assert chosen(page) == (["red an"], "")


async def test_escape_keeps_the_list_away(mail_web) -> None:
    """Also one that was to be asked for in a moment."""
    harness, mail = mail_web
    add_contacts(mail, *BOOK)
    async with composer(harness) as page:
        await page.type("an")
        await page.key("Escape", "#compose-to")
        await page.tick(0.5)
        assert page.suggestions == [] and page.typed["to"] == "an"


@pytest.mark.parametrize("key", ["Tab", "Enter"])
async def test_what_there_is_of_an_address_is_its_beginning(mail_web, key) -> None:
    """ann@exam and Tab: Joann was the only one with that in her address, and she was in To. What
    Enter takes is marked in the list, and here that is nobody."""
    harness, mail = mail_web
    add_contacts(mail, *BOOK)
    async with composer(harness) as page:
        await page.type("ann@exam")
        await page.tick(0.2)
        assert page.suggestions == [JOANN]
        await page.key(key, "#compose-to")
        assert chosen(page) == (["red ann@exam"], "")
        await page.type("anna@exam")
        await page.tick(0.2)
        assert page.suggestions == [f"> {ANNA}"]
        await page.key(key, "#compose-to")
        assert chosen(page) == (["red ann@exam", "Anna Bell"], "")
        # (who looks for the people of a place takes the first of them, or goes up to the last)
        await page.type("@example")
        await page.tick(0.2)
        assert page.suggestions[0].startswith("> ")
        first = page.suggestions[0]
        await page.key("ArrowUp", "#compose-to")
        assert page.suggestions[-1].startswith("> ") and page.suggestions[0] == first[2:]
        await page._do("fill", selector="#compose-to", text="ann@exam")
        assert page.suggestions == [JOANN]
        await page.key("ArrowUp", "#compose-to")
        assert page.suggestions == [f"> {JOANN}"]


CY, DEE, FIRM = "cy@mail.example.com", "dee@example.co.test", "info@firm.example.com.test"


@pytest.mark.parametrize("key", ["Tab", "Enter"])
@pytest.mark.parametrize(
    ("typed", "whom"),
    [
        (CY.removesuffix("ample.com"), "Cy Hill"),
        (CY.removesuffix("ple.com"), "Cy Hill"),
        (DEE.removesuffix(".test"), "Dee Ash"),
        (DEE.removesuffix("test"), "Dee Ash"),
        (DEE.removesuffix("est"), "Dee Ash"),
        (FIRM.removesuffix(".test"), None),  # (it ends as most addresses do)
        (FIRM.removesuffix("m.test"), "The Firm"),
        (ANNA.removesuffix("m"), None),  # (a whole one, although she is known)
        (CY.removesuffix("m"), None),
        (CY.removesuffix("ple.com") + ".test", None),
    ],
)
async def test_the_beginning_of_a_longer_domain_is_no_address(mail_web, typed, whom, key) -> None:
    """With two letters behind a dot it has the look of an address. Cy was in the list, but not
    marked, and the mail went to a domain nobody meant: "Message sent"."""
    harness, mail = mail_web
    others = [("Cy", "Hill", "", CY), ("Dee", "Ash", "", DEE), ("The", "Firm", "", FIRM)]
    add_contacts(mail, *BOOK, *others)
    async with composer(harness) as page:
        await page.type(typed)
        await page.tick(0.2)
        assert [line for line in page.suggestions if line.startswith("> ")] == (
            {"Cy Hill": [f"> {CY}"], "Dee Ash": [f"> {DEE}"], "The Firm": [f"> {FIRM}"], None: []}[
                whom
            ]
        )
        await page.key(key, "#compose-to")
        assert chosen(page) == ([whom or typed], "")


@pytest.mark.parametrize("key", ["Tab", "Enter"])
async def test_who_was_found_by_another_name_stays_in_the_list(mail_web, key) -> None:
    """A File As, or the second address of a user, finds somebody and is not shown. The next letter
    took the line off the list, and Enter pressed at once gave a red entry."""
    harness, mail = mail_web
    aliases = ["workshop@example.invalid", "office@example.invalid"]
    add_contacts(mail, ("Elizabeth", "Hall", "Lizzie", "eh@example.net"))
    ben = harness.add_user("ben@example.invalid", aliases=aliases)
    with session_scope(harness.factory) as session:
        session.get_one(User, ben.user_id).display_name = "Ben Moor"
    async with composer(harness) as page:
        for typed, further, whom in (
            ("liz", "zie", "Elizabeth Hall"),
            ("work", "sh", "Ben Moor"),
            ("work", "shop@exam", "Ben Moor"),
            ("o", "ffice", "Ben Moor"),  # (an "o" is in his name as well)
        ):
            await page.type(typed)
            await page.tick(0.2)
            assert len(page.suggestions) == 1
            await page.type(further)
            assert page.suggestions[0].startswith("> ")
            await page.key(key, "#compose-to")
            assert page.chips["to"].pop() == whom and page.typed["to"] == ""


async def test_an_address_that_is_gone_on_with_stays_one(mail_web) -> None:
    """The field is looked at a moment after it has lost the focus, as a click on a suggestion comes
    in between. Whoever was back in it by then found the beginning of the address in red."""
    harness, _mail = mail_web
    async with composer(harness) as page:
        await page.type("ann")
        await page.click_away()
        await page.type("@example")
        await page.tick(0.2)
        assert chosen(page) == ([], "ann@example")
        await page.type(".net")
        await page.click_away()
        assert chosen(page) == ([], "ann@example.net")
        await page.tick(0.2)
        assert chosen(page) == (["ann@example.net"], "")
        await page.type("ben@example.net")
        await page.other_window()
        await page.tick(0.2)
        assert chosen(page) == (["ann@example.net", "ben@example.net"], "")


async def test_the_list_stays_while_the_user_chooses_from_it(mail_web) -> None:
    """The answer for the last letter comes when the arrow key was pressed already: it does not
    put somebody else under the next Enter. Nor does one come after Escape."""
    harness, mail = mail_web
    add_contacts(mail, *BOOK, ("Ann", "Zed", "", "zed@example.net"))
    async with composer(harness) as page:
        await page.type("an")
        await page.tick(0.2)
        assert page.suggestions == ["> zed@example.net", ANNA, JOANN]
        page.hold.add(SUGGEST)
        await page.type("n")
        await page.tick(0.2)
        await page.key("ArrowDown", "#compose-to")
        await page.answer(SUGGEST)
        assert page.suggestions == ["zed@example.net", f"> {ANNA}", JOANN]
        await page.key("Enter", "#compose-to")
        assert chosen(page) == (["Anna Bell"], "")
        await page.type("ann")
        await page.tick(0.2)
        await page.key("Escape", "#compose-to")
        await page.answer(SUGGEST)
        assert page.suggestions == [] and page.typed["to"] == "ann"


async def test_somebody_with_the_very_address_has_a_name(mail_web) -> None:
    harness, mail = mail_web
    add_contacts(mail, *BOOK)
    async with composer(harness) as page:
        await page.type("Joann@Example.net")
        await page.tick(0.2)
        await page.key("Enter", "#compose-to")
        await page.type(f"Jo at work <{JOANN}>")  # (she has another one here)
        await page.tick(0.2)
        await page.key("Enter", "#compose-to")
        assert chosen(page) == (["Joann Smith", "Jo at work"], "")


async def test_a_comma_in_quotes_belongs_to_the_name(mail_web) -> None:
    harness, _mail = mail_web
    async with composer(harness) as page:
        await page.type(f'"Moor, Ben" <{FAR}>,ann@example.net;')
        assert chosen(page) == (["Moor, Ben", "ann@example.net"], "")


@pytest.mark.parametrize(
    "key", [{"isComposing": True}, {"keyCode": 229}], ids=["", "as Safari says it"]
)
async def test_the_enter_of_an_input_method_chooses_nobody(mail_web, key) -> None:
    """It takes over the word that is being written; whom it means is asked after that."""
    harness, mail = mail_web
    taro, hanako = "taro@example.net", "hanako@example.net"
    add_contacts(mail, ("太郎", "田中", "", taro), ("花子", "田中", "", hanako))
    async with composer(harness) as page:
        await page.compose("た", "たなか", "田中", taken=None)
        await page.tick(0.2)
        assert page.suggestions == [f"> {taro}", hanako]
        for name in ("Enter", "ArrowDown", "Escape", ","):
            assert await page.key(name, "#compose-to", **key) is True
        assert chosen(page) == ([], "田中") and page.suggestions == [f"> {taro}", hanako]
        await page.key("ArrowDown", "#compose-to")
        await page.key("Enter", "#compose-to")
        assert chosen(page) == (["田中花子"], "")
        # a name of nobody is no red chip before the next Enter
        await page.compose("ささき", "佐々木", taken="佐々木", **key)
        assert chosen(page) == (["田中花子"], "佐々木")
        await page.key("Enter", "#compose-to")
        assert chosen(page) == (["田中花子", "red 佐々木"], "")
        # a comma that comes with the word
        await page.compose("ann@example.net", "ann@example.net,", taken="ann@example.net,", **key)
        assert chosen(page) == (["田中花子", "red 佐々木", "ann@example.net"], "")


PASTED = {
    "a column": (
        "ann@one.example\r\nbob@two.example\r\n",
        ["ann@one.example", "bob@two.example"],
    ),
    "lines of a mail": (
        "Ann One <ann@one.example>\n\nbob@two.example,\n",
        ["Ann One", "bob@two.example"],
    ),
    "cells side by side": (
        "ann@one.example\tbob@two.example",
        ["ann@one.example", "bob@two.example"],
    ),
    "names and addresses": (
        "Ann One\tann@one.example\r\nMoor, Ben\tben@two.example\r\n",
        ["Ann One", "Moor, Ben"],
    ),
    "addresses and names": (
        "ann@one.example\tAnn One\nben@two.example\tMoor, Ben",
        ["Ann One", "Moor, Ben"],
    ),
    "first and last names": (
        "Ann\tOne\tann@one.example\n\tBen\t<ben@two.example>",
        ["Ann One", "Ben"],
    ),
    "two people in a row": (
        "Ann\tann@one.example\tBen\tben@two.example\ncy@three.example\tCy\tdee@four.example\tDee",
        ["Ann", "Ben", "Cy", "Dee"],
    ),
    "people with their own names": (
        "Ann One <ann@one.example>\tben@two.example\tBen",
        ["Ann One", "ben@two.example", "red Ben"],
    ),
    "a number is no name": (
        "17\tAnn One\t+44 20\tann@one.example",
        ["red 17", "red +44 20", "Ann One"],
    ),
    "what is no address": (
        "Guests\nann@one.example\nBen Two",
        ["red Guests", "ann@one.example", "red Ben Two"],
    ),
    "a list that was wrapped inside a name": (
        "Ann One <ann@one.example>, Ben\r\n Two <ben@two.example>,\r\n Cy <cy@three.example>",
        ["Ann One", "Ben Two", "Cy"],
    ),
    "a list that was wrapped before an address": (
        "Ann One\n<ann@one.example>, ben@two.example",
        ["Ann One", "ben@two.example"],
    ),
    "one person in two lines": ("Ann One\n<ann@one.example>\n", ["Ann One"]),
    "a header that was wrapped with a tab": (
        "Ann One <ann@one.example>, Ben\r\n\tTwo <ben@two.example>,\r\n\t<cy@three.example>",
        ["Ann One", "Ben Two", "cy@three.example"],
    ),
    "one person, wrapped with a tab": ('"One, Ann"\r\n\t<ann@one.example>', ["One, Ann"]),
    # (three people, and not one with a long name)
    "with and without names": (
        "ann@one.example\nBen Two <ben@two.example>\n<cy@three.example>",
        ["ann@one.example", "Ben Two", "cy@three.example"],
    ),
    "somebody whose address ends with the next one": (
        "joann@one.example\nAnn <ann@one.example>, ben@two.example",
        ["joann@one.example", "Ann", "ben@two.example"],
    ),
    "addresses for names, as Outlook has them": (
        "Ann@One.example <ann@one.example>,\n'ben@two.example' <ben@two.example>",
        ["Ann@One.example", "'ben@two.example'"],
    ),
    "a wrapped list with an address for a name": (
        "Cy@Three.Example <cy@three.example>, Ann\r\n One <ann@one.example>,"
        " Sales @ Two <ben@two.example>",
        ["Cy@Three.Example", "Ann One", "Sales @ Two"],
    ),
    "one person with an address for a name": (
        "'ben@two.example'\n <ben@two.example>",
        ["'ben@two.example'"],
    ),
    "a comma is missing at the end of a line": (
        "Ann One <ann@one.example>, ben@two.example\nCy <cy@three.example>",
        ["Ann One", "ben@two.example", "Cy"],
    ),
    "a name without an address, and somebody else": (
        "Ann One\nBen Two <ben@two.example>",
        ["red Ann One", "Ben Two"],
    ),
    "cells with a comma at the end": (
        "Ann One\tann@one.example,\nBen Two\t<ben@two.example>;",
        ["Ann One", "Ben Two"],
    ),
    "a dot at the end": (
        "ann@one.example.\nben@two.example",
        ["red ann@one.example.", "ben@two.example"],
    ),
    "two dots": (
        "Ann One <ann@one..example>\nben@two.example",
        ["red Ann One", "ben@two.example"],
    ),
}


@pytest.mark.parametrize("which", PASTED)
async def test_pasted_lines_and_cells_are_one_person_each(mail_web, which) -> None:
    """A field of one line makes one text of them, and that was one red chip."""
    harness, mail = mail_web
    add_contacts(mail, *BOOK)
    text, people = PASTED[which]
    async with composer(harness) as page:
        await page.paste(text)
        assert chosen(page) == (people, "")
        assert page.steps == []
        # beside somebody who was typed already
        await page.type("an")
        await page.tick(0.2)
        await page.paste(text)
        assert chosen(page) == ([*people, "red an", *people], "") and page.suggestions == []
        await page.tick(6)
        assert page.steps == ["save"], "they are in the draft"


async def test_one_pasted_line_goes_into_the_field(mail_web) -> None:
    harness, _mail = mail_web
    async with composer(harness) as page:
        await page.paste("ann@one.example\r\n")  # (one cell)
        assert chosen(page) == ([], "ann@one.example")
        await page.key("Enter", "#compose-to")
        await page.paste("Ben Two <ben@two.example>; cy@three.example")
        assert chosen(page) == (["ann@one.example", "Ben Two", "cy@three.example"], "")


async def test_the_addresses_of_pasted_cells_are_those_beside_the_names(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await page.paste("Moor, Ben\tben@two.example\r\nAnn One\tann@one.example")
        await page.write(LETTER)
        await page.press("send")
        assert page.toasts == ["Message sent"]
    with session_scope(harness.factory) as session:
        (item,) = session.scalars(select(Item).where(Item.mid == sent(mail)[0]["mid"]))
        people = [(r.display_name, r.email_address) for r in item.recipients if r.recipient_type]
    assert people == [("Moor, Ben", "ben@two.example"), ("Ann One", "ann@one.example")]


# --------------------------------------------------------------------------------------------
# The format bar
# --------------------------------------------------------------------------------------------

#: The buttons that switch something on and off: what they say, the tag, and the editor's own ways
#: to put it in and to take it out.
TOGGLES = {
    "bold": ("Bold", "B", "bold", "removeBold"),
    "italic": ("Italic", "I", "italic", "removeItalic"),
    "underline": ("Underline", "U", "underline", "removeUnderline"),
    "strikethrough": ("Strikethrough", "S", "strikethrough", "removeStrikethrough"),
    "bullets": ("Bulleted list", "UL", "makeUnorderedList", "removeList"),
    "numbers": ("Numbered list", "OL", "makeOrderedList", "removeList"),
    "quote": ("Quote", "BLOCKQUOTE", "increaseQuoteLevel", "removeQuote"),
}


@ENGINES
@pytest.mark.parametrize("name", TOGGLES)
async def test_a_button_of_the_format_bar_switches_off_again(mail_web, name, engine) -> None:
    """The editor's bold() only ever adds: a second press put another <b> into the first, and what
    was written after it was bold too. The button shows which it is, and the text keeps the focus:
    a format without a letter yet goes when the focus does."""
    harness, _mail = mail_web
    label, tag, put, take = TOGGLES[name]
    async with composer(harness, engine=engine) as page:
        await page.press("format")
        await page.write(LETTER)
        assert page.pressed == []
        await page.format(name)
        assert (page.asked, page.pressed, page.focus) == ([put], [label], "compose-editor")
        await page.format(name)
        assert (page.asked, page.pressed, page.focus) == ([put, take], [], "compose-editor")
        # and text that has it already
        await page.cursor_in(tag)
        assert page.pressed == [label]
        await page.format(name)
        assert (page.asked, page.pressed) == ([put, take, take], [])


@ENGINES
async def test_the_format_bar_shows_what_the_cursor_is_in(mail_web, engine) -> None:
    """Bold and Italic before the first letter: a press that took the focus from the text took Bold
    out again."""
    harness, _mail = mail_web
    async with composer(harness, engine=engine) as page:
        await page.press("format")
        await page.write(LETTER)
        await page.format("bold")
        await page.format("italic")
        assert page.pressed == ["Bold", "Italic"]
        await page.cursor_in("UL")
        assert page.pressed == ["Bulleted list"]
        await page.format("numbers")  # the other kind of list, in place of this one
        assert page.asked[2:] == ["makeOrderedList"] and page.pressed == ["Numbered list"]
        await page.cursor_in()
        assert page.pressed == []


# --------------------------------------------------------------------------------------------
# What is written, and what is pasted into it
# --------------------------------------------------------------------------------------------


def copied(words: str, own: str, *, orphans: str) -> str:
    """Words as Chromium and WebKit put them on the clipboard: their look is written out. ``own``
    is what the page gave them, the rest goes with every copy."""
    return (
        f'<span style="{own}; font-family: Helvetica, sans-serif; font-size: 14px; orphans: '
        f'{orphans}; text-align: start; widows: 2; display: inline !important">{words}</span>'
    )


def test_a_mail_is_written_on_the_sheet_it_is_read_on() -> None:
    """Also in dark mode: on the dark panel a quoted mail with black letters could not be read."""
    css = (STATIC_ROOT / "css" / "mail.css").read_text()
    (sheet,) = re.findall(r"^\.compose-editor \{ (color-scheme: .*) \}$", css, re.MULTILINE)
    scheme, color, ground = sheet.rstrip(";").split("; ")
    assert scheme == "color-scheme: light"
    reader = body_document("").replace(":", ": ")
    assert "html{color-scheme: light}" in reader
    assert f"{ground};{color};" in reader


async def test_words_of_our_own_pages_come_without_their_look(mail_web) -> None:
    """In dark mode they are light on a dark ground, and that is how Bob got the time of a lunch
    that was copied from the calendar. The stylesheet of every page marks what is copied there."""
    tokens = (STATIC_ROOT / "css" / "tokens.css").read_text()
    marks = re.findall(r"^body \{[^}]*\borphans: (\d+);", tokens, re.MULTILINE)
    assert len(marks) == 1 and marks[0] != "2", "2 is what every other page has"
    harness, _mail = mail_web
    dark = "color: rgb(237, 243, 255); background-color: rgb(29, 42, 62)"
    link = '<a class="field" style="color: rgb(146, 183, 255)" href="{}">{}</a>'
    async with composer(harness) as page:
        await page.write("Lunch: ")
        await page.paste_html(copied("12:30 PM", dark, orphans=marks[0]))
        address = link.format("https://webmail.test/mail/compose?to=sam@x.org", "sam@x.org")
        place = link.format("https://cafe.example/", "Café")
        await page.paste_html(copied(f" with {address} at {place}", dark, orphans=marks[0]))
        assert page.html == (
            "Lunch: <span>12:30 PM</span><span> with sam@x.org at "
            '<a href="https://cafe.example/">Café</a></span>'
        )


async def test_the_colours_of_words_copied_from_a_mail_stay(mail_web) -> None:
    harness, _mail = mail_web
    async with composer(harness) as page:
        for own in (
            "color: red; background-color: rgb(255, 255, 255)",
            "color: rgb(255, 255, 255); background-color: rgb(24, 49, 83)",
        ):
            for orphans in ("2", "auto", "30"):
                words = copied("urgent", own, orphans=orphans)
                await page.write("")
                await page.paste_html(words)
                assert page.html == words


TEXT, HTML, RTF, PNG = "text/plain", "text/html", "text/rtf", "image/png"
CELLS = "<table><tr><td>400</td></tr></table>"
FROM_WORD = '<p><img width=200 src="file:///C:/Temp/clip_image002.png"></p>'
FROM_A_PAGE = '<IMG src="https://shop.example/chair.png">'


@pytest.mark.parametrize(
    ("types", "html", "refused"),
    [
        pytest.param([TEXT, HTML, RTF, PNG], CELLS, False, id="cells of Excel"),
        pytest.param([TEXT, HTML, PNG], CELLS, False, id="cells of another program"),
        pytest.param([TEXT, HTML], "<p>words</p>", False, id="words"),
        pytest.param([PNG], "", True, id="a screenshot"),
        pytest.param([HTML, PNG], FROM_A_PAGE, True, id="a picture out of a page"),
        pytest.param([TEXT, HTML, PNG], FROM_A_PAGE, True, id="one with its text beside it"),
        pytest.param([TEXT, PNG], "", True, id="a picture file, with its name"),
        pytest.param([HTML, RTF, PNG], FROM_WORD, True, id="a picture out of Word"),
        pytest.param([TEXT, HTML, RTF, PNG], f"Look: {FROM_WORD}", True, id="with words"),
    ],
)
async def test_only_a_picture_is_called_one(mail_web, types, html, refused) -> None:
    """A spreadsheet puts a picture of the cells beside them. The table was pasted, and the panel
    said that pasted images are not supported."""
    harness, _mail = mail_web
    async with composer(harness) as page:
        await page._do("pasteTypes", types=types, html=html)
        said = "Pasted images are not supported. Attach the file instead."
        assert page.status == (said if refused else "")


# --------------------------------------------------------------------------------------------
# The panel stays where it is
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("phone", [False, True], ids=["wide", "phone"])
async def test_back_leaves_the_panel_and_on_a_phone_closes_it(mail_web, phone) -> None:
    """There it covers the page that Back changes: the button seemed dead, and the next one left
    webmail."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await page.back(phone=phone)
        assert page.open is not phone  # (there is nothing to keep)
    async with composer(harness) as page:
        await page.to(FAR)
        await page.write(LETTER)
        await page.back(phone=phone)
        assert page.open and page.question is phone
        if phone:
            await page.choose("cancel")
            assert page.open and page.html == LETTER
            await page.write(MORE)
            await page.back(phone=phone)
            await page.choose("save")
            assert not page.open
            assert stored(mail)[0]["to"] == [FAR] and "four rooms" in stored(mail)[0]["body"]


async def test_a_folder_does_not_take_the_panel_off_the_screen(mail_web) -> None:
    """This is the page that a plain link gives: the menu of a message, an address, Contacts, the
    start page. The panel stood in what every folder, the search and Back replace."""
    harness, mail = mail_web
    async with composer(harness, f"reply={mail.deliver(subject='Question')}") as page:
        await page.write(MORE)
        await page.open_folder()
        assert page.open
        await page.press("send")
        assert page.toasts == ["Message sent"]


async def test_a_panel_that_ends_late_does_not_forget_the_next_message(mail_web) -> None:
    """A save is on its way when the user throws the message away and begins another one. The
    answer says that the first was sent, in another window: the page forgot the second one with
    it, and closing the tab asked nothing and saved nothing."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(SAVE)
        await page.write(MORE)
        await page.click_away()
        async with composer(harness, f"draft={page.mid}") as window:
            await window.write(MORE)
            await window.press("send")
            assert window.toasts == ["Message sent"]
        await page.press("close")
        await page.choose("discard")
        await page.open_another()
        await page.write("<div>Important words</div>")
        await page.answer(SAVE)
        assert page.toasts[0] == "Message sent" and page.open
        page.hold.clear()
        assert await page.leave() is True
    assert ["Important words" in draft["body"] for draft in stored(mail)] == [True]


# --------------------------------------------------------------------------------------------
# One request at a time
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["send", "close", "discard"])
async def test_the_editor_goes_with_its_panel(mail_web, how) -> None:
    """It listens on the document: the whole panel stayed in the memory of the tab, one more with
    each mail."""
    harness, _mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        assert not page.destroyed
        if how == "send":
            await page.press("send")
        else:
            await page.write(MORE)
            await page.press("close")
            await page.choose("save" if how == "close" else "discard")
        assert not page.open and page.destroyed


@ENGINES
async def test_saves_uploads_and_removals_take_turns(mail_web, engine) -> None:
    """Each is made when the one before it is answered, with the draft as it is by then: the
    change number in it is that of the answer before."""
    harness, mail = mail_web
    async with composer(harness, engine=engine) as page:
        await begin(page)
        await page.attach(("old.txt", b"old"))
        page.hold = {SAVE, ATTACH, REMOVE}
        await page.write(MORE)
        await page.click_away()
        await page.attach(("one.txt", b"one"), ("two.txt", b"two"))
        await page.take_off("old.txt")
        await page.write(MORE + "<div>Bye.</div>")
        order = [SAVE, ATTACH, ATTACH, REMOVE]
        if engine == "chromium":  # (the line takes the focus with it out of the panel: a save)
            order.insert(1, SAVE)
        for path in order:
            assert [r.path for r in page.held] == [path]
            await page.answer(path)
        page.hold.clear()
        await page.tick(31)
        assert page.attached == ["one.txt", "two.txt"] and page.status == "Draft saved"
    known = [r.json["cn"] for r in page.requests]
    assert [int(r.fields["cn"]) for r in page.requests[1:]] == known[:-1]
    assert [int(r.fields["step"]) for r in page.requests] == list(range(1, len(known) + 1))
    (draft,) = stored(mail)
    assert draft["files"] == ["one.txt", "two.txt"] and "Bye." in draft["body"]


async def test_a_save_that_waits_already_is_not_queued_twice(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.attach(("film.mov", b"film"))
        page.hold.add(REMOVE)
        await page.take_off("film.mov")
        for text in ("a", "b", "c"):
            await page.write(LETTER + text)
            await page.click_away()
            await page.press("save")
            assert page.status == "Saving…"
        await page.answer(REMOVE)
        assert page.steps == ["save", "attach", "remove", "save"]
        assert page.status == "Draft saved"
    assert stored(mail)[0]["body"].rstrip().endswith("</div>c</body></html>")


async def test_a_save_goes_before_the_files_that_wait(mail_web) -> None:
    """Twenty photos are on their way: what is typed meanwhile is not kept waiting for the last."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await page.attach(("0.jpg", b"0"))
        page.hold = {ATTACH, REMOVE}
        await page.take_off("0.jpg")
        await page.attach(("1.jpg", b"1"), ("2.jpg", b"2"), ("3.jpg", b"3"))
        await page.write(MORE)
        await page.click_away()
        await page.answer(REMOVE)
        assert page.steps == ["save", "attach", "remove", "save", "attach"]
        assert "four rooms" in stored(mail)[0]["body"]


async def test_a_request_without_an_answer_ends(mail_web) -> None:
    """Everything else waits for it."""
    harness, mail = mail_web
    async with composer(harness) as page:
        page.hold.add(SAVE)
        await page.to(FAR)
        await page.write(LETTER)
        await page.tick(6)
        await page.tick(118)
        assert page.status == "Saving…"
        page.hold.clear()
        await page.tick(2)
        assert page.status == "Could not save. Will try again."
        await page.tick(6)
        assert page.status == "Draft saved"
        # what the first request says when it arrives at last is old
        await page.write(MORE)
        await page.tick(31)
        await page.arrive(page.waiting(SAVE))
    (draft,) = stored(mail)
    assert "four rooms" in draft["body"]


async def test_an_upload_ends_when_nothing_of_it_moves_any_more(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("film.mov", b"film"))
        for loaded in (10, 20, 30):
            await page.tick(55)
            await page.progress(ATTACH, loaded, 100)
        await page.tick(59)
        assert page.files[0]["going"]
        await page.tick(2)
        assert page.files[0]["failed"] and page.files[0]["line"] == "film.mov— could not upload"
        # once all of it is out, the server gets the time of any other answer
        page.held.clear()
        await page.attach(("film.mov", b"film"))
        await page.progress(ATTACH, 100, 100)
        await page.tick(119)
        assert page.files[0]["going"]
        await page.answer(ATTACH)
        assert page.attached == ["film.mov"] and len(page.files) == 1
    assert stored(mail)[0]["files"] == ["film.mov"]


# --------------------------------------------------------------------------------------------
# What is typed while a file goes up
# --------------------------------------------------------------------------------------------


@ENGINES
@pytest.mark.parametrize(
    "then",
    [
        "a pause",
        "a click elsewhere",
        "Save",
        "out of sight",
        "Close, Save",
        "Send",
        "Send, a finger",
    ],
)
async def test_what_is_typed_while_a_file_goes_up_is_saved_beside_it(
    mail_web, then, engine
) -> None:
    """A film takes minutes. The words waited for its end, with "Saving…" on the panel, and were
    lost when the user signed out: the save a page makes when it goes came after the session."""
    harness, mail = mail_web
    async with composer(harness, engine=engine) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("film.mov", b"film"), ("photo.jpg", b"photo"))
        await page.write(MORE)
        if then == "a pause":
            await page.tick(31)
        elif then == "a click elsewhere":
            await page.click_away()
        elif then == "Save":
            await page.press("save")
        elif then == "out of sight":
            await page.look(away=True)
        elif then == "Close, Save":
            await page.press("close")
            await page.choose("save")
        elif then == "Send":
            await page.press("send")
        else:
            await page.tap("send")
        assert page.steps == ["save", "attach", "save"] and page.files[0]["going"]
        sending = then.startswith("Send")
        assert page.status == (
            "Sending…" if sending else "Saving…" if then == "Close, Save" else "Draft saved"
        )
        assert "four rooms" in stored(mail)[0]["body"]
        page.hold.clear()
        await page.answer(ATTACH)
        assert page.steps[3] == "attach" and not page.conflict
        if sending:
            assert page.toasts == ["Message sent"]
        elif then == "Close, Save":
            assert page.toasts == ["Draft saved"] and not page.open
        else:
            assert page.attached == ["film.mov", "photo.jpg"] and len(page.files) == 2
            assert len(page.steps) == 4, "everything is saved"
    (message,) = sent(mail) if sending else stored(mail)
    assert message["files"] == ["film.mov", "photo.jpg"] and "four rooms" in message["body"]


async def test_what_was_typed_while_the_draft_for_a_file_was_made_goes_beside_the_file(
    mail_web,
) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        page.hold = {SAVE, ATTACH}
        await page.to(FAR)
        await page.attach(("film.mov", b"film"))
        await page.write(LETTER)
        await page.click_away()
        assert page.steps == ["save"]
        page.hold.remove(SAVE)
        await page.answer(SAVE)
        assert page.steps == ["save", "attach", "save"]
        assert "the photo is attached" in stored(mail)[0]["body"]
        await page.answer(ATTACH)
        assert page.attached == ["film.mov"] == stored(mail)[0]["files"]


async def test_what_is_typed_while_send_waits_for_a_file_is_saved_as_well(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        page.hold = {SAVE, ATTACH}
        await page.to(FAR)
        await page.attach(("film.mov", b"film"))  # (the draft for it is being made)
        await page.press("send")
        await page.write(LETTER)
        page.hold.remove(SAVE)
        await page.answer(SAVE)
        assert page.steps == ["save", "attach"]
        await page.tick(31)
        assert page.steps == ["save", "attach", "save"] and page.status == "Sending…"
        assert "the photo is attached" in stored(mail)[0]["body"]
        await page.write(MORE)
        await page.click_away()
        assert page.steps == ["save", "attach", "save", "save"] and page.status == "Sending…"
        assert "four rooms" in stored(mail)[0]["body"]
        await page.answer(ATTACH)
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["film.mov"] and "four rooms" in sent(mail)[0]["body"]


@pytest.mark.parametrize("done", ["the save first", "the file first"])
@pytest.mark.parametrize("answered", ["the save first", "the file first"])
async def test_a_save_and_the_file_it_goes_beside_come_in_any_order(
    mail_web, done, answered
) -> None:
    """They have a connection each. An answer from before the other one does not put the list of
    files back."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold = {SAVE, ATTACH}
        await page.attach(("film.mov", b"film"))
        await page.write(MORE)
        await page.click_away()
        await page.write(MORE + "<div>And a garden.</div>")
        await page.click_away()
        assert [r.path for r in page.held] == [ATTACH, SAVE], "one beside it"
        order = {"the save first": [SAVE, ATTACH], "the file first": [ATTACH, SAVE]}
        for path in order[done]:
            await page.arrive(page.waiting(path))
        page.hold.clear()
        for path in order[answered]:
            await page.answer(path)
        assert page.attached == ["film.mov"] == stored(mail)[0]["files"] and len(page.files) == 1
        assert not page.conflict and page.cn == max(r.json["cn"] for r in page.requests)
        assert page.status == "Draft saved" and "garden" in stored(mail)[0]["body"]
        await page.press("send")
        assert page.toasts == ["Message sent"]
    (message,) = sent(mail)
    assert message["files"] == ["film.mov"] and "garden" in message["body"]


@pytest.mark.parametrize("then", ["send", "wait"])
async def test_a_save_whose_answer_was_lost_beside_a_file_is_asked_after(mail_web, then) -> None:
    """The answer to the file does not say what became of the words. They were taken back, and
    nobody would have taken them out of the draft."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("film.mov", b"film"))
        page.lose.append(SAVE)
        await page.write(MORE)
        await page.click_away()
        assert page.status == "Could not save. Will try again."
        await page.write(LETTER)
        await page.answer(ATTACH)
        assert page.attached == ["film.mov"] and "four rooms" in stored(mail)[0]["body"]
        if then == "send":
            await page.press("send")
            assert page.toasts == ["Message sent"]
        else:
            await page.tick(31)
            assert page.status == "Draft saved"
    (message,) = sent(mail) if then == "send" else stored(mail)
    assert message["files"] == ["film.mov"] and "four rooms" not in message["body"]


@pytest.mark.parametrize("file", ["in time", "too late"])
async def test_an_upload_whose_answer_was_lost_beside_a_save_is_asked_after(mail_web, file) -> None:
    """The answer to the save that went beside it, and says that the draft has no such file, is
    older than that."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold = {SAVE, ATTACH}
        await page.attach(("film.mov", b"film"))
        await page.write(MORE)
        await page.click_away()
        await page.arrive(page.waiting(SAVE))
        if file == "in time":
            await page.arrive(page.waiting(ATTACH))
        page.hold.clear()
        upload = page.waiting(ATTACH)
        await page.drop(ATTACH)
        await page.answer(SAVE)
        assert [f["line"] for f in page.files] == ["film.mov— could not upload"]
        await page.tick(31)
        if file == "in time":
            assert page.attached == ["film.mov"] and len(page.files) == 1
        else:  # (the page has given it up)
            await page.arrive(upload)
            assert (upload.answer or {})["status"] == 422 and page.files[0]["failed"]
        assert page.status == "Draft saved"
        assert stored(mail)[0]["files"] == page.attached


async def test_dont_save_waits_for_the_save_beside_a_file(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold = {SAVE, ATTACH}
        await page.attach(("film.mov", b"film"))
        await page.write(MORE)
        await page.click_away()
        await page.press("close")
        await page.choose("discard")
        assert page.steps == ["save", "attach", "save"]
        page.hold.clear()
        await page.answer(SAVE)
        assert page.steps[-1] == "discard" and stored(mail) == []
        await page.arrive(page.waiting(ATTACH))
    assert stored(mail) == []


@pytest.mark.parametrize("press", ["", "send", "close"])
@pytest.mark.parametrize(
    ("done", "answered"),
    [
        ("before the change", "before the choice"),
        ("before the change", "after the choice"),
        ("before the choice", "before the choice"),
        ("before the choice", "after the choice"),
        ("after the choice", "after the choice"),
    ],
)
async def test_a_change_elsewhere_is_seen_while_a_file_goes_up(
    mail_web, done, answered, press
) -> None:
    """The panel asks once, the file is there after "Keep mine", and what waited for it says why
    it does not go."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("film.mov", b"film"))
        if press == "send":
            await page.press("send")
        elif press == "close":
            await page.press("close")
            await page.choose("save")
        if done == "before the change":
            await page.arrive(page.waiting(ATTACH))
        write_elsewhere(mail, page)
        await page.write(MORE)
        await page.click_away()
        assert page.conflict and page.files[0]["going"] and "phone" in stored(mail)[0]["body"]
        if press:
            assert page.status == "Choose Keep mine or Reload first." and not page.sending
        page.hold.clear()
        if done == "before the choice":  # (it is refused)
            await page.arrive(page.waiting(ATTACH))
        if answered == "before the choice":
            await page.answer(ATTACH)
            assert page.conflict
        await page.press("keep")
        assert not page.conflict and page.status == "Draft saved"
        assert "four rooms" in stored(mail)[0]["body"]
        if answered == "after the choice":
            await page.answer(ATTACH)
        assert not page.conflict and page.attached == ["film.mov"] and len(page.files) == 1
        assert page.steps.count("attach") == (2 if done == "before the choice" else 1)
        assert page.open and stored(mail)[0]["files"] == ["film.mov"]
        await page.press("send")
        assert page.toasts == ["Message sent"]
    (message,) = sent(mail)
    assert message["files"] == ["film.mov"] and "four rooms" in message["body"]


async def test_a_change_that_the_save_and_the_file_both_meet_is_asked_about_once(mail_web) -> None:
    """The answer to the file comes first. Asked about then, the user would have answered before the
    save beside it said the same."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold = {SAVE, ATTACH}
        await page.attach(("film.mov", b"film"))
        await page.write(MORE)
        await page.click_away()
        write_elsewhere(mail, page)
        page.hold.clear()
        asked = 0
        for path in (ATTACH, SAVE):
            await page.answer(path)
            if page.conflict:
                asked += 1
                await page.press("keep")
        assert asked == 1 and not page.conflict and page.status == "Draft saved"
        assert page.attached == ["film.mov"] and len(page.files) == 1
    (draft,) = stored(mail)
    assert draft["files"] == ["film.mov"] and "four rooms" in draft["body"]


@pytest.mark.parametrize("upload", ["done", "after it", "after the choice"])
async def test_a_draft_deleted_elsewhere_while_a_file_goes_up_is_made_anew_with_it(
    mail_web, upload
) -> None:
    """Whatever became of the file in the old draft, it goes into the new one."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("film.mov", b"film"))
        if upload == "done":
            await page.arrive(page.waiting(ATTACH))
        delete_elsewhere(mail, page)
        await page.write(MORE)
        await page.click_away()
        assert page.gone and page.files[0]["going"]
        page.hold.clear()
        if upload == "after the choice":
            await page.press("savenew")
            assert not page.gone and page.status == "Draft saved"
        await page.answer(ATTACH)
        if upload != "after the choice":
            assert page.gone and page.files[0]["going"], "it waits for the choice"
            await page.press("savenew")
        assert not page.gone and page.attached == ["film.mov"] and len(page.files) == 1
        await page.press("send")
        assert page.toasts == ["Message sent"]
    (message,) = sent(mail)
    assert message["files"] == ["film.mov"] and "four rooms" in message["body"]


# --------------------------------------------------------------------------------------------
# What failed stays on the screen
# --------------------------------------------------------------------------------------------


async def test_a_file_that_is_not_attached_says_so_until_the_user_has_dealt_with_it(
    make_web: WebFactory,
) -> None:
    """The line went with the next answer that listed the files, and the mail without the file."""
    harness = await make_web(config=dev_config(web_max_body_bytes=3_000_000))
    mail = Mail(harness)
    film, tickets = ("film.mov", b"f" * 3_000_001), ("tickets.txt", b"tickets")
    async with composer(harness) as page:
        await begin(page)
        await page.attach(film, ("plan.txt", b"plan"))
        page.offline.append(ATTACH)
        await page.attach(tickets)
        await page.write(MORE)
        await page.tick(31)
        lines = [f["line"] for f in page.files]
        assert lines == [
            "plan.txt4 bytes",
            "film.mov— too big (2.9 MB at most)",
            "tickets.txt— could not upload",
        ]
        # the same file once more takes the place of the line, and the x takes a line off
        await page.attach(film)
        await page.attach(tickets)
        assert [(f["name"], f["failed"]) for f in page.files] == [
            ("plan.txt", False),
            ("tickets.txt", False),
            ("film.mov", True),
        ]
        await page.press("send")
        assert page.open and page.status == (
            "“film.mov” is too big (2.9 MB at most). Remove it from the list."
        )
        await page.take_off("film.mov")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["plan.txt", "tickets.txt"]


async def test_of_two_files_that_look_the_same_the_one_that_failed_says_so(mail_web) -> None:
    """The line of the first went with that of the second, and one of the two was sent."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.offline.append(ATTACH)
        await page.attach(("scan.pdf", b"page one"), ("scan.pdf", b"page two"))
        assert page.attached == ["scan.pdf"] == stored(mail)[0]["files"]
        assert [f["line"] for f in page.files if f["failed"]] == ["scan.pdf— could not upload"]
        await page.press("send")
        assert page.open and page.status.startswith("“scan.pdf” is not attached.")


async def test_a_file_that_had_got_there_is_attached_once(mail_web) -> None:
    """The answer to its upload was lost. The user attaches it again, as the panel asks for, and the
    page finds the first one when it looks how the draft is."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.lose.append(ATTACH)
        await page.attach(("plan.pdf", b"plan"))
        await page.press("send")
        assert page.status.startswith("“plan.pdf” is not attached.")
        await page.attach(("plan.pdf", b"plan"))
        assert page.attached == ["plan.pdf"] == stored(mail)[0]["files"] and len(page.files) == 1
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["plan.pdf"]


async def test_an_upload_whose_answer_makes_no_sense_is_not_taken_for_one(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("a.txt", b"a"))
        odd = {"ok": True, "mid": page.mid, "cn": page.cn, "attachments": 1}
        for text in ("<h1>502 Bad Gateway</h1>", json.dumps(odd)):
            request = page.waiting(ATTACH)
            page.held.remove(request)
            await page._do("answer", id=request.id, status=200, text=text)
            assert [f["line"] for f in page.files] == ["a.txt— could not upload"]
            await page.press("send")
            assert page.status.startswith("“a.txt” is not attached.")
            await page.attach(("a.txt", b"a"))
        await page.answer(ATTACH)
        assert page.attached == ["a.txt"] and len(page.files) == 1
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["a.txt"]


async def test_a_panel_that_states_no_sizes_is_understood(mail_web, monkeypatch) -> None:
    """The server was set back to an older version under an open page: the panel it sends has the
    files without their sizes, and none of them is missing."""
    harness, mail = mail_web
    tree = tab._tree

    def without_sizes(element: Any) -> list[Any]:
        element.attrib.pop("data-size", None)
        return tree(element)

    monkeypatch.setattr(tab, "_tree", without_sizes)
    mid = mail.deliver(subject="Offer", text="see", attachments=FILES)
    async with composer(harness, f"forward={mid}") as page:
        await begin(page)
        assert page.attached == ["offer.pdf", "salaries.xlsx"] and len(page.files) == 2
    async with composer(harness, f"draft={stored(mail)[0]['mid']}") as page:
        await page.write(MORE)
        await page.tick(31)
        assert page.status == "Draft saved"
        assert page.attached == ["offer.pdf", "salaries.xlsx"] and len(page.files) == 2


async def test_a_file_that_could_not_be_taken_off_says_so_until_it_is_gone(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.attach(("offer.pdf", b"offer"), ("salaries.xlsx", b"salaries"))
        page.offline.append(REMOVE)
        await page.take_off("salaries.xlsx")
        assert page.files[1]["line"] == "salaries.xlsx8 bytes— could not be removed"
        await page.write(MORE)
        await page.tick(31)
        assert page.files[1]["failed"]
        await page.press("send")
        assert page.open and page.status.startswith("“salaries.xlsx” could not be removed.")
        await page.take_off("salaries.xlsx")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["offer.pdf"]


async def test_the_files_of_a_message_are_held_to_the_limit_of_the_server(
    make_web: WebFactory,
) -> None:
    """The page believed in the limit for a request (64 MiB), looked at each file by itself, and
    uploaded what the server then refused."""
    harness = await make_web(config=dev_config(web_max_body_bytes=3 * 1024 * 1024))
    async with composer(harness) as page:
        await begin(page)
        mib = 1024 * 1024
        await page.attach(
            ("one.bin", b"1" * mib), ("two.bin", b"2" * mib), ("three.bin", b"3" * mib)
        )
        await page.attach(("four.bin", b"4"))
        assert [f["name"] for f in page.files if f["failed"]] == ["four.bin"]
        assert page.files[-1]["line"] == "four.bin— does not fit (3 MB at most)"
        await page.take_off("two.bin")
        await page.attach(("four.bin", b"4"))
        assert page.attached == ["one.bin", "three.bin", "four.bin"]
        assert len(page.posted(ATTACH)) == 4


async def test_the_limit_the_page_has_is_that_of_a_message(mail_web) -> None:
    harness, _mail = mail_web
    text = await (await harness.client.get("/mail/compose")).text()
    assert f'data-size-cap="{35 * 1024 * 1024}"' in text


# --------------------------------------------------------------------------------------------
# Send, Send later and Close, Save wait, and then look
# --------------------------------------------------------------------------------------------


@ENGINES
@pytest.mark.parametrize("how", ["send", "later", "close"])
async def test_nothing_goes_without_the_file_that_was_going_up(mail_web, how, engine) -> None:
    """The page waited for the upload and did not look at how it had ended: "Message sent"."""
    harness, mail = mail_web
    async with composer(harness, engine=engine) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("holiday.mov", b"film"))
        await page.write(MORE)
        if how == "send":
            await page.press("send")
            assert page.status == "Sending…"
        elif how == "later":
            await page.schedule(tomorrow())
            assert page.status == "Scheduling…"
        else:
            await page.press("close")
            assert page.question
            await page.choose("save")
        await page.drop(ATTACH)
        assert page.open and page.toasts == []
        assert page.status == (
            "“holiday.mov” is not attached. Attach it again or remove it from the list."
        )
        assert not page.posted(SEND, SCHEDULE)
        assert "four rooms" in stored(mail)[0]["body"] or how != "close"
        # without it, when the user says so
        await page.take_off("holiday.mov")
        page.hold.clear()
        if how == "send":
            await page.press("send")
            assert page.toasts == ["Message sent"]
        elif how == "later":
            await page.press("later")
            await page._do("press", selector='[data-later="go"]')  # (the time is still there)
            assert page.toasts[0].startswith("Scheduled for")
        else:
            await page.press("close")
        assert not page.open
    role = {
        "send": SpecialFolder.SENT,
        "later": SpecialFolder.OUTBOX,
        "close": SpecialFolder.DRAFTS,
    }
    (message,) = stored(mail, role[how])
    assert message["files"] == [] and "four rooms" in message["body"]


@ENGINES
async def test_send_takes_along_what_was_going_up_and_what_was_typed(mail_web, engine) -> None:
    """The page's own save under the upload got it refused: the writer had only gone on writing."""
    harness, mail = mail_web
    async with composer(harness, engine=engine) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("photos.zip", b"photos"))
        await page.write(MORE)
        await page.tick(31)  # (an autosave is due)
        await page.press("send")
        await page.write(MORE + "<div>Regards</div>")
        await page.answer(ATTACH)
        assert page.toasts == ["Message sent"]
        assert page.steps[-1] == "send" and page.steps.count("send") == 1
    (message,) = sent(mail)
    assert message["files"] == ["photos.zip"] and "Regards" in message["body"]


@ENGINES
async def test_no_save_starts_beside_a_send_and_none_speaks_over_it(mail_web, engine) -> None:
    harness, _mail = mail_web
    async with composer(harness, engine=engine) as page:
        await begin(page)
        page.hold = {SAVE, SEND}
        await page.write(MORE)
        await page.click_away()
        await page.press("send")
        assert [r.path for r in page.held] == [SAVE] and page.status == "Sending…"
        await page.answer(SAVE)
        assert [r.path for r in page.held] == [SEND] and page.status == "Sending…"
        await page.write(MORE + "<div>Regards</div>")
        await page.click_away()
        await page.press("save")
        await page.tick(60)
        assert [r.path for r in page.held] == [SEND] and page.status == "Sending…"
        await page.answer(SEND)
        assert page.toasts == ["Message sent without the last changes"]


async def test_a_file_added_while_send_waits_goes_along(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("one.txt", b"one"))
        await page.press("send")
        await page.attach(("two.txt", b"two"))
        await page.answer(ATTACH)
        await page.answer(ATTACH)
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["one.txt", "two.txt"]


async def test_what_is_added_when_the_message_was_on_its_way_is_named(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.attach(("early.txt", b"early"))
        page.hold.add(SEND)
        await page.press("send")
        await page.attach(("late.txt", b"late"))
        await page.take_off("early.txt")
        assert page.attached == ["early.txt"], "too late: it stays in the list"
        await page.write(MORE)
        await page.answer(SEND)
        assert page.toasts == ["Message sent without “late.txt”, the last changes"]
    (message,) = sent(mail)
    assert message["files"] == ["early.txt"] and "four rooms" not in message["body"]


async def test_a_file_of_a_forward_that_is_on_its_way_stays_in_the_list(mail_web) -> None:
    """The Send itself makes the draft, so the files are still those of the original."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Offer", text="see", attachments=FILES)
    async with composer(harness, f"forward={mid}") as page:
        await page.to(FAR)
        page.hold.add(SEND)
        await page.press("send")
        await page.take_off("salaries.xlsx")
        assert [f["name"] for f in page.files] == ["offer.pdf", "salaries.xlsx"]
        await page.answer(SEND)
        assert page.toasts == ["Message sent"] and page.steps == ["send"]
    assert sent(mail)[0]["files"] == ["offer.pdf", "salaries.xlsx"]


@ENGINES
async def test_a_file_taken_off_does_not_go(mail_web, engine) -> None:
    """The removal was posted with the change number of the moment of the click, so it was refused
    when another request came first, and the mail went with the file."""
    harness, mail = mail_web
    async with composer(harness, engine=engine) as page:
        await begin(page)
        await page.attach(("salaries.xlsx", b"salaries"), ("diary.docx", b"diary"))
        page.hold = {ATTACH, REMOVE}
        await page.attach(("offer.pdf", b"offer"))
        await page.take_off("salaries.xlsx")
        await page.take_off("diary.docx")
        await page.press("send")
        for path in (ATTACH, REMOVE, REMOVE):
            await page.answer(path)
        assert page.toasts == ["Message sent"] and not page.conflict
    assert sent(mail)[0]["files"] == ["offer.pdf"]


@ENGINES
@pytest.mark.parametrize("answered", [True, False], ids=["", "the answer is lost"])
async def test_a_forwarded_file_taken_off_during_the_first_save_stays_off(
    mail_web, engine, answered
) -> None:
    """The answer to the save listed it, and brought it back."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Offer", text="see", attachments=FILES)
    async with composer(harness, f"forward={mid}", engine=engine) as page:
        assert [f["name"] for f in page.files] == ["offer.pdf", "salaries.xlsx"]
        page.hold.add(SAVE)
        await page.to(FAR)
        await page.tick(6)
        await page.take_off("salaries.xlsx")
        page.hold.clear()
        if answered:
            await page.answer(SAVE)
        else:
            await page.arrive(page.waiting(SAVE))
            await page.drop(SAVE)
            await page.tick(6)
        assert page.attached == ["offer.pdf"] and page.status == "Draft saved"
        assert stored(mail)[0]["files"] == ["offer.pdf"]
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["offer.pdf"]


@pytest.mark.parametrize("nth", [0, 1])
async def test_of_two_files_that_look_the_same_the_one_that_was_taken_off_stays_off(
    make_web: WebFactory, nth
) -> None:
    """The same name and the same size. The page told them apart by nothing else, and sent the one
    that had been taken off. (The third does not fit, and is none of the two.)"""
    harness = await make_web(config=dev_config(web_max_body_bytes=1024 * 1024))
    mail = Mail(harness)
    big = [("film.mov", "video/quicktime", b"m" * 1_100_000)]
    twins = [("scan.pdf", "application/pdf", text) for text in (b"salaries", b"contract")]
    mid = mail.deliver(subject="Scans", text="see", attachments=[*big, *twins])
    async with composer(harness, f"forward={mid}") as page:
        page.hold.add(SAVE)
        await page.to(FAR)
        await page.tick(6)
        await page.take_off("scan.pdf", nth)
        page.hold.clear()
        await page.answer(SAVE)
        assert page.attached == ["scan.pdf"]
        await page.take_off("film.mov")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    with session_scope(harness.factory) as session:
        folder = folder_by_role(session, mail.mailbox_id, SpecialFolder.SENT)
        assert folder is not None
        (item,) = session.scalars(select(Item).where(Item.folder_id == folder.id))
        assert [a.content for a in item.attachments] == [twins[1 - nth][2]]


@ENGINES
@pytest.mark.parametrize("how", ["send", "later", "close"])
async def test_a_forward_does_not_go_without_the_files_that_do_not_fit(
    make_web: WebFactory, how, engine
) -> None:
    """The server refuses such a Send. But the press of the button had saved the draft before, with
    what fits, and Send did not look at what the answer said about the rest."""
    harness = await make_web(config=dev_config(web_max_body_bytes=1024 * 1024))
    mail = Mail(harness)
    clips = [(name, "video/quicktime", name.encode() * 75_000) for name in ("one.mov", "two.mov")]
    mid = mail.deliver(subject="Clips", text="see", attachments=clips)
    async with composer(harness, f"forward={mid}", engine=engine) as page:
        await page.to(FAR)
        await page.press("save")
        assert "1 attachment does not fit" in page.status
        assert page.attached == ["one.mov"]
        assert page.files[1]["line"] == "two.mov— does not fit (1 MB at most)"
        if how == "send":
            await page.press("send")
        elif how == "later":
            await page.schedule(tomorrow())
        else:
            await page.press("close")
            await page.choose("save")
        assert page.open and page.status == (
            "“two.mov” does not fit (1 MB at most). Remove it from the list."
        )
        await page.take_off("two.mov")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["one.mov"]


async def test_two_files_that_failed_are_counted(mail_web) -> None:
    harness, _mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.offline += [ATTACH, ATTACH, ATTACH]
        await page.attach(("a.jpg", b"a"), ("b.jpg", b"b"), ("c.jpg", b"c"))
        await page.tick(31)
        await page.press("send")
        assert page.status == (
            "“a.jpg” and 2 more are not attached. Attach them again or remove them from the list."
        )


@ENGINES
@pytest.mark.parametrize("asked", ["send", "close"])
@pytest.mark.parametrize("then", ["attached again", "taken off"])
async def test_the_words_about_a_file_go_when_it_is_dealt_with(
    mail_web, asked, then, engine
) -> None:
    """The user did what the panel asked for, and it went on saying that the file was not
    attached."""
    harness, _mail = mail_web
    async with composer(harness, engine=engine) as page:
        await begin(page)
        page.offline += [ATTACH, ATTACH]
        await page.attach(("a.mov", b"a"), ("b.mov", b"b"))
        await page.tick(31)
        if asked == "close":
            await page.press("close")
            await page.choose("save")
        else:
            await page.press("send")
        assert page.status.startswith("“a.mov” and 1 more are not attached.")
        for name, left in (("a.mov", "“b.mov” is not attached."), ("b.mov", "")):
            if then == "taken off":
                await page.take_off(name)
            else:
                await page.attach((name, name[:1].encode()))
            assert page.status.startswith(left) and (page.status == "") is (left == "")
        assert page.attached == ([] if then == "taken off" else ["a.mov", "b.mov"])


# --------------------------------------------------------------------------------------------
# Saved means saved
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("beside", ["an upload", "a removal"])
async def test_saving_does_not_stay_on_the_panel_when_there_is_nothing_left_to_save(
    mail_web, beside
) -> None:
    """Save was pressed, and the last word taken back while the save waited for its turn."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.attach(("a.txt", b"a"))
        page.hold = {ATTACH, REMOVE}
        if beside == "a removal":
            await page.take_off("a.txt")
        else:
            await page.attach(("b.txt", b"b"))
        await page.write(MORE)
        await page.press("save")
        await page.write(LETTER)
        page.hold.clear()
        await page.answer(REMOVE if beside == "a removal" else ATTACH)
        await page.tick(31)
        assert page.status == "Draft saved"
    (draft,) = stored(mail)
    assert "four rooms" not in draft["body"]


@pytest.mark.parametrize("step", ["upload", "removal"])
async def test_what_was_typed_beside_a_file_is_not_taken_for_saved(mail_web, step) -> None:
    """The answer to an upload or a removal marked everything in the editor as saved: the panel
    closed without a question, and the text was in no draft."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        if step == "removal":
            await page.attach(("house.jpg", b"house"))
        page.hold = {ATTACH, REMOVE}
        if step == "upload":
            await page.attach(("house.jpg", b"house"))
        else:
            await page.take_off("house.jpg")
        await page.write(MORE)
        await page.to("ben@example.invalid")
        await page.answer(ATTACH if step == "upload" else REMOVE)
        assert await page.leave(stay=True), "the browser asks"
        await page.press("save")
        assert page.steps[-1] == "save" and page.status == "Draft saved"
        assert not await page.leave(stay=True)
        await page.press("close")
        assert not page.open
    (draft,) = stored(mail)
    assert "four rooms" in draft["body"] and draft["to"] == [FAR, "ben@example.invalid"]


async def test_the_files_of_a_forward_are_no_unsaved_text_once_the_draft_has_them(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Offer", text="see", attachments=FILES)
    async with composer(harness, f"forward={mid}") as page:
        assert not await page.leave(stay=True)
        await page.take_off("salaries.xlsx")
        assert await page.leave(stay=True)
        await page.tick(6)
        assert page.steps == ["save"] and page.posted(SAVE)[0].fields["forward_keep"] == "0"
        assert not await page.leave(stay=True)
        await page.take_off("offer.pdf")
        await page.tick(60)
        assert page.steps == ["save", "remove"] and not await page.leave(stay=True)
        await page.press("close")
        assert not page.open
    assert stored(mail)[0]["files"] == []


# --------------------------------------------------------------------------------------------
# A draft that was changed elsewhere
# --------------------------------------------------------------------------------------------


async def meet_a_change(mail: Mail, page: Composer) -> None:
    """The draft is written on the phone, and the page's next save is refused."""
    await begin(page)
    write_elsewhere(mail, page)
    await page.write(MORE)
    await page.tick(31)
    assert page.conflict and "phone" in stored(mail)[0]["body"]


@ENGINES
async def test_nothing_is_saved_or_sent_while_the_panel_asks_whose_text_to_keep(
    mail_web, engine
) -> None:
    """The refusal brought the draft's new change number, and the next autosave, or a click
    anywhere else, wrote over the phone's text with it."""
    harness, mail = mail_web
    async with composer(harness, engine=engine) as page:
        await meet_a_change(mail, page)
        before = len(page.requests)
        await page.write(MORE + "<div>And a garden.</div>")
        await page.tick(120)
        await page.click_away()
        for button in ("save", "send"):
            await page.press(button)
            assert page.status == "Choose Keep mine or Reload first."
        await page.schedule(tomorrow())
        assert page.status == "Choose Keep mine or Reload first."
        await page.press("close")
        await page.choose("save")
        assert page.open and page.status == "Choose Keep mine or Reload first."
        assert await page.leave(), "the browser asks"
        assert len(page.requests) == before and page.conflict
        await page.press("reload")
        assert not page.open and page.loads == [f"/mail/compose?draft={page.mid}"]
        assert len(page.requests) == before
    assert "phone" in stored(mail)[0]["body"]


@ENGINES
async def test_keep_mine_saves_over_it_and_goes_on(mail_web, engine) -> None:
    harness, mail = mail_web
    async with composer(harness, engine=engine) as page:
        await meet_a_change(mail, page)
        # (the button is hidden, and takes the focus with it out of the panel: a save of its own)
        page.offline += [SAVE] if engine == "safari" else [SAVE, SAVE]
        await page.press("keep")
        assert page.status == "Could not save. Will try again." and not page.conflict
        await page.tick(31)
        assert page.status == "Draft saved" and "four rooms" in stored(mail)[0]["body"]
        # and a second change is asked about again
        write_elsewhere(mail, page)
        await page.write(MORE + "<div>And a garden.</div>")
        await page.tick(31)
        assert page.conflict and "phone" in stored(mail)[0]["body"]
        await page.press("keep")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert "garden" in sent(mail)[0]["body"]


async def test_files_wait_for_the_answer_and_go_on_after_it(mail_web) -> None:
    """An upload that was refused because of the change took its line off the panel, and the mail
    went without the file."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.attach(("a.txt", b"a"), ("b.txt", b"b"))
        write_elsewhere(mail, page)
        await page.attach(("tickets.txt", b"tickets"), ("plan.txt", b"plan"))
        await page.take_off("a.txt")
        assert page.conflict and page.steps[-1] == "attach"
        assert [f["name"] for f in page.files if f["going"]] == ["tickets.txt", "plan.txt"]
        assert await page.leave(stay=True), "the browser asks"
        await page.press("send")
        assert page.open and page.status == "Choose Keep mine or Reload first."
        await page.press("keep")
        assert page.attached == ["b.txt", "tickets.txt", "plan.txt"]
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["b.txt", "tickets.txt", "plan.txt"]


async def test_a_send_that_waits_stops_at_a_change_elsewhere(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("tickets.txt", b"tickets"))
        await page.press("send")
        assert page.status == "Sending…"
        write_elsewhere(mail, page)
        await page.answer(ATTACH)
        assert page.open and page.conflict and page.status == "Choose Keep mine or Reload first."
        page.hold.clear()
        await page.tick(60)
        assert "phone" in stored(mail)[0]["body"]
        await page.press("keep")
        assert page.attached == ["tickets.txt"]
        await page.press("send")
        assert page.toasts == ["Message sent"]
    (message,) = sent(mail)
    assert message["files"] == ["tickets.txt"] and "phone" not in message["body"]


async def test_reload_names_the_files_that_were_still_waiting(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        write_elsewhere(mail, page)
        await page.attach(("tickets.txt", b"tickets"))
        await page.press("reload")
        assert page.toasts == ["Not attached: “tickets.txt”"]
    assert stored(mail)[0]["files"] == []


async def test_what_the_other_device_did_to_the_files_is_seen_after_keep_mine(mail_web) -> None:
    """The draft lost a file and has another one under its number. The one that was to be taken off
    here goes by its number, too."""
    harness, mail = mail_web
    async with (
        composer(harness) as page,
        composer(harness) as other,
    ):
        await begin(page)
        await page.attach(("a.txt", b"a"), ("b.txt", b"b"), ("c.txt", b"c"))
        await other.quit()
        await other.start(f"draft={page.mid}")
        await other.take_off("b.txt")
        await other.take_off("c.txt")
        await other.attach(("new.txt", b"new"))
        assert [(f["name"], f["number"]) for f in other.files] == [("a.txt", "0"), ("new.txt", "1")]
        await page.take_off("b.txt")  # (number 1)
        assert page.conflict
        await page.press("keep")
        assert page.attached == ["a.txt", "new.txt"]
        assert [f["line"] for f in page.files if f["failed"]] == ["c.txt— removed elsewhere"]
        await page.press("send")
        assert page.open and page.status.startswith("“c.txt” is not attached.")
    assert stored(mail)[0]["files"] == ["a.txt", "new.txt"]


async def test_a_draft_deleted_elsewhere_is_never_made_again_by_send_or_autosave(mail_web) -> None:
    """Send was answered 410, compose.js forgot the draft but kept its files on the screen, and the
    next Send made a new draft from the fields alone and mailed it without the files."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.attach(("contract.pdf", b"contract"))
        mid = page.mid
        delete_elsewhere(mail, page)
        await page.press("send")
        assert page.gone and page.mid == mid, "the panel says so, and remembers the draft"
        assert "attachments" in page.status
        assert [f["line"] for f in page.files] == ["contract.pdf— deleted with the draft"]
        before = len(page.requests)
        await page.press("send")
        assert "Save as New Draft" in page.status
        await page.write(MORE)
        await page.click_away()
        await page.tick(60)
        assert await page.leave(), "the browser asks: the text is in no draft"
        assert len(page.requests) == before and stored(mail) == [], "nothing is made or sent"
        # the explicit choice makes a new draft from the fields, with no draft id, no change number
        await page.press("savenew")
        request = page.requests[-1]
        assert request.path == SAVE and not {"mid", "cn"} & set(request.fields)
        assert not page.gone and page.mid != mid and "attach them again" in page.status
        assert page.attached == [] and stored(mail)[0]["files"] == []
        # the file that went with the old draft is not forgotten
        await page.press("send")
        assert page.open and page.status.startswith("“contract.pdf” is not attached.")
        await page.attach(("contract.pdf", b"contract"))
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["contract.pdf"]


async def test_a_file_that_waits_goes_into_the_new_draft(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        delete_elsewhere(mail, page)
        await page.attach(("tickets.txt", b"tickets"))
        assert page.gone and page.files[0]["going"]
        await page.press("savenew")
        assert page.attached == ["tickets.txt"]
    assert stored(mail)[0]["files"] == ["tickets.txt"]


# --------------------------------------------------------------------------------------------
# Answers that are lost
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("lost", ["first save", "save", "upload", "removal", "send"])
async def test_a_lost_answer_is_nobody_elses_change(mail_web, lost) -> None:
    """The server had done the work. The page's next request was refused as stale, it said "This
    draft was changed on another device", and Reload threw away what had been typed since."""
    harness, mail = mail_web
    async with composer(harness) as page:
        if lost == "first save":
            page.lose.append(SAVE)
        await page.to(FAR)
        await page.write(LETTER)
        await page.tick(6)
        await page.attach(("a.txt", b"a"))
        if lost == "save":
            page.lose.append(SAVE)
            await page.write(LETTER + "<div>x</div>")
            await page.click_away()
        elif lost == "upload":
            page.lose.append(ATTACH)
            await page.attach(("b.txt", b"b"))
            assert page.files[1]["failed"]
        elif lost == "removal":
            page.lose.append(REMOVE)
            await page.take_off("a.txt")
            assert page.files[0]["failed"]
        elif lost == "send":
            page.lose.append(SEND)
            await page.press("send")
            assert page.status == "Could not send. Check your connection and try again."
        await page.write(MORE)
        await page.tick(31)
        assert not page.conflict
        files = {"upload": ["a.txt", "b.txt"], "removal": []}.get(lost, ["a.txt"])
        if lost == "send":  # (the last changes are not in what went, and stay)
            assert page.bar == "An earlier version of this message has gone."
            assert page.open and page.html == MORE and page.toasts == []
        else:  # what the panel shows is what the draft has: the next answer told it
            assert page.attached == files == stored(mail)[0]["files"]
            assert len(page.files) == len(files) and page.status == "Draft saved"
            await page.press("send")
            assert page.toasts == ["Message sent"] and not page.open
    assert len(sent(mail)) == 1 and sent(mail)[0]["files"] == files


@pytest.mark.parametrize("then", ["send", "attach", "take off"])
async def test_a_message_that_went_although_nobody_said_so_is_found_out(mail_web, then) -> None:
    """The answer to Send was lost. Whatever is done next, the page asks how the draft is first.
    (It said "This draft was deleted or sent on another device" to somebody who added a file.)"""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.attach(("a.txt", b"a"), ("b.txt", b"b"))
        page.lose.append(SEND)
        await page.press("send")
        assert page.status == "Could not send. Check your connection and try again."
        if then == "send":
            await page.press("send")
        elif then == "attach":
            await page.attach(("late.txt", b"late"))
        else:
            await page.take_off("b.txt")
        assert page.steps[-2:] == ["send", "save"]
        if then == "send":
            assert page.toasts == ["Message sent"] and not page.open
        else:
            assert page.bar == "An earlier version of this message has gone."
            assert page.open and page.toasts == []
    assert [message["files"] for message in sent(mail)] == [["a.txt", "b.txt"]]
    assert stored(mail) == []


@pytest.mark.parametrize("choice", ["keep", "reload"])
async def test_a_draft_the_page_does_not_know_yet_can_be_changed_elsewhere(
    mail_web, choice
) -> None:
    """The answer to the first save was lost, and the phone has gone on with the draft."""
    harness, mail = mail_web
    async with composer(harness) as page:
        page.lose.append(SAVE)
        await page.to(FAR)
        await page.write(LETTER)
        await page.tick(5)
        assert page.mid is None
        (draft,) = stored(mail)
        with session_scope(harness.factory) as session:
            item = mail.item(session, draft["mid"])
            item.body = PHONE
            touch_item(session, item)
        await page.tick(6)
        assert page.conflict and "phone" in stored(mail)[0]["body"]
        await page.press(choice)
        if choice == "keep":
            assert page.status == "Draft saved" and page.mid == draft["mid"]
        else:
            assert page.loads == [f"/mail/compose?draft={draft['mid']}"]
    assert ("phone" in stored(mail)[0]["body"]) is (choice == "reload")


async def test_a_send_does_not_go_before_the_draft_is_known_again(mail_web) -> None:
    """With an answer lost, nobody knows which files the draft has."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.attach(("a.txt", b"a"))
        page.lose.append(ATTACH)
        await page.attach(("b.txt", b"b"))
        await page.press("send")
        assert page.status.startswith("“b.txt” is not attached."), "as far as the page knows"
        await page.take_off("b.txt")
        page.offline.append(SAVE)
        await page.press("send")
        assert page.open and not page.posted(SEND)
        assert page.status == "Could not send. Check your connection and try again."
        await page.press("send")
        assert page.steps[-3:] == ["save", "remove", "send"]
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["a.txt"]


@pytest.mark.parametrize("pressed", ["at once", "after the next answer"])
async def test_a_file_whose_upload_got_no_answer_can_still_be_left_out(mail_web, pressed) -> None:
    """It may have reached the draft all the same."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.lose.append(ATTACH)
        await page.attach(("salaries.xlsx", b"salaries"))
        assert page.files[0]["failed"] and stored(mail)[0]["files"] == ["salaries.xlsx"]
        if pressed == "after the next answer":
            await page.tick(31)
            assert page.attached == ["salaries.xlsx"]
        await page.take_off("salaries.xlsx")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == []


async def test_a_send_that_was_refused_leaves_the_draft_the_pages_own(mail_web) -> None:
    """Refused for its headers after its save: the page corrected it, and was told that the draft
    was changed on another device. The files of a forward are the draft's by then."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Offer", text="see", attachments=FILES)
    many = [f"Very long name {n} {'x' * 150} <a{n}@example.invalid>" for n in range(190)]
    async with composer(harness, f"forward={mid}") as page:
        await page.to(FAR)
        await page.to(", ".join(many), "cc")
        await page.press("send")
        assert page.status == "The message headers are too long."
        assert page.attached == ["offer.pdf", "salaries.xlsx"]
        for _ in many:
            await page.key("Backspace", "#compose-cc")
        await page.take_off("salaries.xlsx")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["files"] == ["offer.pdf"]


@pytest.mark.parametrize("then", ["send", "later", "close", "by itself"])
async def test_who_is_taken_off_after_a_send_that_was_refused_is_not_in_the_draft(
    mail_web, then
) -> None:
    """That Send had stored the draft with them. Without them the page had what it had saved before:
    nothing was changed, it said, and the draft went to them after all."""
    harness, mail = mail_web
    many = [f"Very long name {n} {'x' * 150} <a{n}@example.invalid>" for n in range(190)]
    async with composer(harness) as page:
        await begin(page)
        await page.to(", ".join(many))
        await page.press("send")
        assert page.status == "The message headers are too long."
        assert len(stored(mail)[0]["to"]) == 191
        for _ in many:
            await page.key("Backspace", "#compose-to")
        if then == "send":
            await page.press("send")
            assert page.toasts == ["Message sent"]
        elif then == "later":
            await page.schedule(tomorrow())
            assert page.toasts[0].startswith("Scheduled for ")
        elif then == "close":
            await page.press("close")
            await page.choose("save")
            assert page.toasts == ["Draft saved"]
        else:
            await page.tick(61)
    where = {"send": SpecialFolder.SENT, "later": SpecialFolder.OUTBOX}
    (message,) = stored(mail, where.get(then, SpecialFolder.DRAFTS))
    assert message["to"] == [FAR]


async def test_what_a_save_without_an_answer_stored_can_be_taken_back(mail_web) -> None:
    """The page was put away while a file went up. The save it made then overtook the file, and its
    answer was lost; that to the file told the number the draft had by now, and the older text was
    taken for the draft's."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("a.txt", b"a"))
        await page.write(MORE)
        page.lose.append(SAVE)
        await page.leave()
        assert "four rooms" in stored(mail)[0]["body"]
        await page.answer(ATTACH)
        await page.write(LETTER)
        await page.tick(61)
        assert page.status == "Draft saved" and "four rooms" not in stored(mail)[0]["body"]


@pytest.mark.parametrize("how", ["send", "later"])
async def test_saving_by_itself_goes_on_after_a_send_that_failed(mail_web, how) -> None:
    """The timer was stopped and never started again: an hour of writing was on the screen alone."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.write(MORE)
        if how == "send":
            page.offline.append(SEND)
            await page.key("Enter", '[data-compose="send"]')
            assert page.status == "Could not send. Check your connection and try again."
        else:
            await page.schedule("2020-01-01T08:00")
            assert "passed" in page.refusal
            await page.key("Escape", "#compose-later-when")
            assert not page.later
        await page.write(MORE + "<div>An hour later.</div>")
        await page.tick(61)
        assert "An hour later" in stored(mail)[0]["body"]


# --------------------------------------------------------------------------------------------
# Don't Save
# --------------------------------------------------------------------------------------------


@ENGINES
@pytest.mark.parametrize("why", ["the time has passed", "there is no line"])
async def test_a_refused_send_later_is_dealt_with_on_the_keyboard(mail_web, why, engine) -> None:
    """The question is hidden while the request runs. It came back without the focus: Escape did not
    close it, and Enter did nothing."""
    harness, _mail = mail_web
    async with composer(harness, engine=engine) as page:
        await begin(page)
        await page.press("later")
        when = "2020-01-01T08:00" if why == "the time has passed" else tomorrow()
        await page._do("fill", selector="#compose-later-when", text=when)
        if why == "there is no line":
            page.offline.append(SCHEDULE)
        await page.key("Enter", '[data-later="go"]')
        assert page.later and page.refusal
        if why == "there is no line":
            await page.key("Enter")
            assert page.toasts[0].startswith("Scheduled for") and not page.open
        else:
            await page.key("Escape")
            assert page.open and not page.later


@pytest.mark.parametrize("asked", ["button", "after an autosave", "save as new", "close", "no"])
async def test_dont_save_keeps_a_draft_that_was_saved_on_request(mail_web, asked) -> None:
    """It meant the last words, and threw away the whole letter for good."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await page.to(FAR)
        await page.write(LETTER)
        if asked == "button":
            await page.press("save")
        elif asked == "close":
            page.offline.append(ATTACH)
            await page.attach(("a.txt", b"a"))
            await page.press("close")
            await page.choose("save")
            assert page.open
        else:
            await page.tick(6)
        if asked == "after an autosave":
            await page.press("save")
            assert page.steps == ["save"] and page.status == "Draft saved"
        elif asked == "save as new":
            delete_elsewhere(mail, page)
            await page.write(LETTER + "<div>x</div>")
            await page.tick(31)
            await page.press("savenew")
        await page.write(MORE)
        await page.tick(31)
        await page.write(MORE + "<div>PS asdf</div>")
        await page.press("close")
        assert page.question
        await page.choose("discard")
        assert not page.open
    left = stored(mail)
    if asked == "no":
        assert left == [] and page.steps[-1] == "discard"
    else:
        assert "the photo is attached" in left[0]["body"] and "asdf" not in left[0]["body"]
        assert not page.posted(DISCARD)


async def test_dont_save_in_an_old_window_keeps_what_was_written_elsewhere(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await meet_a_change(mail, page)
        await page.press("close")
        await page.choose("discard")
        assert page.toasts == ["Kept in Drafts: it was changed on another device."]
        (request,) = page.posted(DISCARD)
        assert request.fields["cn"] == str(page.posted(SAVE)[0].json["cn"]), "not the phone's"
    assert "phone" in stored(mail)[0]["body"]


async def test_dont_save_breaks_off_an_upload_and_leaves_nothing_behind(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("film.mov", b"film"), ("more.mov", b"more"))
        await page.press("close")
        assert page.question, "closing now would lose the file"
        await page.choose("discard")
        assert not page.open and page.steps == ["save", "attach", "discard"]
        assert stored(mail) == []
        await page.arrive(page.waiting(ATTACH))
    assert stored(mail) == []


async def test_a_file_that_waited_for_its_draft_does_not_go_up_after_dont_save(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        page.hold.add(SAVE)
        await page.attach(("film.mov", b"film"))
        await page.press("close")
        await page.choose("discard")
        await page.answer(SAVE)
        assert page.steps == ["save", "discard"]
    assert stored(mail) == []


# --------------------------------------------------------------------------------------------
# Leaving the page
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.parametrize("pressed", ["send", "nothing"])
async def test_leaving_during_an_upload_asks_and_saves_the_text(mail_web, typed, pressed) -> None:
    """Neither a file on its way nor "Sending…" counted as something to lose. (What there is at the
    press of Send is saved then.)"""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("house.jpg", b"house"), ("garden.jpg", b"garden"))
        if typed:
            await page.write(MORE)
        if pressed == "send":
            await page.press("send")
        assert await page.leave(), "the browser asks"
        last = page.requests[-1]
        assert last.path == (SAVE if typed else ATTACH)
        assert last.keepalive is (typed and pressed == "nothing")
        # the upload may arrive all the same
        await page.arrive(page.waiting(ATTACH))
        assert (page.waiting(ATTACH).answer or {})["status"] == 200
    (draft,) = stored(mail)
    assert ("four rooms" in draft["body"]) is typed
    assert draft["files"] == ["house.jpg"]


async def test_leaving_while_the_first_save_is_out_saves_the_last_words(mail_web) -> None:
    """The second save knows neither the draft nor its number. It is the page's own all the same."""
    harness, mail = mail_web
    async with composer(harness) as page:
        page.hold.add(SAVE)
        await page.to(FAR)
        await page.write(LETTER)
        await page.tick(6)
        await page.arrive(page.waiting(SAVE))
        await page.write(MORE)
        await page.press("send")
        page.hold.clear()
        assert await page.leave()
        assert page.steps == ["save", "save"] and page.requests[-1].keepalive
        assert page.requests[-1].json["ok"]
    (draft,) = stored(mail)
    assert "four rooms" in draft["body"]


async def test_a_message_that_is_on_its_way_is_not_saved_again(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(SEND)
        await page.press("send")
        assert page.requests[-1].keepalive, "a small one goes out although the page goes"
        assert await page.leave() and page.steps == ["save", "send"]
        await page.answer(SEND)
    assert stored(mail) == [] and len(sent(mail)) == 1


async def test_leaving_a_page_with_nothing_to_lose_asks_nothing(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        assert not await page.leave() and page.requests == []
        await begin(page)
        await page.attach(("a.txt", b"a"))
        assert not await page.leave() and page.steps == ["save", "attach"]
        await page._do("fill", selector="#compose-cc", text="ben@example.invalid")
        assert await page.leave(), "an address that is not taken over yet"
        assert page.steps[-1] == "save"
    assert stored(mail)[0]["files"] == ["a.txt"]


# --------------------------------------------------------------------------------------------
# Out of sight
# --------------------------------------------------------------------------------------------


@ENGINES
async def test_what_is_not_saved_is_saved_when_the_page_is_out_of_sight(mail_web, engine) -> None:
    """A phone that is locked, or shows another app, may drop the page later without another word:
    what had been typed since the last save was on the screen alone."""
    harness, mail = mail_web
    async with composer(harness, engine=engine) as page:
        await page.look(away=True)
        assert page.requests == [], "nothing was written"
        await page.look()
        await begin(page)
        await page.press("more")
        await page.write(MORE)
        await page._do("fill", selector="#compose-cc", text="ben@example.invalid")
        await page.look(away=True)
        assert page.steps == ["save", "save"] and page.requests[-1].keepalive
        assert page.requests[-1].fields["cc"] == "ben@example.invalid"
        await page.look()
        await page.look(away=True)
        assert page.steps == ["save", "save"], "it is saved"
        await page.look()
        await page.press("send")
        assert page.toasts == ["Message sent"]
    (message,) = sent(mail)
    assert "four rooms" in message["body"]


async def test_a_file_that_goes_up_is_not_overtaken_when_the_page_is_out_of_sight(mail_web) -> None:
    """Somebody looks something up in another app while the photo goes up."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("house.jpg", b"house"))
        await page.write(MORE)
        await page.look(away=True)
        await page.look()
        await page.look(away=True)
        assert page.steps == ["save", "attach", "save"] and page.requests[-1].keepalive
        assert "four rooms" in stored(mail)[0]["body"]
        await page.answer(ATTACH)
        assert page.steps == ["save", "attach", "save"] and page.attached == ["house.jpg"]
    (draft,) = stored(mail)
    assert draft["files"] == ["house.jpg"] and "four rooms" in draft["body"]


@pytest.mark.parametrize("busy", ["sending", "conflict", "gone", "close?", "when?"])
async def test_nothing_is_saved_out_of_sight_before_a_question_is_answered(mail_web, busy) -> None:
    """Nor a message that is on its way."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.press("save")
        if busy in ("conflict", "gone"):
            (write_elsewhere if busy == "conflict" else delete_elsewhere)(mail, page)
        await page.write(MORE)
        if busy == "sending":
            page.hold.add(SEND)
            await page.press("send")
        elif busy == "close?":
            page.offline.append(SAVE)
            await page.press("close")
            assert page.question
        elif busy == "when?":
            page.offline.append(SAVE)
            await page.press("later")
            assert page.later
        else:
            await page.tick(31)
            assert page.conflict or page.gone
        before = page.steps
        await page.look(away=True)
        await page.look()
        assert page.steps == before
        if busy == "sending":
            await page.answer(SEND)
            assert page.toasts == ["Message sent"]
        elif busy == "close?":
            await page.choose("discard")
            assert "four rooms" not in stored(mail)[0]["body"]


# --------------------------------------------------------------------------------------------
# The message that is open beside the list
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("done", "says"),
    [
        ("send", "gone"),
        ("later", "gone"),
        ("save", "changed"),
        ("saved by itself", ""),
        ("close, save", "changed"),
        ("close, after it was saved by itself", "changed"),
        ("close", ""),
        ("deleted elsewhere", "gone"),
        ("changed elsewhere", "changed"),
        ("sent, and nobody said so", "gone"),
    ],
)
async def test_the_draft_that_is_open_beside_the_list_is_shown_as_it_is(
    mail_web, done, says
) -> None:
    """It said "This message has not been sent" of a mail that had gone, and showed the text from
    before the save."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        await page.press("save")
        mid = page.mid
    async with composer(harness, f"draft={mid}") as page:
        if done in ("close", "send", "later"):
            await {"close": page.press, "send": page.press, "later": page.schedule}[done](
                tomorrow() if done == "later" else done
            )
        elif done == "deleted elsewhere":
            delete_elsewhere(mail, page)
            await page.write(MORE)
            await page.press("save")
        elif done == "changed elsewhere":
            write_elsewhere(mail, page)
            await page.write(MORE)
            await page.press("save")
            assert page.beside == []
            await page.press("reload")
        elif done == "sent, and nobody said so":
            page.lose.append(SEND)
            await page.press("send")
            assert page.beside == []
            await page.write(MORE)
            await page.press("save")
            assert page.gone
        else:
            await page.write(MORE)
            if done == "save":
                await page.press("save")
            elif done == "close, save":
                await page.press("close")
                await page.choose("save")
            else:
                await page.tick(31)
                assert page.status == "Draft saved"
                if done.startswith("close"):
                    await page.press("close")
        assert page.beside == ([[mid, says]] if says else [])


async def test_a_draft_that_is_thrown_away_is_closed_beside_the_list(mail_web) -> None:
    """One that was made here, and opened in the list while the panel was open."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        mid = page.mid
        await page.press("close")
        assert not page.open and page.beside == [[mid, "changed"]]
    async with composer(harness) as page:
        await begin(page)
        mid = page.mid
        await page.write(MORE)
        await page.press("close")
        await page.choose("discard")
        assert page.beside == [[mid, "gone"]]
    assert len(stored(mail)) == 1


# --------------------------------------------------------------------------------------------
# Closing
# --------------------------------------------------------------------------------------------


@ENGINES
async def test_close_and_save_waits_for_the_file_that_goes_up(mail_web, engine) -> None:
    """ "Draft saved", and the file was not in the draft."""
    harness, mail = mail_web
    async with composer(harness, engine=engine) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("scan.pdf", b"scan"))
        await page.press("close")
        await page.choose("save")
        assert page.open and page.status == "Saving…" and not page.question
        await page.write(MORE)
        await page.answer(ATTACH)
        assert page.toasts == ["Draft saved"] and not page.open
    (draft,) = stored(mail)
    assert draft["files"] == ["scan.pdf"] and "four rooms" in draft["body"]


async def test_closing_can_be_taken_back_while_it_waits(mail_web) -> None:
    harness, _mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("scan.pdf", b"scan"))
        await page.press("close")
        await page.choose("save")
        await page.press("close")
        await page.choose("cancel")
        assert page.status == ""
        await page.answer(ATTACH)
        assert page.open and page.attached == ["scan.pdf"] and page.toasts == []
        await page.press("close")
        assert not page.open


@pytest.mark.parametrize("closed", [True, False], ids=["Close, Save", "autosave"])
async def test_somebody_who_has_no_address_yet_is_still_in_the_draft(mail_web, closed) -> None:
    """ "Draft saved", and the draft opened again was to Ann alone."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await page.to(FAR)
        await page.to("Ben Moor")
        await page.write(LETTER)
        if closed:
            await page.press("close")
            await page.choose("save")
            assert page.toasts == ["Draft saved"]
        else:
            await page.tick(6)
            assert page.status == "Draft saved"
    (draft,) = stored(mail)
    async with composer(harness, f"draft={draft['mid']}") as page:
        assert page.chips["to"] == [FAR, "red Ben Moor"]
        await page.press("send")
        assert page.status == "Fix or remove the addresses marked in red."
        await page.key("Backspace", "#compose-to")
        await page.to("ben.moor@example.invalid")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert sent(mail)[0]["to"] == [FAR, "ben.moor@example.invalid"]


@pytest.mark.parametrize("order", ["close, send", "send, close", "close, send, close"])
async def test_send_goes_before_a_close_that_waits(mail_web, order) -> None:
    """All of them wait for the same file, and one must not wait for the other. The panel closed
    with "Draft saved" while the message went."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("scan.pdf", b"scan"))
        await page.press("close")
        if order.startswith("close"):
            await page.choose("save")
        if order == "close, send":
            await page.press("send")
        else:  # (with the keyboard, while the panel asks)
            if order.startswith("close"):
                await page.press("close")
            await page.key("Enter", '[data-compose="send"]')
            await page.choose("save")
        await page.answer(ATTACH)
        assert page.toasts == ["Message sent"] and page.steps == ["save", "attach", "send"]
    assert sent(mail)[0]["files"] == ["scan.pdf"] and stored(mail) == []


async def test_a_close_that_waits_behind_a_send_that_failed_closes(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page)
        page.hold.add(ATTACH)
        await page.attach(("scan.pdf", b"scan"))
        await page.press("close")
        await page.key("Enter", '[data-compose="send"]')
        await page.choose("save")
        page.offline.append(SEND)
        await page.answer(ATTACH)
        assert page.toasts == ["Draft saved"] and not page.open
    assert stored(mail)[0]["files"] == ["scan.pdf"] and sent(mail) == []
