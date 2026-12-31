"""A mail is begun on one device, lies in Drafts for days, and is sent from another. Its Date is the
time it was sent (RFC 5322 section 3.6.1), for the people it goes to and in Sent.

An iPhone, a Mac and an EWS program save a draft as a whole message, with the Date of that day. The
server kept it when the draft was sent, so the mail stood nine days down in the list of whoever got
it. What a client hands in finished keeps its Date: ``tests/mail/test_send_copy_stamping.py``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.utils import format_datetime, parsedate_to_datetime

import pytest
from lxml import html as lxml_html
from sqlalchemy import select

from pyexchangeserver.eas.wbxml import Element
from pyexchangeserver.ews.soap import NS_M
from pyexchangeserver.scheduledsend import release_steps
from pyexchangeserver.slotsteps import run_blocking
from pyexchangeserver.store import Item, OutboundMessage, session_scope
from scenarios.devices import SECOND_ADDRESS, Browser, World, mac_update_ok

BEGUN = datetime.now(UTC).replace(microsecond=0) - timedelta(days=9)
FAR = "far@remote.example"
TEXT = "<html><body>Dear Bob,</body></html>"
#: What the devices write, by the structure of the message.
SHAPES = {
    "html": ("text/html; charset=utf-8", TEXT),
    "both": (
        "multipart/alternative; boundary=B",
        f"--B\r\nContent-Type: text/plain\r\n\r\nDear Bob,\r\n"
        f"--B\r\nContent-Type: text/html\r\n\r\n{TEXT}\r\n--B--",
    ),
    "plain": ("text/plain; charset=utf-8", "Dear Bob,"),
}


def draft_mime(shape: str = "html", *, dated: bool = True) -> str:
    kind, body = SHAPES[shape]
    date = f"Date: {format_datetime(BEGUN)}\r\n" if dated else ""
    return (
        f"Content-Type: {kind}\r\nFrom: user-a@example.org\r\nMime-Version: 1.0 (1.0)\r\n{date}"
        f"Subject: Long letter\r\nMessage-Id: <begun-1@phone.example>\r\n"
        f"To: {FAR}, {SECOND_ADDRESS}\r\n\r\n{body}\r\n"
    )


async def begin(world: World, on: str, mime: str) -> int:
    """The draft as the device saves it; its number."""
    if on == "the iPhone":
        data = Element("AirSync", "ApplicationData")
        body = data.add(Element("AirSyncBase", "Body"))
        body.add(Element("AirSyncBase", "Type", text="4"))
        body.add(Element("AirSyncBase", "Data", text=mime))
        await world.iphone.add("Drafts", data)
    else:
        await world.mac.ews.create_item("SaveOnly", mime=mime.encode(), saved_folder="drafts")
    with session_scope(world.server.factory) as session:
        return session.scalars(select(Item.mid).where(Item.subject == "Long letter")).one()


async def finish(browser: Browser, mid: int, path: str, *, more: str = "", when: str = "") -> None:
    """What the composer does with an opened draft."""
    page = lxml_html.fromstring(await (await browser.get(f"/mail/compose?draft={mid}")).text())
    (panel,) = page.xpath('//*[@id="compose"]')
    body = panel.xpath('.//textarea[@id="compose-initial"]')[0].text_content() + more
    fields = [
        ("compose_id", panel.get("data-compose-id")),
        ("mid", str(mid)),
        ("cn", panel.get("data-cn")),
        *(("to", to) for to in (FAR, SECOND_ADDRESS)),
        ("subject", "Long letter"),
        ("body", body),
        *([("when", when)] if when else []),
    ]
    answer = await browser.post(f"/mail/compose/{path}", fields)
    assert answer.status == 200, await answer.text()


def dates(world: World) -> list[datetime]:
    """The Date of the mail as it is relayed, in the Inbox of the local recipient and in Sent."""
    with session_scope(world.server.factory) as session:
        relayed = [bytes(row.mime_blob) for row in session.scalars(select(OutboundMessage))]
        kept = [bytes(item.mime_blob or b"") for item in session.scalars(select(Item))]
        for item in session.scalars(select(Item)):
            assert item.date_sent is not None
    found = [message_from_bytes(raw).get_all("Date", []) for raw in (*relayed, *kept) if raw]
    assert [len(dates) for dates in found] == [1, 1, 1]
    return [parsedate_to_datetime(date) for (date,) in found]


def assert_sent_now(world: World) -> None:
    for date in dates(world):
        assert abs(datetime.now(UTC) - date) < timedelta(minutes=2), f"dated {date}"


@pytest.mark.parametrize("more", ["", "<div>here it is at last.</div>"], ids=["as it is", "edited"])
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("begun_on", ["the iPhone", "the Mac"])
async def test_a_draft_sent_from_webmail_has_the_date_of_that_day(
    web_world_ab: World, begun_on: str, shape: str, more: str
) -> None:
    world = web_world_ab
    assert world.browser is not None
    mid = await begin(world, begun_on, draft_mime(shape))
    await finish(world.browser, mid, "send", more=more)
    assert_sent_now(world)


@pytest.mark.parametrize("how", ["SendItem", "edited, SendItem", "UpdateItem"])
@pytest.mark.parametrize("dated", [True, False], ids=["", "no Date"])
@pytest.mark.parametrize("shape", SHAPES)
async def test_a_draft_sent_by_an_ews_program_has_the_date_of_that_day(
    web_world_ab: World, shape: str, dated: bool, how: str
) -> None:
    world = web_world_ab
    await begin(world, "the Mac", draft_mime(shape, dated=dated))
    item = await world.mac.item("drafts", "Long letter")
    subject = (
        '<t:SetItemField><t:FieldURI FieldURI="item:Subject"/><t:Message>'
        "<t:Subject>Long letter</t:Subject></t:Message></t:SetItemField>"
    )
    if how == "UpdateItem":
        sent = await world.mac.ews.call(
            '<m:UpdateItem ConflictResolution="AlwaysOverwrite" '
            'MessageDisposition="SendAndSaveCopy"><m:ItemChanges><t:ItemChange>'
            f'<t:ItemId Id="{item.item_id}"/><t:Updates>{subject}</t:Updates>'
            "</t:ItemChange></m:ItemChanges></m:UpdateItem>"
        )
        assert sent.findtext(f".//{{{NS_M}}}ResponseCode") == "NoError"
    else:
        if how.startswith("edited"):
            await mac_update_ok(world.mac, item, subject)
            item = await world.mac.item("drafts", "Long letter")
        (sent,) = await world.mac.ews.send_item(item.item_id, save_to_sent=True)
        assert sent.get("ResponseClass") == "Success"
    assert_sent_now(world)


async def test_a_mail_sent_later_has_the_date_of_the_day_it_goes(web_world_ab: World) -> None:
    """It had: the time that was chosen, and neither that of the draft nor that of the choice."""
    world = web_world_ab
    assert world.browser is not None
    mid = await begin(world, "the iPhone", draft_mime())
    due = (datetime.now(UTC) + timedelta(days=3)).replace(second=0, microsecond=0)
    await finish(world.browser, mid, "schedule", when=due.strftime("%Y-%m-%dT%H:%M"))
    factory = world.server.factory
    with session_scope(factory) as session:
        row_id = session.scalars(select(OutboundMessage.id)).one()
    assert run_blocking(release_steps(factory, factory, row_id, now=due + timedelta(days=1))) == (
        "sent"
    )
    assert set(dates(world)) == {due + timedelta(days=1)}


async def test_the_attached_mail_keeps_its_own_date(web_world_ab: World) -> None:
    """Only the message that is sent is dated, not one that lies in it."""
    world = web_world_ab
    inner = "Date: Mon, 06 Jul 2026 10:00:00 +0000\r\nSubject: Inner\r\n\r\nx\r\n"
    mime = draft_mime().replace("Content-Type: text/html; charset=utf-8", "X-Was: html")
    head, _, _body = mime.partition("\r\n\r\n")
    mime = (
        f"{head}\r\nContent-Type: multipart/mixed; boundary=M\r\n\r\n--M\r\n\r\nx\r\n"
        f"--M\r\nContent-Type: message/rfc822\r\n\r\n{inner}\r\n--M--\r\n"
    )
    await begin(world, "the Mac", mime)
    item = await world.mac.item("drafts", "Long letter")
    await world.mac.ews.send_item(item.item_id, save_to_sent=True)
    assert_sent_now(world)
    with session_scope(world.server.factory) as session:
        (row,) = session.scalars(select(OutboundMessage))
        assert b"Mon, 06 Jul 2026 10:00:00 +0000" in bytes(row.mime_blob)
