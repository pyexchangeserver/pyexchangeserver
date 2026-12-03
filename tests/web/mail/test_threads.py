"""One row per conversation, the conversation in the reader, and the switch."""

from __future__ import annotations

from datetime import timedelta

from lxml import html as lxml_html

from pyexchangeserver.store import SpecialFolder, session_scope
from pyexchangeserver.web.apps.mail import model

from .helpers import Mail
from .test_pages import post


def thread(mail: Mail, *, subject: str = "Trip", sent_reply: bool = True) -> list[int]:
    """Four messages of one conversation: three in the Inbox and your reply in Sent Items."""
    ids = ["<t1@x.invalid>", "<t2@x.invalid>", "<t3@x.invalid>", "<t4@x.invalid>"]
    mids = [
        mail.deliver(
            subject=subject,
            text="first\n",
            message_id=ids[0],
            age=timedelta(hours=4),
            read=True,
        ),
        mail.deliver(
            subject=f"Re: {subject}",
            text="second\n",
            message_id=ids[1],
            in_reply_to=ids[0],
            references=ids[0],
            age=timedelta(hours=3),
            read=True,
        ),
    ]
    if sent_reply:
        mids.append(
            mail.deliver(
                subject=f"Re: {subject}",
                sender="alice@example.invalid",
                to="Bob Sender <bob@example.net>",
                text="my reply\n",
                message_id=ids[2],
                in_reply_to=ids[1],
                references=f"{ids[0]} {ids[1]}",
                age=timedelta(hours=2),
                role=SpecialFolder.SENT,
                read=True,
            )
        )
    mids.append(
        mail.deliver(
            subject=f"Re: {subject}",
            text="the newest\n",
            message_id=ids[3],
            in_reply_to=ids[2],
            references=" ".join(ids[:3]),
            age=timedelta(hours=1),
        )
    )
    return mids


def rows_of(tree) -> list:  # noqa: ANN001, ANN201
    return tree.xpath('//a[contains(@class, "mail-row")]')


def row_subjects(tree) -> list[str]:  # noqa: ANN001
    return [
        "".join(r.xpath('.//span[contains(@class, "mail-row-subject")]/text()'))
        for r in rows_of(tree)
    ]


async def inbox_tree(harness, mail: Mail):  # noqa: ANN001, ANN201
    inbox = mail.fid(SpecialFolder.INBOX)
    return lxml_html.fromstring(await (await harness.client.get(f"/mail/folder/{inbox}")).text())


async def test_a_conversation_is_one_row_with_its_newest_message_and_a_count(mail_web) -> None:
    harness, mail = mail_web
    thread(mail)
    mail.deliver(subject="Unrelated", text="x\n", age=timedelta(minutes=10))
    tree = await inbox_tree(harness, mail)
    assert row_subjects(tree) == ["Unrelated", "Re: Trip"]
    trip = rows_of(tree)[1]
    # four messages: three in the Inbox and your Sent reply; the newest in THIS folder is the row
    assert trip.xpath('.//span[@class="mail-count"]/text()') == ["4"]
    assert "the newest" in "".join(trip.xpath('.//span[contains(@class, "preview")]/text()'))
    assert "is-unread" in trip.get("class"), "one message of the conversation is unread"
    assert not rows_of(tree)[0].xpath('.//span[@class="mail-count"]')


async def test_a_conversation_is_read_when_all_its_messages_in_the_folder_are(mail_web) -> None:
    harness, mail = mail_web
    mids = thread(mail)
    await post(harness, f"/mail/message/{mids[-1]}/read", {"read": "1"})
    tree = await inbox_tree(harness, mail)
    assert "is-unread" not in rows_of(tree)[0].get("class")


