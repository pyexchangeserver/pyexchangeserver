"""The page, the sidebar, the list and its paging."""

from __future__ import annotations

from datetime import timedelta

from lxml import html as lxml_html

from pyexchangeserver.store import SpecialFolder, current_watermark, session_scope

from ..harness import ORIGIN
from ..helpers import (
    assert_clean_markup,
    assert_cross_mailbox_404,
    assert_live_panes_ask_with_since,
)
from .helpers import PNG, Mail, build_message


def _tree(text: str):  # noqa: ANN202
    return lxml_html.fromstring(text)


async def post(harness, path: str, data: dict[str, str] | None = None, **headers: str):  # noqa: ANN001, ANN201
    token = await harness.csrf_token(harness.client)
    return await harness.client.post(
        path,
        data=data or {},
        headers={"Origin": ORIGIN, "X-CSRF-Token": token, **headers},
        allow_redirects=False,
    )


async def test_mail_is_the_inbox_and_the_page_has_three_panes(mail_web) -> None:
    harness, mail = mail_web
    mail.deliver(subject="First")
    inbox = mail.fid(SpecialFolder.INBOX)
    at_mail = await (await harness.client.get("/mail")).text()
    assert "First" in at_mail and "<title>(1) Mail - Webmail</title>" in at_mail
    page = await harness.client.get(f"/mail/folder/{inbox}")
    text = await page.text()
    assert page.status == 200
    assert "First" in text and "No Message Selected" in text
    assert_clean_markup(text)
    tree = _tree(text)
    assert tree.xpath('//*[@id="pane-sidebar"]') and tree.xpath('//*[@id="mail-list"]')
    assert tree.xpath('//script[contains(@src, "js/mail.js")]')
    assert tree.xpath('//link[contains(@href, "css/mail.css")]')
    assert tree.xpath('//*[@id="pane-sidebar"]//a[@href="/mail/compose"][@data-shortcut="compose"]')
    assert tree.xpath('//*[@id="pane-list"]//a[@href="#pane-sidebar"][@aria-label]')
    assert tree.xpath('//*[@id="pane-sidebar"]//a[@href="#pane-list"]')
    assert tree.xpath(
        '//button[@data-mail-pick][@aria-pressed="false"][@aria-label="Select First"]'
    )
    assert tree.xpath('//*[@data-selection-count][@role="status"]')
    assert tree.xpath('//*[@class="mail-selection"]//*[@data-shortcut="delete-selected"]')
    assert tree.xpath('//*[@class="mail-selection"]//form[@action="/mail/actions/flag"]')
    assert not tree.xpath('//a[@href="/mail/compose?reply=0"]')


async def test_clear_search_returns_to_the_same_folder(mail_web) -> None:
    harness, mail = mail_web
    path = f"/mail/folder/{mail.fid(SpecialFolder.SENT)}"
    text = await (await harness.client.get(f"{path}?q=return&scope=all&field=subject")).text()
    (clear,) = _tree(text).xpath('//a[@aria-label="Clear search"]')
    assert clear.get("href") == clear.get("hx-get") == path
    assert clear.get("hx-target") == "#main"


async def test_the_sidebar_lists_the_folders_in_order_with_unread_counts(mail_web) -> None:
    harness, mail = mail_web
    mail.deliver(subject="a")
    mail.deliver(subject="b")
    mail.deliver(subject="c", read=True)
    mail.deliver(subject="junk", role=SpecialFolder.JUNK)
    mail.deliver(subject="sent copy", role=SpecialFolder.SENT)
    mail.deliver(subject="draft", role=SpecialFolder.DRAFTS)
    work = mail.new_folder("Work")
    mail.deliver(subject="w1", fid=work)
    archive = mail.new_folder("Archive")
    mail.deliver(subject="old", fid=archive, read=True)
    inbox = mail.fid(SpecialFolder.INBOX)
    text = await (await harness.client.get(f"/mail/folder/{inbox}")).text()
    tree = _tree(text)
    labels = [
        (
            "".join(a.xpath('.//span[@class="sidebar-item-label"]/text()')),
            "".join(a.xpath('.//span[@class="sidebar-item-count"]/text()')),
        )
        for a in tree.xpath('//a[contains(@class, "mail-folder")]')
    ]
    assert labels == [
        ("Inbox", "2"),
        ("Flagged", ""),
        ("Drafts", "1"),
        ("Sent", ""),
        ("Junk", "1"),
        ("Trash", ""),
        ("Archive", ""),
        ("Work", "1"),
    ]
    assert tree.xpath('//*[@data-inbox-unread="2"]')
    assert "(2) Inbox" in text, "the tab title carries the Inbox unread count"
    # The folder is listed once: Archive among the special ones, not again under Folders.
    assert text.count('sidebar-item-label">Archive') == 1


