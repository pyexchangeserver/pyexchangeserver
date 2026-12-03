"""Search, the Flagged smart mailbox and the meeting-request bar."""

from __future__ import annotations

from datetime import timedelta

from lxml import html as lxml_html

from pyexchangeserver.store import SpecialFolder, session_scope
from pyexchangeserver.web.apps.mail import model

from .helpers import Mail
from .test_threads import row_subjects, rows_of


async def page(harness, path: str):  # noqa: ANN001, ANN201
    response = await harness.client.get(path)
    assert response.status == 200, path
    return lxml_html.fromstring(await response.text())


def seed_search(mail: Mail) -> dict[str, int]:
    return {
        "subject": mail.deliver(subject="Quarterly budget review", text="numbers inside\n"),
        "preview": mail.deliver(subject="Hello", text="the zebra crossing plan\n"),
        "from": mail.deliver(subject="Lunch", sender="Zebedee Smith <zeb@example.org>", text="x\n"),
        "to": mail.deliver(
            subject="Group note", to="alice@example.invalid, Quentin Quill <quill@example.net>"
        ),
        "other": mail.deliver(subject="Nothing relevant", text="plain\n"),
        "sent": mail.deliver(
            subject="Zebra sighting",
            sender="alice@example.invalid",
            to="Pat <pat@example.org>",
            role=SpecialFolder.SENT,
            read=True,
        ),
        "trash": mail.deliver(subject="Zebra in the trash", role=SpecialFolder.DELETED),
        "junk": mail.deliver(subject="Zebra pills", role=SpecialFolder.JUNK),
    }


async def test_search_matches_subject_preview_sender_and_recipients(mail_web) -> None:
    harness, mail = mail_web
    seed_search(mail)
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = await page(harness, f"/mail/folder/{inbox}?q=zebra")
    assert sorted(row_subjects(tree)) == ["Hello"]  # this folder: the preview match only
    assert tree.xpath('//p[contains(text(), "Searching subject, people and preview")]')
    assert "1 Result" in "".join(tree.xpath('//div[@class="mail-list-title"]//text()'))
    for term, expected in (
        ("budget", ["Quarterly budget review"]),
        ("zebedee", ["Lunch"]),  # sender, case-insensitive
        ("quill", ["Group note"]),  # a recipient
    ):
        found = await page(harness, f"/mail/folder/{inbox}?q={term}")
        assert row_subjects(found) == expected, term


async def test_the_search_scopes_from_to_subject(mail_web) -> None:
    harness, mail = mail_web
    seed_search(mail)
    inbox = mail.fid(SpecialFolder.INBOX)
    cases = {
        ("zeb", "from"): ["Lunch"],
        ("zeb", "to"): [],
        ("quill", "to"): ["Group note"],
        ("quill", "from"): [],
        ("zebra", "subject"): [],
        ("budget", "subject"): ["Quarterly budget review"],
        ("hello", "subject"): ["Hello"],
        ("zebra", "bogus"): ["Hello"],  # an unknown scope is "all"
    }
    for (term, field), expected in cases.items():
        tree = await page(harness, f"/mail/folder/{inbox}?q={term}&field={field}")
        assert row_subjects(tree) == expected, (term, field)


async def test_search_all_mail_leaves_out_trash_and_junk(mail_web) -> None:
    harness, mail = mail_web
    seed_search(mail)
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = await page(harness, f"/mail/folder/{inbox}?q=zebra&scope=all")
    assert sorted(row_subjects(tree)) == ["Hello", "Zebra sighting"]
    assert "All Mail" in "".join(tree.xpath('//div[@class="mail-list-title"]//text()'))
    # ...but a search IN the Trash folder looks there
    trash = mail.fid(SpecialFolder.DELETED)
    in_trash = await page(harness, f"/mail/folder/{trash}?q=zebra")
    assert row_subjects(in_trash) == ["Zebra in the trash"]


async def test_the_search_needs_two_characters_and_says_so(mail_web) -> None:
    harness, mail = mail_web
    seed_search(mail)
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = await page(harness, f"/mail/folder/{inbox}?q=z")
    assert not rows_of(tree) and "at least 2 characters" in lxml_html.tostring(tree).decode()
    blank = await page(harness, f"/mail/folder/{inbox}?q=")
    assert len(rows_of(blank)) == 5  # no search: the folder