async def test_turning_threads_off_lists_every_message(mail_web) -> None:
    harness, mail = mail_web
    thread(mail)
    inbox = mail.fid(SpecialFolder.INBOX)
    response = await post(
        harness, "/mail/prefs/threads", {"on": "0", "back": f"/mail/folder/{inbox}"}
    )
    assert response.status == 303 and response.headers["Location"] == f"/mail/folder/{inbox}"
    tree = await inbox_tree(harness, mail)
    assert len(rows_of(tree)) == 3 and not tree.xpath('//span[@class="mail-count"]')
    assert tree.xpath('//button[@role="menuitemcheckbox"][@aria-checked="false"]')
    with session_scope(harness.factory) as session:
        assert model.mail_prefs(session, mail.user_id).threads is False
    htmx = await post(
        harness,
        "/mail/prefs/threads",
        {"on": "1", "back": f"/mail/folder/{inbox}"},
        **{"HX-Request": "true"},
    )
    assert htmx.status == 204 and htmx.headers["HX-Redirect"] == f"/mail/folder/{inbox}"
    assert len(rows_of(await inbox_tree(harness, mail))) == 1


async def test_the_threads_switch_refuses_an_outside_redirect(mail_web) -> None:
    harness, _mail = mail_web
    for target in ("https://evil.example/", "//evil.example", "/calendar"):
        response = await post(harness, "/mail/prefs/threads", {"on": "0", "back": target})
        assert response.headers["Location"] == "/mail"


async def test_a_message_without_a_conversation_is_its_own_thread(mail_web) -> None:
    harness, mail = mail_web
    for subject in ("lonely one", "lonely two"):
        raw = (
            f"From: Bob <bob@example.net>\r\nTo: alice@example.invalid\r\n"
            f"Subject: {subject}\r\nDate: Mon, 01 Jun 2026 10:00:00 +0000\r\n\r\nbody\r\n"
        ).encode()
        mail.deliver(raw)
    tree = await inbox_tree(harness, mail)
    assert sorted(row_subjects(tree)) == ["lonely one", "lonely two"]
    assert not tree.xpath('//span[@class="mail-count"]')


async def test_drafts_always_list_individually(mail_web) -> None:
    harness, mail = mail_web
    mail.deliver(subject="Plan", message_id="<d1@x.invalid>", role=SpecialFolder.DRAFTS)
    mail.deliver(
        subject="Re: Plan",
        message_id="<d2@x.invalid>",
        in_reply_to="<d1@x.invalid>",
        role=SpecialFolder.DRAFTS,
    )
    drafts = mail.fid(SpecialFolder.DRAFTS)
    tree = lxml_html.fromstring(await (await harness.client.get(f"/mail/folder/{drafts}")).text())
    assert len(rows_of(tree)) == 2


async def test_trash_and_junk_stay_out_of_the_count_and_the_reader(mail_web) -> None:
    harness, mail = mail_web
    mids = thread(mail)
    mail.deliver(
        subject="Re: Trip",
        message_id="<t5@x.invalid>",
        in_reply_to="<t1@x.invalid>",
        role=SpecialFolder.DELETED,
    )
    mail.deliver(
        subject="Re: Trip",
        message_id="<t6@x.invalid>",
        in_reply_to="<t1@x.invalid>",
        role=SpecialFolder.JUNK,
    )
    tree = await inbox_tree(harness, mail)
    assert rows_of(tree)[0].xpath('.//span[@class="mail-count"]/text()') == ["4"]
    reader = await harness.client.get(f"/mail/message/{mids[-1]}", headers={"HX-Request": "true"})
    cards = lxml_html.fromstring(f"<div>{await reader.text()}</div>").xpath("//details[@data-mid]")
    assert len(cards) == 4


async def test_the_reader_shows_the_conversation_oldest_first_with_the_sent_reply(
    mail_web,
) -> None:
    harness, mail = mail_web
    mids = thread(mail)
    response = await harness.client.get(f"/mail/message/{mids[-1]}", headers={"HX-Request": "true"})
    tree = lxml_html.fromstring(f"<div>{await response.text()}</div>")
    cards = tree.xpath("//details[@data-mid]")
    assert [c.get("data-mid") for c in cards] == [str(m) for m in mids]  # oldest first
    assert [c.get("open") is not None for c in cards] == [False, False, False, True]
    assert tree.xpath('//span[contains(@class,"thread-count")]/text()') == ["4 messages"]
    assert tree.xpath('//h2[@class="mail-subject"]/text()') == ["Re: Trip"]
    sent_card = cards[2]
    assert sent_card.xpath('.//span[@class="mail-from"]/text()') == ["alice@example.invalid"]
    assert len(tree.xpath("//iframe")) == 4
    # earlier messages are collapsed, with their preview; the frames load lazily
    assert all(f.get("loading") == "lazy" for f in tree.xpath("//iframe"))
    assert "second" in "".join(cards[1].xpath('.//span[contains(@class,"card-preview")]//text()'))