async def test_user_folders_form_a_tree(mail_web) -> None:
    harness, mail = mail_web
    projects = mail.new_folder("Projects")
    mail.new_folder("Alpha", parent_fid=projects)
    mail.new_folder("Beta", parent_fid=projects)
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = _tree(await (await harness.client.get(f"/mail/folder/{inbox}")).text())
    rows = tree.xpath('//a[contains(@class, "mail-folder") and contains(@class, "depth-")]')
    nested = {
        "".join(a.xpath('.//span[@class="sidebar-item-label"]/text()')): a.get("class")
        for a in rows
    }
    assert "depth-0" in nested["Projects"]
    assert "depth-1" in nested["Alpha"] and "depth-1" in nested["Beta"]
    # every row is a .mail-folder-item (the CSS that hides a folder's ... until hover keys on
    # it); a user folder also has-menu, a special folder has no menu
    label = './a//span[@class="sidebar-item-label"]/text()'
    items = {
        "".join(li.xpath(label)): li.get("class", "").split()
        for li in tree.xpath('//li[./a[contains(@class, "mail-folder")]]')
    }
    assert items["Projects"] == items["Alpha"] == ["mail-folder-item", "has-menu"]
    assert items["Inbox"] == ["mail-folder-item"]
    assert tree.xpath('//li[contains(@class, "has-menu")]/details[contains(@class, "folder-menu")]')


async def test_a_list_row_shows_sender_subject_preview_marks_and_the_open_one(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        subject="Quarterly numbers",
        text="The preview text that the row shows.\n",
        attachments=[("a.pdf", "application/pdf", b"%PDF")],
    )
    inbox = mail.fid(SpecialFolder.INBOX)
    text = await (await harness.client.get(f"/mail/folder/{inbox}/message/{mid}")).text()
    row = _tree(text).xpath(f'//a[@data-mid="{mid}"]')[0]
    assert row.get("aria-current") == "true"
    assert "is-unread" in row.get("class")
    assert row.xpath('.//span[@class="mail-row-from"]/text()') == ["Bob Sender"]
    assert row.xpath('.//span[@class="mail-avatar"]/text()') == ["BS"]
    assert row.xpath('.//span[contains(@class, "mail-row-subject")]/text()') == [
        "Quarterly numbers"
    ]
    assert "The preview text" in "".join(row.xpath('.//span[contains(@class, "preview")]/text()'))
    assert row.xpath('.//*[local-name()="use"][contains(@href, "#paperclip")]')
    assert row.get("href") == f"/mail/folder/{inbox}/message/{mid}"
    assert row.get("hx-get") == f"/mail/message/{mid}"


async def test_sent_and_drafts_rows_show_who_it_went_to(mail_web) -> None:
    harness, mail = mail_web
    mail.deliver(
        sender="alice@example.invalid",
        to="Carol Example <carol@example.net>",
        subject="out",
        role=SpecialFolder.SENT,
    )
    sent = mail.fid(SpecialFolder.SENT)
    text = await (await harness.client.get(f"/mail/folder/{sent}")).text()
    assert "Carol Example" in text


async def test_the_list_pages_by_keyset_without_repeats_or_gaps(mail_web) -> None:
    harness, mail = mail_web
    for index in range(7):
        # equal timestamps on purpose: the order falls back to the message id
        mail.deliver(
            subject=f"m{index}",
            age=timedelta(minutes=10) if index < 4 else timedelta(minutes=index),
        )
    inbox = mail.fid(SpecialFolder.INBOX)
    seen: list[str] = []
    url = f"/mail/folder/{inbox}"
    from pyexchangeserver.web.apps.mail import model

    with session_scope(harness.factory) as session:
        scope = model.folder_scope(session, mail.mailbox_id, str(inbox))
        assert scope is not None
        cursor = None
        while True:
            page = model.list_messages(session, mail.mailbox_id, scope, after=cursor, limit=3)
            seen += [m.subject for m in page.messages]
            if page.next_cursor is None:
                break
            cursor = model.parse_cursor(page.next_cursor.encode())
    assert sorted(seen) == sorted(f"m{i}" for i in range(7)) and len(seen) == 7
    del url


