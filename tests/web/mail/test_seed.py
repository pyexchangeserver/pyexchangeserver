"""The dev-instance seed gives the realistic mailbox the visual check needs."""

from __future__ import annotations

from lxml import html as lxml_html
from sqlalchemy import func, select

from pyexchangeserver.store import Item, Mailbox, SpecialFolder, session_scope
from pyexchangeserver.web.dev import mail as seed_mail

from .helpers import Mail
from .test_reader import reader
from .test_search import page
from .test_threads import row_subjects, rows_of


async def seeded(make_web):  # noqa: ANN001, ANN201
    harness = await make_web()
    mail = Mail(harness)
    with session_scope(harness.factory) as session:
        mailbox = session.get(Mailbox, mail.mailbox_id)
        assert mailbox is not None
        seed_mail.seed(session, mailbox, address=mail.address, peer="bob@example.invalid")
    return harness, mail


async def test_the_seed_makes_a_realistic_mailbox(make_web) -> None:
    harness, mail = await seeded(make_web)
    with session_scope(harness.factory) as session:
        total = session.scalar(
            select(func.count()).select_from(Item).where(Item.mailbox_id == mail.mailbox_id)
        )
        unread = session.scalar(
            select(func.count())
            .select_from(Item)
            .where(Item.mailbox_id == mail.mailbox_id, Item.is_read.is_(False))
        )
    assert total is not None and total >= 40
    assert unread is not None and 5 <= unread < total
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = await page(harness, f"/mail/folder/{inbox}")
    assert len(rows_of(tree)) == 50 or len(rows_of(tree)) > 25
    labels = tree.xpath(
        '//a[contains(@class,"mail-folder")]//span[@class="sidebar-item-label"]/text()'
    )
    assert {"Projects", "Alpha", "Archive", "Flagged", "Drafts"} <= set(labels)


async def test_the_seeded_conversation_has_four_messages_with_your_reply(make_web) -> None:
    harness, mail = await seeded(make_web)
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = await page(harness, f"/mail/folder/{inbox}")
    row = next(r for r in rows_of(tree) if "Trip to the coast" in r.text_content())
    assert row.xpath('.//span[@class="mail-count"]/text()') == ["4"]
    mid = int(row.get("data-mid"))
    opened = await reader(harness, mid)
    cards = opened.xpath("//details[@data-mid]")
    assert len(cards) == 4
    assert cards[2].xpath('.//span[@class="mail-from"]/text()') == ["You"] or cards[2].xpath(
        './/span[@class="mail-from"]/text()'
    )[0].startswith("You")


async def test_the_seed_has_flagged_mail_an_invitation_and_the_hostile_message(make_web) -> None:
    harness, mail = await seeded(make_web)
    flagged = await page(harness, "/mail/folder/flagged")
    assert len(rows_of(flagged)) == 2
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = await page(harness, f"/mail/folder/{inbox}")
    by_subject = {
        "".join(r.xpath('.//span[contains(@class,"mail-row-subject")]/text()')): int(
            r.get("data-mid")
        )
        for r in rows_of(tree)
    }
    invite = by_subject["Invitation: Design review"]
    assert (await reader(harness, invite)).xpath('//div[@class="invite-bar"]')
    hostile = next(mid for subject, mid in by_subject.items() if subject.startswith("Hostile HTML"))
    body = await (await harness.client.get(f"/mail/message/{hostile}/body")).text()
    for needle in (
        "<script",
        "onerror",
        "javascript:",
        "<form",
        "<iframe",
        "<svg",
        "tracker.example",
    ):
        assert needle not in body, needle
    assert "If you can read this sentence" in body
    newsletter = by_subject["Autumn newsletter"]
    page_html = lxml_html.tostring(await reader(harness, newsletter)).decode()
    assert "data-remote-bar" in page_html
    assert (
        "/mail/part/" in await (await harness.client.get(f"/mail/message/{newsletter}/body")).text()
    )
    assert (
        "minutes.pdf"
        in lxml_html.tostring(
            await reader(harness, by_subject["Minutes and sketch from Monday"])
        ).decode()
    )


async def test_the_seeded_folders_hold_their_mail(make_web) -> None:
    harness, mail = await seeded(make_web)
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = await page(harness, f"/mail/folder/{inbox}")
    archive = next(
        a.get("href")
        for a in tree.xpath('//a[contains(@class,"mail-folder")]')
        if a.text_content().strip().startswith("Archive")
    )
    in_archive = await page(harness, archive)
    assert len(rows_of(in_archive)) == 2 and all("(Archive)" in s for s in row_subjects(in_archive))