async def test_wildcards_in_the_search_are_plain_characters(mail_web) -> None:
    harness, mail = mail_web
    mail.deliver(subject="Save 50% today")
    mail.deliver(subject="Save 500 today")
    mail.deliver(subject="a_b label")
    mail.deliver(subject="axb label")
    inbox = mail.fid(SpecialFolder.INBOX)
    assert row_subjects(await page(harness, f"/mail/folder/{inbox}?q=50%25")) == ["Save 50% today"]
    assert row_subjects(await page(harness, f"/mail/folder/{inbox}?q=a_b")) == ["a_b label"]


async def test_a_search_answers_at_most_200_messages(mail_web) -> None:
    harness, mail = mail_web
    for n in range(205):
        mail.deliver(subject=f"match number {n}", age=timedelta(minutes=n + 1))
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = await page(harness, f"/mail/folder/{inbox}?q=match")
    assert len(rows_of(tree)) == 200
    assert "first 200" in "".join(tree.xpath('//div[@class="mail-list-title"]//text()'))
    assert not tree.xpath("//li[@data-mail-more]"), "a search is one page"


async def test_the_search_form_is_a_plain_get_that_works_without_javascript(mail_web) -> None:
    harness, mail = mail_web
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = await page(harness, f"/mail/folder/{inbox}")
    form = tree.xpath('//form[contains(@class, "mail-search")]')[0]
    assert form.get("method") == "get" and form.get("action") == f"/mail/folder/{inbox}"
    field = form.xpath('.//input[@name="q"]')[0]
    assert field.get("minlength") == "2"


async def test_an_open_message_keeps_its_search_in_the_urls(mail_web) -> None:
    harness, mail = mail_web
    ids = seed_search(mail)
    inbox = mail.fid(SpecialFolder.INBOX)
    tree = await page(harness, f"/mail/folder/{inbox}/message/{ids['preview']}?q=zebra&scope=all")
    row = tree.xpath(f'//a[@data-mid="{ids["preview"]}"]')[0]
    assert row.get("aria-current") == "true"
    assert "q=zebra" in row.get("href") and "scope=all" in row.get("href")
    assert tree.xpath('//a[@data-shortcut="close"]')[0].get("href").endswith("?q=zebra&scope=all")


# ---- Flagged ---------------------------------------------------------------------------------


async def test_flagged_lists_all_flagged_mail_but_not_completed_or_discarded(mail_web) -> None:
    harness, mail = mail_web
    inbox_flag = mail.deliver(subject="Follow up with Bob")
    sent_flag = mail.deliver(
        subject="Waiting on Carol", role=SpecialFolder.SENT, sender="alice@example.invalid"
    )
    done = mail.deliver(subject="Completed one")
    trashed = mail.deliver(subject="Flagged in trash", role=SpecialFolder.DELETED)
    mail.deliver(subject="Not flagged")
    mail.set_flag(inbox_flag)
    mail.set_flag(sent_flag)
    mail.set_flag(done, status="1")
    mail.set_flag(trashed)
    tree = await page(harness, "/mail/folder/flagged")
    assert sorted(row_subjects(tree)) == ["Follow up with Bob", "Waiting on Carol"]
    assert "2 Messages" in "".join(tree.xpath('//div[@class="mail-list-title"]//text()'))
    flags = tree.xpath('//a[contains(@class,"mail-row")]//*[contains(@class,"mail-flag")]')
    assert len(flags) == 2
    current = tree.xpath('//a[contains(@class,"mail-folder")][@aria-current="true"]')
    assert len(current) == 1 and current[0].get("href") == "/mail/folder/flagged"
    inbox = mail.fid(SpecialFolder.INBOX)
    inbox_tree = await page(harness, f"/mail/folder/{inbox}")
    assert any(
        "mail-flag" in (e.get("class") or "")
        for e in inbox_tree.xpath(f'//a[@data-mid="{inbox_flag}"]//*[local-name()="svg"]')
    )