async def test_the_more_pane_serves_the_next_rows_and_a_new_sentinel(mail_web) -> None:
    harness, mail = mail_web
    for index in range(55):
        mail.deliver(subject=f"bulk {index}", age=timedelta(minutes=index + 1))
    inbox = mail.fid(SpecialFolder.INBOX)
    first = _tree(await (await harness.client.get(f"/mail/folder/{inbox}")).text())
    assert len(first.xpath('//a[contains(@class, "mail-row")]')) == 50
    sentinel = first.xpath("//li[@data-mail-more]")[0]
    assert sentinel.get("hx-trigger") == "intersect once"
    more = await harness.client.get(sentinel.get("hx-get"))
    assert more.status == 200
    rows = _tree(f"<ul>{await more.text()}</ul>")
    assert len(rows.xpath('//a[contains(@class, "mail-row")]')) == 5
    assert not rows.xpath("//li[@data-mail-more]"), "no sentinel after the last page"
    assert rows.xpath('//a[contains(@class, "mail-row")]')[-1].xpath(
        './/span[contains(@class, "mail-row-subject")]/text()'
    ) == ["bulk 54"]


async def test_a_refresh_keeps_as_many_rows_as_the_list_shows(mail_web) -> None:
    harness, mail = mail_web
    for index in range(60):
        mail.deliver(subject=f"r{index}", age=timedelta(minutes=index))
    inbox = mail.fid(SpecialFolder.INBOX)
    response = await harness.client.get(f"/mail/pane/list?folder={inbox}&limit=120")
    assert len(_tree(await response.text()).xpath('//a[contains(@class, "mail-row")]')) == 60
    plain = await harness.client.get(f"/mail/pane/list?folder={inbox}")
    assert len(_tree(await plain.text()).xpath('//a[contains(@class, "mail-row")]')) == 50


async def test_panes_answer_204_when_nothing_they_show_changed(mail_web) -> None:
    harness, mail = mail_web
    mail.deliver(subject="one")
    inbox = mail.fid(SpecialFolder.INBOX)
    with session_scope(harness.factory) as session:
        since = current_watermark(session, mail.mailbox_id)
    for pane in ("sidebar", "list"):  # the panes' own refresh URLs carry their watermark
        rendered = await harness.client.get(f"/mail/pane/{pane}?folder={inbox}")
        assert_live_panes_ask_with_since(await rendered.text())
    sidebar = await harness.client.get(f"/mail/pane/sidebar?folder={inbox}&since={since}")
    assert sidebar.status == 204
    mail.deliver(subject="to sent", role=SpecialFolder.SENT)  # another folder
    assert (
        await harness.client.get(f"/mail/pane/sidebar?folder={inbox}&since={since}")
    ).status == 200
    # the list shows the threaded Inbox: counts come from other folders, so any change re-renders
    # (threads on by default); with threads off only the folder's own changes do.
    await post(harness, "/mail/prefs/threads", {"on": "0", "back": f"/mail/folder/{inbox}"})
    with session_scope(harness.factory) as session:
        since = current_watermark(session, mail.mailbox_id)
    mail.deliver(subject="again to sent", role=SpecialFolder.SENT)
    assert (await harness.client.get(f"/mail/pane/list?folder={inbox}&since={since}")).status == 204
    mail.deliver(subject="new inbox mail")
    changed = await harness.client.get(f"/mail/pane/list?folder={inbox}&since={since}")
    assert changed.status == 200 and "new inbox mail" in await changed.text()


async def test_the_read_state_comes_from_a_post_never_from_the_get(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="unread one")
    inbox = mail.fid(SpecialFolder.INBOX)
    for path in (
        f"/mail/message/{mid}",
        f"/mail/message/{mid}/body",
        f"/mail/folder/{inbox}/message/{mid}",
    ):
        await harness.client.get(path, headers={"HX-Request": "true"})
        assert not mail.is_read(mid), f"GET {path} marked the message read"
    reader = await (
        await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    ).text()
    assert f'data-mark-read="/mail/message/{mid}/read"' in reader
    assert (await post(harness, f"/mail/message/{mid}/read", {"read": "1"})).status == 204
    assert mail.is_read(mid)
    assert (await post(harness, f"/mail/message/{mid}/read", {"read": "0"})).status == 204
    assert not mail.is_read(mid)
    again = await (
        await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    ).text()
    assert "data-mark-read" in again
    await post(harness, f"/mail/message/{mid}/read", {"read": "1"})
    read_view = await (
        await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    ).text()
    assert "data-mark-read" not in read_view, "an already-read message schedules nothing"