async def test_opening_an_older_message_expands_that_one(mail_web) -> None:
    harness, mail = mail_web
    mids = thread(mail)
    response = await harness.client.get(f"/mail/message/{mids[1]}", headers={"HX-Request": "true"})
    cards = lxml_html.fromstring(f"<div>{await response.text()}</div>").xpath(
        "//details[@data-mid]"
    )
    assert [c.get("open") is not None for c in cards] == [False, True, False, False]


async def test_a_message_opened_from_trash_is_alone(mail_web) -> None:
    harness, mail = mail_web
    thread(mail)
    trashed = mail.deliver(
        subject="Re: Trip",
        message_id="<t7@x.invalid>",
        in_reply_to="<t1@x.invalid>",
        role=SpecialFolder.DELETED,
    )
    response = await harness.client.get(f"/mail/message/{trashed}", headers={"HX-Request": "true"})
    tree = lxml_html.fromstring(f"<div>{await response.text()}</div>")
    assert not tree.xpath("//details[@data-mid]") and len(tree.xpath("//iframe")) == 1


async def test_the_single_message_reader_when_threads_are_off(mail_web) -> None:
    harness, mail = mail_web
    mids = thread(mail)
    await post(harness, "/mail/prefs/threads", {"on": "0"})
    response = await harness.client.get(f"/mail/message/{mids[-1]}", headers={"HX-Request": "true"})
    tree = lxml_html.fromstring(f"<div>{await response.text()}</div>")
    assert not tree.xpath("//details[@data-mid]") and len(tree.xpath("//iframe")) == 1


async def test_reading_a_conversation_marks_its_messages_in_the_folder_read(mail_web) -> None:
    harness, mail = mail_web
    first = mail.deliver(subject="Q", message_id="<c1@x.invalid>", age=timedelta(hours=2))
    second = mail.deliver(
        subject="Re: Q",
        message_id="<c2@x.invalid>",
        in_reply_to="<c1@x.invalid>",
        age=timedelta(hours=1),
    )
    response = await harness.client.get(f"/mail/message/{second}", headers={"HX-Request": "true"})
    assert 'data-mark-conversation="1"' in await response.text()
    await post(harness, f"/mail/message/{second}/read", {"read": "1", "conversation": "1"})
    assert mail.is_read(first) and mail.is_read(second)


async def test_conversation_rows_page_without_repeats(mail_web) -> None:
    harness, mail = mail_web
    for n in range(70):
        mail.deliver(
            subject=f"C{n}", message_id=f"<p{n}a@x.invalid>", age=timedelta(minutes=2 * n + 10)
        )
        mail.deliver(
            subject=f"Re: C{n}",
            message_id=f"<p{n}b@x.invalid>",
            in_reply_to=f"<p{n}a@x.invalid>",
            age=timedelta(minutes=2 * n + 9),
        )
    inbox = mail.fid(SpecialFolder.INBOX)
    seen: list[str] = []
    with session_scope(harness.factory) as session:
        scope = model.folder_scope(session, mail.mailbox_id, str(inbox))
        assert scope is not None
        cursor = None
        while True:
            page = model.list_messages(
                session, mail.mailbox_id, scope, after=cursor, limit=25, threaded=True
            )
            assert all(m.count == 2 for m in page.messages)
            seen += [m.conversation_id or "" for m in page.messages]
            if page.next_cursor is None:
                break
            cursor = model.parse_cursor(page.next_cursor.encode())
    assert len(seen) == 70 and len(set(seen)) == 70