async def test_a_flagged_message_opens_inside_flagged_and_searches_there(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Follow up with Bob")
    mail.deliver(subject="Follow up elsewhere")
    mail.set_flag(mid)
    tree = await page(harness, f"/mail/folder/flagged/message/{mid}")
    assert tree.xpath(f'//a[@data-mid="{mid}"]')[0].get("aria-current") == "true"
    found = await page(harness, "/mail/folder/flagged?q=follow")
    assert row_subjects(found) == ["Follow up with Bob"]


# ---- the meeting-request bar -----------------------------------------------------------------

INVITE = (
    "BEGIN:VCALENDAR\r\nPRODID:-//t//EN\r\nVERSION:2.0\r\nMETHOD:REQUEST\r\nBEGIN:VEVENT\r\n"
    "UID:mail-test-1@t.invalid\r\nDTSTAMP:20261001T100000Z\r\nDTSTART:20261201T150000Z\r\n"
    "DTEND:20261201T160000Z\r\nSUMMARY:Design review\r\nSEQUENCE:0\r\n"
    "ORGANIZER;CN=Olga:mailto:olga@example.net\r\n"
    "ATTENDEE;CN=Alice;RSVP=TRUE;PARTSTAT=NEEDS-ACTION:mailto:alice@example.invalid\r\n"
    "END:VEVENT\r\nEND:VCALENDAR\r\n"
)


def invitation_mail() -> bytes:
    return (
        "From: Olga <olga@example.net>\r\nTo: alice@example.invalid\r\n"
        "Subject: Invitation: Design review\r\nMessage-ID: <inv1@x.invalid>\r\n"
        "Date: Thu, 01 Oct 2026 10:00:00 +0000\r\nMIME-Version: 1.0\r\n"
        'Content-Type: multipart/alternative; boundary="b"\r\n\r\n'
        "--b\r\nContent-Type: text/plain\r\n\r\nYou are invited.\r\n"
        f"--b\r\nContent-Type: text/calendar; method=REQUEST; charset=utf-8\r\n\r\n{INVITE}"
        "--b--\r\n"
    ).encode()


async def test_a_meeting_request_shows_accept_maybe_decline_posting_to_the_calendar(
    mail_web,
) -> None:
    harness, mail = mail_web
    mid = mail.deliver(invitation_mail())
    plain = mail.deliver(subject="Not a meeting")
    response = await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    tree = lxml_html.fromstring(f"<div>{await response.text()}</div>")
    bar = tree.xpath('//div[@class="invite-bar"]')[0]
    buttons = bar.xpath(".//button")
    assert [b.text_content().strip() for b in buttons] == ["Accept", "Maybe", "Decline"]
    assert {b.get("hx-post") for b in buttons} == {f"/calendar/invitations/{mid}/answer"}
    import json

    assert [json.loads(b.get("hx-vals"))["response"] for b in buttons] == [
        "accept",
        "tentative",
        "decline",
    ]
    assert all(json.loads(b.get("hx-vals"))["send_reply"] == "1" for b in buttons)
    other = await harness.client.get(f"/mail/message/{plain}", headers={"HX-Request": "true"})
    assert 'class="invite-bar"' not in await other.text()


async def test_an_out_of_date_meeting_request_has_no_bar(mail_web) -> None:
    from pyexchangeserver.eas.dataclasses.email import (
        MEETING_MESSAGE_OUTDATED,
        MEETING_MESSAGE_TYPE_KEY,
    )
    from pyexchangeserver.store import ItemProperty, touch_item
    from pyexchangeserver.store.constants import PT_UNICODE

    harness, mail = mail_web
    mid = mail.deliver(invitation_mail())
    with session_scope(harness.factory) as session:
        item = mail.item(session, mid)
        row = next((p for p in item.properties if p.prop_key == MEETING_MESSAGE_TYPE_KEY), None)
        if row is not None:
            row.value_text = MEETING_MESSAGE_OUTDATED
        else:
            item.properties.append(
                ItemProperty(
                    prop_key=MEETING_MESSAGE_TYPE_KEY,
                    prop_type=PT_UNICODE,
                    value_text=MEETING_MESSAGE_OUTDATED,
                )
            )
        touch_item(session, item)
    response = await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    assert 'class="invite-bar"' not in await response.text()


async def test_the_model_reports_flagged_and_search_counts(mail_web) -> None:
    harness, mail = mail_web
    ids = seed_search(mail)
    mail.set_flag(ids["subject"])
    with session_scope(harness.factory) as session:
        flagged = model.folder_scope(session, mail.mailbox_id, "flagged")
        assert flagged is not None
        result = model.list_messages(session, mail.mailbox_id, flagged)
        assert [m.subject for m in result.messages] == ["Quarterly budget review"]
        assert result.messages[0].flagged and result.total == 1
