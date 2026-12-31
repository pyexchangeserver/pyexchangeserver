"""Somebody writes a draft to Ann and types "Ben Moor" beside her, who has no address yet. The
draft is saved in webmail or on the iPhone and opened somewhere else.

Webmail used to leave such an entry out of what it saved, and out of what it showed of a draft that
was begun on the iPhone, so that a save there took Ben off the phone's draft too. The iPhone's
draft (its whole MIME, as iOS sends it) kept him all along: as a recipient row with the words in
place of an address. Every device now has the same people in the draft."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from email import message_from_bytes, policy
from email.utils import getaddresses

import dns.resolver
import pytest
from lxml import html as lxml_html
from sqlalchemy import select

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.scheduledsend import release_steps
from pyexchangeserver.slotsteps import run_blocking
from pyexchangeserver.smtp.mx import resolve_mx
from pyexchangeserver.smtp.outbound import (
    Disposition,
    OutboundRelay,
    RecipientOutcome,
    direct_mx_sender,
)
from pyexchangeserver.store import Folder, Item, OutboundMessage, SpecialFolder, session_scope
from scenarios.devices import NS_T, Browser, IPhone, Mac, World, draft, mac_update_ok
from scenarios.mail_flows import mac_fetch_mime

CID = "0123456789abcdef0123456789abcdef"
ANN = "Ann <ann@remote.example>"
CY = "cy@remote.example"


async def save(browser: Browser, *to: str, **more: object) -> dict:
    fields = [("compose_id", CID), ("subject", "Party"), ("body", "<div>On Friday</div>")]
    fields += [("to", entry) for entry in to] + [(k, str(v)) for k, v in more.items()]
    response = await browser.post("/mail/compose/save", fields)
    assert response.status == 200, await response.text()
    return await response.json()


async def shown_in_webmail(browser: Browser, mid: int) -> list[tuple[str, str]]:
    """The chips of the To field, ``(name, address)``, when the draft is opened."""
    page = lxml_html.fromstring(await (await browser.get(f"/mail/compose?draft={mid}")).text())
    chips = page.xpath('//*[@data-chips="to"]/span[contains(@class, "chip")]')
    return [(c.get("data-name"), c.get("data-address")) for c in chips]


async def on_iphone(iphone: IPhone) -> str:
    await iphone.sync("Drafts")
    (item,) = iphone.view("Drafts")
    return item.get("To") or ""


async def on_mac(mac: Mac) -> tuple[list[tuple[str, str]], str]:
    """The recipients the Mac is told of, and the To of the message it fetches."""
    item = await mac.item("drafts", "Party")
    people = [
        (box.findtext(f"{{{NS_T}}}Name") or "", box.findtext(f"{{{NS_T}}}EmailAddress") or "")
        for box in item.node.iter(f"{{{NS_T}}}Mailbox")
        if box.findtext(f"{{{NS_T}}}EmailAddress") != "user-a@example.org"
    ]
    message = message_from_bytes(await mac_fetch_mime(mac, item), policy=policy.compat32)
    return people, " ".join(message["To"].split())


@pytest.mark.parametrize("later", [False, True], ids=["first save", "later save"])
async def test_a_name_without_an_address_is_in_the_draft_on_every_device(
    web_world: World, later: bool
) -> None:
    world = web_world
    assert world.browser is not None
    if later:
        saved = await save(world.browser, ANN)
        await save(world.browser, ANN, "Dr. Ben Moor", CY, mid=saved["mid"], cn=saved["cn"])
    else:
        saved = await save(world.browser, ANN, "Dr. Ben Moor", CY)
    people = [("Ann", "ann@remote.example"), ("", "Dr. Ben Moor"), ("", CY)]
    assert await shown_in_webmail(world.browser, saved["mid"]) == people
    assert await on_iphone(world.iphone) == f"{ANN}, Dr. Ben Moor, {CY}"
    listed, to = await on_mac(world.mac)
    assert listed == people and to == f"{ANN}, Dr. Ben Moor, {CY}"


async def test_a_draft_begun_on_the_iphone_keeps_him_when_webmail_saves_it(
    web_world: World,
) -> None:
    world = web_world
    assert world.browser is not None
    mime = (
        "Content-Type: text/plain; charset=utf-8\r\nFrom: User A <user-a@example.org>\r\n"
        "Mime-Version: 1.0 (1.0)\r\nSubject: Party\r\nTo: Ann <ann@remote.example>, Ben Moor\r\n"
        "Message-Id: <6A1B2C3D-0000-4000-8000-0123456789AB@example.org>\r\n\r\nOn Friday\r\n"
    )
    data = Element("AirSync", "ApplicationData")
    body = data.add(Element("AirSyncBase", "Body"))
    body.add(Element("AirSyncBase", "Type", text="4"))
    body.add(Element("AirSyncBase", "Data", text=mime))
    server_id = await world.iphone.add("Drafts", data)
    mid = int(server_id.rpartition(":")[2])
    shown = await shown_in_webmail(world.browser, mid)
    assert shown == [("Ann", "ann@remote.example"), ("", "Ben Moor")]
    await save(world.browser, *(f"{n} <{a}>" if n else a for n, a in shown), mid=mid)
    assert await on_iphone(world.iphone) == f"{ANN}, Ben Moor"


async def test_the_iphone_can_change_a_draft_that_names_him(web_world: World) -> None:
    """A phone that sends the fields of a draft gives back the To it was given."""
    world = web_world
    assert world.browser is not None
    saved = await save(world.browser, ANN, "Ben Moor")
    to = await on_iphone(world.iphone)
    (item,) = world.iphone.view("Drafts")
    await world.iphone.change("Drafts", item.server_id, draft("Party", "On Saturday", to=to))
    assert await shown_in_webmail(world.browser, saved["mid"]) == [
        ("Ann", "ann@remote.example"),
        ("", "Ben Moor"),
    ]
    page = await (await world.browser.get(f"/mail/compose?draft={saved['mid']}")).text()
    assert "On Saturday" in page


async def test_whatever_is_typed_for_a_person_leaves_the_others_alone(web_world: World) -> None:
    """The phone gets the To as one list, and the Mac reads it in the header of a message: a quote
    or a bracket in one entry must not swallow the next."""
    world = web_world
    assert world.browser is not None
    choice = random.Random(7)
    alphabet = ["Ben", "Moor", "é", "名", " ", "@", ".", *"\"<>,;:()[]\\=?!'/&%\t\x01"]
    typed = ['"Ben', "Ben <ben", "Ben (at work", "ben[at]remote.example", "=?utf-8?q?a=0Ab?="]
    typed += ["".join(choice.choices(alphabet, k=choice.randint(1, 9))) for _ in range(60)]
    saved: dict = {}
    for text in typed:
        named = {"mid": saved["mid"], "cn": saved["cn"]} if saved else {}
        saved = await save(world.browser, ANN, text, CY, **named)
        people = await shown_in_webmail(world.browser, saved["mid"])
        assert people[0] == ("Ann", "ann@remote.example") and people[-1] == ("", CY), text
        words = "".join(c for c in text if c.isalnum())
        kept = "".join(name + address for name, address in people[1:-1])
        assert "".join(c for c in kept if c.isalnum()) == words, text
        listed, to = await on_mac(world.mac)
        assert listed == people, text
        for line in (await on_iphone(world.iphone), to):
            addresses = [address for _name, address in getaddresses([line], strict=False)]
            assert addresses[0] == "ann@remote.example" and addresses[-1] == CY, (text, line)


# --------------------------------------------------------------------------------------------
# The mail goes out all the same
# --------------------------------------------------------------------------------------------


async def relayed(world: World) -> tuple[list[str], list[str]]:
    """The mail on its way is relayed: who it reaches, and the reports the sender finds in the
    Inbox. (Ann's server takes it. There is none for "Ben Moor".)"""
    reached: list[str] = []

    async def ann_has_a_server(
        sender: str, recipients: list[str], _mime: object
    ) -> dict[str, RecipientOutcome]:
        others = [r for r in recipients if not r.endswith("@remote.example")]
        reached.extend(r for r in recipients if r not in others)
        rest = direct_mx_sender(helo_name="mail.example.org", resolve=no_such_domain)
        outcomes = await rest(sender, others, b"") if others else {}
        assert outcomes is not None
        return {r: RecipientOutcome(Disposition.ACCEPTED) for r in reached} | outcomes

    def no_such_domain(domain: str) -> list[str]:
        class Resolver:
            def resolve(self, *_args: object, **_kw: object) -> object:
                raise dns.resolver.NXDOMAIN

        return resolve_mx(domain, resolver=Resolver())

    await OutboundRelay(world.server.factory, ann_has_a_server).process_once()
    with session_scope(world.server.factory) as session:
        inbox = select(Item).join(Folder, Folder.id == Item.folder_id)
        reports = session.scalars(inbox.where(Folder.special_role == SpecialFolder.INBOX.value))
        return reached, [bytes(item.mime_blob or b"").decode() for item in reports]


async def test_what_the_iphone_sends_comes_back_for_him(world: World) -> None:
    """iOS sends a draft as a finished message of its own. It reaches Ann, and the sender is told
    that it did not reach Ben."""
    mime = (
        "From: User A <user-a@example.org>\r\nTo: Ann <ann@remote.example>, Ben Moor\r\n"
        "Subject: Party\r\nMessage-Id: <party-1@phone.example>\r\n\r\nOn Friday\r\n"
    )
    assert await world.iphone.eas.send_mail(mime.encode(), client_id="party-1") is None
    reached, reports = await relayed(world)
    assert reached == ["ann@remote.example"]
    assert len(reports) == 1 and "Ben Moor" in reports[0], reports


async def test_a_mail_that_waits_goes_to_the_others_at_its_time(web_world: World) -> None:
    """Webmail does not schedule a message for him, and neither does an EWS program. One can write
    him into a message that waits already: it is not lost, and he is not passed over in silence."""
    world = web_world
    assert world.browser is not None
    due = (datetime.now(UTC) + timedelta(days=1)).replace(second=0, microsecond=0)
    letter = [("compose_id", CID), ("subject", "Party"), ("body", "<div>On Friday</div>")]
    letter += [("to", ANN), ("when", due.strftime("%Y-%m-%dT%H:%M"))]
    refused = await world.browser.post("/mail/compose/schedule", [*letter, ("cc", "Ben Moor")])
    assert refused.status == 422 and "“Ben Moor”" in (await refused.json())["error"]
    assert (await world.browser.post("/mail/compose/schedule", letter)).status == 200
    held = await world.mac.item("outbox", "Party")
    ben = "<t:Mailbox><t:Name>Ben</t:Name><t:EmailAddress>Ben Moor</t:EmailAddress></t:Mailbox>"
    await mac_update_ok(
        world.mac,
        held,
        '<t:SetItemField><t:FieldURI FieldURI="message:CcRecipients"/><t:Message>'
        f"<t:CcRecipients>{ben}</t:CcRecipients></t:Message></t:SetItemField>",
    )
    factory = world.server.factory
    with session_scope(factory) as session:
        row_id = session.scalars(select(OutboundMessage.id)).one()
    assert run_blocking(release_steps(factory, factory, row_id, now=due)) == "sent"
    reached, reports = await relayed(world)
    assert reached == ["ann@remote.example"]
    assert len(reports) == 1 and "Ben Moor" in reports[0], reports