async def test_the_mark_read_preference_sets_the_delay_or_turns_it_off(mail_web) -> None:
    from pyexchangeserver.web.apps.mail import model
    from pyexchangeserver.web.core.prefs import set_pref

    harness, mail = mail_web
    mid = mail.deliver(subject="x")
    for choice, expected in (("2s", 'data-mark-delay="2000"'), ("now", 'data-mark-delay="0"')):
        with session_scope(harness.factory) as session:
            model.set_mark_read(session, mail.user_id, choice)
        page = await (
            await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
        ).text()
        assert expected in page
    with session_scope(harness.factory) as session:
        set_pref(session, mail.user_id, model.PREF_MARK_READ, "off")
    page = await (
        await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    ).text()
    assert "data-mark-read" not in page


async def test_opening_the_fragment_url_directly_shows_the_page(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="x")
    inbox = mail.fid(SpecialFolder.INBOX)
    response = await harness.client.get(f"/mail/message/{mid}", allow_redirects=False)
    assert response.status == 303
    assert response.headers["Location"] == f"/mail/folder/{inbox}/message/{mid}"


async def test_another_mailboxs_ids_are_a_plain_404(make_web) -> None:
    harness = await make_web()
    mine = Mail(harness)
    mid = mine.deliver(subject="alice only", attachments=[("a.txt", "text/plain", b"hi")])
    inbox = mine.new_folder("Alice private")  # folder ids repeat across mailboxes; this one is hers
    bob = harness.add_user("bob@example.invalid")
    intruder = harness.browser(bob)
    missing = 987654321
    token = await harness.csrf_token(intruder)
    for owners, nowhere in (
        (f"/mail/message/{mid}", f"/mail/message/{missing}"),
        (f"/mail/message/{mid}/body", f"/mail/message/{missing}/body"),
        (f"/mail/message/{mid}/attachment/0", f"/mail/message/{missing}/attachment/0"),
        (f"/mail/folder/{inbox}", f"/mail/folder/{missing}"),
        (f"/mail/folder/{inbox}/message/{mid}", f"/mail/folder/{inbox}/message/{missing}"),
    ):
        await assert_cross_mailbox_404(intruder, owners, nowhere)
    for suffix in ("read", "remote"):
        await assert_cross_mailbox_404(
            intruder,
            f"/mail/message/{mid}/{suffix}",
            f"/mail/message/{missing}/{suffix}",
            method="POST",
            headers={"Origin": ORIGIN, "X-CSRF-Token": token},
        )
    assert not mine.is_read(mid)


async def test_unknown_or_malformed_folder_references_are_404(mail_web) -> None:
    harness, mail = mail_web
    calendar_fid = mail.fid(SpecialFolder.CALENDAR)
    for ref in ("nope", "99999999999999999999", calendar_fid):
        assert (await harness.client.get(f"/mail/folder/{ref}")).status == 404


async def test_inline_png_helper_is_a_valid_image() -> None:
    assert PNG.startswith(b"\x89PNG") and build_message(subject="x")


async def test_messages_received_at_the_same_instant_page_by_message_id(mail_web) -> None:
    from datetime import UTC, datetime

    from pyexchangeserver.web.apps.mail import model

    harness, mail = mail_web
    instant = datetime(2026, 6, 1, 12, 0, 0, 123456, tzinfo=UTC)
    for index in range(8):
        mail.deliver(subject=f"same {index}", received=instant)
    inbox = mail.fid(SpecialFolder.INBOX)
    seen: list[str] = []
    with session_scope(harness.factory) as session:
        scope = model.folder_scope(session, mail.mailbox_id, str(inbox))
        assert scope is not None
        cursor = None
        while True:
            page = model.list_messages(session, mail.mailbox_id, scope, after=cursor, limit=3)
            seen += [m.subject for m in page.messages]
            if page.next_cursor is None:
                break
            cursor = model.parse_cursor(page.next_cursor.encode())
    assert seen == [f"same {i}" for i in range(7, -1, -1)]  # newest message id first


async def test_reply_and_forward_have_no_shortcut_while_no_message_is_open(mail_web) -> None:
    """The switched-off Reply / Reply All / Forward links of the empty reader kept
    their shortcut, so r / R / f opened a blank compose from `?reply=0`."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Open me")
    inbox = mail.fid(SpecialFolder.INBOX)
    empty = lxml_html.fromstring(await (await harness.client.get(f"/mail/folder/{inbox}")).text())
    for name in ("reply", "replyall", "forward"):
        assert not empty.xpath(f'//*[@data-shortcut="{name}"]'), name
    assert empty.xpath('//*[@data-shortcut="compose"]'), "Compose is always there"
    opened = lxml_html.fromstring(
        await (await harness.client.get(f"/mail/folder/{inbox}/message/{mid}")).text()
    )
    for name in ("reply", "replyall", "forward"):
        assert len(opened.xpath(f'//*[@data-shortcut="{name}"]')) == 1, name
