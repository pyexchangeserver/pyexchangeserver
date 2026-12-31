"""The sender of a draft is changed on the iPhone: to an alias, or back to the user's main address.

iOS saves the draft again as a whole message. The server stored that message and went on saying that
the draft was from the first address: the Mac and webmail showed that one, and the mail went out
from it when it was finished on either."""

from __future__ import annotations

from email import message_from_bytes
from email.utils import parseaddr

import pytest
from lxml import html as lxml_html
from sqlalchemy import select

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.store import Item, OutboundMessage, RecipientType, session_scope
from scenarios.devices import NS_T, World
from scenarios.mail_flows import mac_fetch_mime

MAIN = "User A <user-a@example.org>"
ALIAS = "Sales <sales@example.org>"
FAR = "far@remote.example"


def message(sender: str, text: str, *more: str) -> Element:
    """A draft as iOS saves it."""
    fields = [
        "Content-Type: text/plain; charset=utf-8",
        f"From: {sender}",
        *more,
        "Mime-Version: 1.0 (1.0)",
        "Subject: Offer",
        f"To: {FAR}",
        "Message-Id: <offer-1@phone.example>",
    ]
    data = Element("AirSync", "ApplicationData")
    body = data.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="4"))
    body.add(Element("AirSyncBase", "Data", text="\r\n".join([*fields, "", text, ""])))
    return data


async def begin(world: World, first: str, then: str, *more: str) -> int:
    """A draft from ``first`` that is changed to one from ``then``; its number."""
    world.add_alias("sales@example.org")
    server_id = await world.iphone.add("Drafts", message(first, "Hello"))
    await world.iphone.change("Drafts", server_id, message(then, "Hello Ann", *more))
    return int(server_id.rpartition(":")[2])


def senders(world: World, mid: int) -> list[tuple[str, str, str]]:
    """The rows of the draft that say who it is from."""
    with session_scope(world.server.factory) as session:
        item = session.scalars(select(Item).where(Item.mid == mid)).one()
        kinds = (RecipientType.ORIG, RecipientType.SENDER)
        return [
            (RecipientType(r.recipient_type).name, r.display_name or "", r.email_address)
            for r in item.recipients
            if r.recipient_type in kinds
        ]


def sent_from(world: World) -> tuple[str, str]:
    """The From of the one mail on its way, and the address its bounces go to."""
    with session_scope(world.server.factory) as session:
        row = session.scalars(select(OutboundMessage)).one()
        return str(message_from_bytes(bytes(row.mime_blob))["From"]), row.envelope_from


CHANGES = pytest.mark.parametrize(
    ("first", "then"), [(MAIN, ALIAS), (ALIAS, MAIN)], ids=["to the alias", "back"]
)


@CHANGES
async def test_the_mac_shows_the_sender_that_was_chosen_last(
    web_world: World, first: str, then: str
) -> None:
    world = web_world
    mid = await begin(world, first, then)
    assert senders(world, mid) == [("ORIG", *parseaddr(then))]
    item = await world.mac.item("drafts", "Offer")
    shown = [
        (box.findtext(f"{{{NS_T}}}Name"), box.findtext(f"{{{NS_T}}}EmailAddress"))
        for box in item.node.findall(f"{{{NS_T}}}From/{{{NS_T}}}Mailbox")
    ]
    assert shown == [parseaddr(then)]
    fetched = message_from_bytes(await mac_fetch_mime(world.mac, item))
    assert parseaddr(fetched["From"]) == parseaddr(then)


@pytest.mark.parametrize("text", ["", "<div>PS</div>"], ids=["as it is", "changed"])
@CHANGES
async def test_webmail_sends_it_from_the_sender_that_was_chosen_last(
    web_world: World, first: str, then: str, text: str
) -> None:
    world = web_world
    assert world.browser is not None
    mid = await begin(world, first, then)
    page = lxml_html.fromstring(
        await (await world.browser.get(f"/mail/compose?draft={mid}")).text()
    )
    (panel,) = page.xpath('//*[@id="compose"]')
    (chosen,) = panel.xpath('.//select[@id="compose-from"]/option[@selected]/@value')
    assert chosen == parseaddr(then)[1]
    fields = [
        ("compose_id", panel.get("data-compose-id")),
        ("mid", str(mid)),
        ("from", chosen),
        ("to", FAR),
        ("subject", "Offer"),
        ("body", panel.xpath('.//textarea[@id="compose-initial"]')[0].text_content() + text),
    ]
    response = await world.browser.post("/mail/compose/send", fields)
    assert (await response.json()).get("sent"), await response.text()
    shown, envelope = sent_from(world)
    assert parseaddr(shown)[1] == envelope == parseaddr(then)[1]


@CHANGES
async def test_an_ews_program_sends_it_from_the_sender_that_was_chosen_last(
    web_world: World, first: str, then: str
) -> None:
    """Also when it changes the draft first: the message is written anew from the rows then."""
    world = web_world
    await begin(world, first, then)
    item = await world.mac.item("drafts", "Offer")
    await world.mac.ews.update_item(item.item_id, {"item:Subject": "Offer 2"})
    item = await world.mac.item("drafts", "Offer 2")
    (sent,) = await world.mac.ews.send_item(item.item_id, save_to_sent=True)
    assert sent.get("ResponseClass") == "Success"
    shown, envelope = sent_from(world)
    assert parseaddr(shown)[1] == envelope == parseaddr(then)[1]


async def test_a_draft_is_never_from_somebody_else(web_world: World) -> None:
    """The message that is stored has the owner's address then, and the rows say what it says."""
    world = web_world
    mid = await begin(world, ALIAS, "The Boss <boss@bank.example>")
    assert senders(world, mid) == [("ORIG", "", "user-a@example.org")]


async def test_the_sender_header_follows_as_well(web_world: World) -> None:
    world = web_world
    mid = await begin(world, MAIN, ALIAS, f"Sender: {MAIN}")
    assert senders(world, mid) == [("ORIG", *parseaddr(ALIAS)), ("SENDER", *parseaddr(MAIN))]
    server_id = next(i.server_id for i in world.iphone.view("Drafts"))
    await world.iphone.change("Drafts", server_id, message(ALIAS, "Hello again"))
    assert senders(world, mid) == [("ORIG", *parseaddr(ALIAS))]
