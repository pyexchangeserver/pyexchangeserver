"""The compose panel, autosave, attachments and Send, through the endpoints the page's
script calls. No test mails a real address: remote recipients are ``@example.invalid`` and the
harness has no relay (the message is queued in ``OutboundMessage`` and goes nowhere)."""

from __future__ import annotations

import json
import tracemalloc
from email import message_from_bytes, policy
from typing import Any

import pytest
from aiohttp import FormData
from lxml import html as lxml_html
from sqlalchemy import select

from pyexchangeserver.compose import MSG_IN_REPLY_TO, MSG_REFERENCES
from pyexchangeserver.replystate import LAST_VERB_KEY
from pyexchangeserver.store import (
    Folder,
    Item,
    ItemProperty,
    OutboundMessage,
    RecipientType,
    SpecialFolder,
    add_alias,
    create_item,
    session_scope,
    user_by_address,
)
from pyexchangeserver.store.constants import PT_UNICODE
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import drafts

from ..harness import ORIGIN
from ..helpers import assert_clean_markup, assert_cross_mailbox_404
from .helpers import PNG, Mail, add_contacts, mids_in, tomorrow

CID = "0123456789abcdef0123456789abcdef"
HOSTILE_EDITOR_HTML = (
    '<p onclick="x()">Hi <img src="data:image/png;base64,AAAA"> <script>bad()</script>'
    '<a href="javascript:x()">l</a><a href="https://ok.example/">ok</a></p>'
)


async def post(harness, path, data=None, *, client=None, **headers):  # noqa: ANN001, ANN201
    client = client or harness.client
    token = await harness.csrf_token(client)
    return await client.post(
        path,
        data=data,
        headers={"Origin": ORIGIN, "X-CSRF-Token": token, **headers},
        allow_redirects=False,
    )


def form(**fields):  # noqa: ANN003, ANN201
    """What compose.js posts: lists become repeated fields."""
    pairs: list[tuple[str, str]] = []
    base = {"compose_id": CID, "from": "", "subject": "", "body": "<div>hi</div>"}
    base.update(fields)
    for key, value in base.items():
        if isinstance(value, list | tuple):
            pairs += [(key, v) for v in value]
        elif value is not None:
            pairs.append((key, str(value)))
    return pairs


def stored_draft(mail: Mail, mid: int | None = None):  # noqa: ANN201
    with session_scope(mail.harness.factory) as session:
        folder = folder_by_role(session, mail.mailbox_id, SpecialFolder.DRAFTS)
        assert folder is not None
        items = session.scalars(select(Item).where(Item.folder_id == folder.id)).all()
        found = [i for i in items if mid is None or i.mid == mid]
        assert len(found) == 1, f"{len(found)} drafts"
        item = found[0]
        return {
            "mid": item.mid,
            "cn": item.change_number,
            "subject": item.subject,
            "body": item.body,
            "type": item.native_body_type,
            "rows": sorted(
                (int(r.recipient_type), r.email_address, r.display_name) for r in item.recipients
            ),
            "props": {p.prop_key: p.value_text for p in item.properties},
            "mime": item.mime_blob,
            "attachments": [(a.attach_number, a.name, a.size) for a in item.attachments],
            "message_id": item.internet_message_id,
        }


async def test_a_blank_panel_a_to_link_and_the_form_it_posts(mail_web) -> None:
    harness, mail = mail_web
    page = await harness.client.get("/mail/compose")
    text = await page.text()
    assert page.status == 200 and 'id="compose"' in text and 'id="mail-list"' in text
    assert_clean_markup(text)
    tree = lxml_html.fromstring(text)
    panel = tree.xpath('//*[@id="compose"]')[0]
    assert len(panel.get("data-compose-id")) == 32
    assert panel.xpath('.//button[@data-compose="attach"][@type="button"]')
    assert panel.xpath('.//button[@data-compose="save"][@aria-keyshortcuts="Control+s Meta+s"]')
    assert panel.xpath('.//button[@data-compose="send"][@type="submit"]/text()') == ["Send"]
    assert panel.xpath('.//input[@role="combobox"][@aria-controls="compose-suggestions"]')
    assert panel.xpath('.//ul[@id="compose-suggestions"][@role="listbox"]')
    assert panel.get("data-mid") is None
    fragment = await (
        await harness.client.get("/mail/compose", headers={"HX-Request": "true"})
    ).text()
    assert 'id="mail-list"' not in fragment and 'id="compose"' in fragment
    chips = lxml_html.fromstring(
        await (
            await harness.client.get(
                "/mail/compose?to=Ada%20Lovelace%20%3Cada@example.net%3E&to=bob@example.net"
            )
        ).text()
    ).xpath('//*[@data-chips="to"]/span[contains(@class, "chip")]')
    assert [(c.get("data-name"), c.get("data-address")) for c in chips] == [
        ("Ada Lovelace", "ada@example.net"),
        ("", "bob@example.net"),
    ]
    assert (await harness.client.get("/mail/compose?reply=99999")).status == 404
    assert (await harness.client.get("/mail/compose?reply=abc")).status == 404


async def test_the_panel_hangs_beside_what_a_folder_replaces(mail_web) -> None:
    """Every folder, the search and a message put something else into ``<main>``, and so does the
    browser's Back. Opened by a plain link the panel stood in there."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Question")
    for query in ("", f"?reply={mid}", "?to=ann@example.net"):
        page = lxml_html.document_fromstring(
            await (await harness.client.get(f"/mail/compose{query}")).text()
        )
        assert len(page.xpath('/html/body/*[@id="compose"]')) == 1
        assert len(page.xpath('//*[@id="compose"]')) == 1
        assert page.xpath('//main[@id="main"]//*[@id="mail-list"]')


async def test_back_brings_the_page_and_no_new_panel(mail_web) -> None:
    """To the address the panel was opened at, too. It was answered with the panel alone, in the
    place of everything, and with nothing at all when the draft had been sent."""
    harness, mail = mail_web
    mid = mail.deliver(subject="Question")
    back = {"HX-Request": "true", "HX-History-Restore-Request": "true"}
    for query in ("", f"?reply={mid}", "?draft=99999"):
        answer = await harness.client.get(f"/mail/compose{query}", headers=back)
        assert answer.status == 200, query
        page = lxml_html.document_fromstring(await answer.text())
        assert page.xpath('//header[@class="topbar"]') and page.xpath('//*[@id="mail-list"]')
        assert not page.xpath('//*[@id="compose"]')
    # what stands on the page itself comes with it
    page = lxml_html.document_fromstring(
        await (await harness.client.get("/mail/scheduled", headers=back)).text()
    )
    assert page.xpath('//main[@id="main"]//*[@class="sheet"]')
    # and htmx still gets the panel alone
    alone = await harness.client.get("/mail/compose", headers={"HX-Request": "true"})
    assert (await alone.text()).startswith('<div id="compose"')


async def test_a_reply_quotes_the_cleaned_original_and_threads(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        sender="Bob Sender <bob@example.net>",
        to="alice@example.invalid, Carl <carl@example.net>",
        cc="dee@example.net",
        subject="Plan",
        html='<p>Meet at <b>noon</b></p><img src="https://track.example/p.gif">'
        '<script>alert(1)</script><p style="color:red;position:fixed">styled</p>',
        message_id="<orig@t.invalid>",
        references="<root@t.invalid>",
    )
    reply = lxml_html.fromstring(
        await (await harness.client.get(f"/mail/compose?reply={mid}")).text()
    )
    assert reply.xpath('//*[@id="compose-subject"]/@value') == ["Re: Plan"]
    assert [
        c.get("data-address")
        for c in reply.xpath('//*[@data-chips="to"]/span[contains(@class,"chip")]')
    ] == ["bob@example.net"]
    assert not reply.xpath('//*[@data-chips="cc"]/span[contains(@class,"chip")]')
    assert reply.xpath('//input[@name="in_reply_to"]/@value') == ["<orig@t.invalid>"]
    assert reply.xpath('//input[@name="references"]/@value') == [
        "<root@t.invalid> <orig@t.invalid>"
    ]
    initial = reply.xpath('//textarea[@id="compose-initial"]')[0].text
    assert "wrote:" in initial and "Bob Sender" in initial and "Meet at" in initial
    assert "<img" not in initial and "script" not in initial and "track.example" not in initial
    assert "position" not in initial, "the quoted/edited policy drops what the display policy drops"
    assert reply.xpath('//*[@id="compose"]/@data-source') == [f"102:{mid}"]
    all_ = lxml_html.fromstring(
        await (await harness.client.get(f"/mail/compose?replyall={mid}")).text()
    )
    assert sorted(
        c.get("data-address")
        for c in all_.xpath('//*[@data-chips="cc"]/span[contains(@class,"chip")]')
    ) == [
        "carl@example.net",
        "dee@example.net",
    ], "Reply All: the others, never yourself"
    assert all_.xpath('//*[@id="compose"]/@data-source') == [f"103:{mid}"]
    forward = lxml_html.fromstring(
        await (await harness.client.get(f"/mail/compose?forward={mid}")).text()
    )
    assert forward.xpath('//*[@id="compose-subject"]/@value') == ["Fwd: Plan"]
    assert not forward.xpath('//*[@data-chips="to"]/span[contains(@class,"chip")]')
    assert "Begin forwarded message" in forward.xpath('//textarea[@id="compose-initial"]')[0].text
    assert forward.xpath('//*[@id="compose"]/@data-source') == [f"104:{mid}"]


async def test_the_signature_and_include_original_preferences_shape_a_reply(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="Q", text="Original words.\n")
    from pyexchangeserver.web.apps.mail import model

    with session_scope(harness.factory) as session:
        user = user_by_address(session, "alice@example.invalid")
        assert user is not None
        from pyexchangeserver.web.core.prefs import set_pref

        set_pref(session, user.id, model.PREF_SIGNATURE_ON, "1")
        set_pref(session, user.id, model.PREF_SIGNATURE, "Alice <3\nSent from the web")
        set_pref(session, user.id, model.PREF_INCLUDE_ORIGINAL, "0")
    initial = (
        lxml_html.fromstring(await (await harness.client.get(f"/mail/compose?reply={mid}")).text())
        .xpath('//textarea[@id="compose-initial"]')[0]
        .text
    )
    assert "Sent from the web" in initial and "Alice &lt;3" in initial
    assert "Original words" not in initial and "wrote:" not in initial
    fwd = (
        lxml_html.fromstring(
            await (await harness.client.get(f"/mail/compose?forward={mid}")).text()
        )
        .xpath('//textarea[@id="compose-initial"]')[0]
        .text
    )
    assert "Original words" in fwd, "a forward always carries the original"


async def test_from_offers_the_primary_address_and_every_alias(mail_web) -> None:
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        user = user_by_address(session, "alice@example.invalid")
        assert user is not None
        add_alias(session, user, "sales@example.invalid")
    mid = mail.deliver(to="sales@example.invalid", subject="To the alias")
    tree = lxml_html.fromstring(await (await harness.client.get("/mail/compose")).text())
    options = tree.xpath('//select[@id="compose-from"]/option/@value')
    assert options == ["alice@example.invalid", "sales@example.invalid"]
    reply = lxml_html.fromstring(
        await (await harness.client.get(f"/mail/compose?reply={mid}")).text()
    )
    assert reply.xpath('//select[@id="compose-from"]/option[@selected]/@value') == [
        "sales@example.invalid"
    ]
    # the collapsed fields' summary names the address the reply goes out from, not the primary
    # (it named the primary while the menu held the alias: a user changed it to the wrong one)
    summary = " ".join(reply.xpath('//button[contains(@class, "compose-more")]//text()'))
    assert "sales@example.invalid" in summary and "alice@example.invalid" not in summary
    blank = " ".join(tree.xpath('//button[contains(@class, "compose-more")]//text()'))
    assert "alice@example.invalid" in blank


async def answer_of(harness, verb: str, mid: int) -> tuple[str, list[str], list[str]]:  # noqa: ANN001
    """What the panel for the answer says: the sender, To and Cc."""
    page = await (await harness.client.get(f"/mail/compose?{verb}={mid}")).text()
    tree = lxml_html.fromstring(page)
    (sender,) = tree.xpath('//select[@id="compose-from"]/option[@selected]/@value')
    chips = '//*[@data-chips="{}"]/span[contains(@class,"chip")]/@data-address'
    return sender, tree.xpath(chips.format("to")), tree.xpath(chips.format("cc"))


ANN, BEN, ALICE = "ann@example.net", "ben@example.net", "alice@example.invalid"
CLUB, SALES = "club@example.invalid", "sales@example.invalid"  # (two more addresses of hers)


@pytest.mark.parametrize("where", ["sent", "inbox", "a folder"])
@pytest.mark.parametrize("sender", [ALICE, CLUB, "Alice at the club <CLUB@Example.invalid>"])
async def test_ones_own_mail_is_answered_to_the_people_it_went_to(mail_web, sender, where) -> None:
    """From the address it went from, wherever it lies: archived, filed with the conversation, or
    a copy one sent oneself. It was told by its folder, and its sender looked for in To and Cc."""
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        add_alias(session, user, SALES)
        add_alias(session, user, CLUB)
    fid = mail.new_folder("Club") if where == "a folder" else mail.fid(SpecialFolder(where))
    mid = mail.deliver(sender=sender, to=f"{ANN}, {SALES}", cc=BEN, fid=fid)
    own = CLUB if "club" in sender.lower() else ALICE
    assert await answer_of(harness, "reply", mid) == (own, [ANN], [])
    assert await answer_of(harness, "replyall", mid) == (own, [ANN], [BEN])
    assert await answer_of(harness, "forward", mid) == (own, [], [])


async def test_whose_mail_it_is_when_the_sender_does_not_say_so(mail_web) -> None:
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        user = user_by_address(session, ALICE)
        assert user is not None
        add_alias(session, user, CLUB)
    # a note to oneself stays one
    note = mail.deliver(sender=ALICE, to=ALICE)
    assert await answer_of(harness, "reply", note) == (ALICE, [ALICE], [])
    assert await answer_of(harness, "replyall", note) == (ALICE, [ALICE], [])
    # one's own post to a list that asks for the answers itself
    post_ = {"to": "walks@lists.example", "extra_headers": {"Reply-To": "walks@lists.example"}}
    listed = mail.deliver(sender=CLUB, **post_)
    assert await answer_of(harness, "reply", listed) == (CLUB, ["walks@lists.example"], [])
    # the form of a web page writes in the owner's name; who filled it in is in Reply-To
    form_ = {"to": f"{CLUB}, {BEN}", "extra_headers": {"Reply-To": f"Ann <{ANN}>"}}
    filled = mail.deliver(sender=ALICE, **form_)
    assert await answer_of(harness, "reply", filled) == (CLUB, [ANN], [])
    assert await answer_of(harness, "replyall", filled) == (CLUB, [ANN], [BEN])
    # (who may have a copy of it)
    copied = {"to": CLUB, "cc": ANN, "extra_headers": {"Reply-To": f"Ann <{ANN}>"}}
    asked = mail.deliver(sender=CLUB, **copied)
    assert await answer_of(harness, "reply", asked) == (CLUB, [ANN], [])
    assert await answer_of(harness, "replyall", asked) == (CLUB, [ANN], [])
    # what lies in Sent went from here, whatever it says
    sent = mail.deliver(sender=ALICE, role=SpecialFolder.SENT, **form_)
    assert await answer_of(harness, "reply", sent) == (ALICE, [BEN], [])
    # and somebody else's mail is answered to them, from the address it came to
    theirs = mail.deliver(sender=ANN, to=f"{BEN}, {CLUB}")
    assert await answer_of(harness, "replyall", theirs) == (CLUB, [ANN], [BEN])


async def test_the_first_save_makes_the_draft_and_later_saves_update_it(mail_web) -> None:
    harness, mail = mail_web
    first = await post(
        harness,
        "/mail/compose/save",
        form(
            to=["Ada <ada@example.net>"],
            cc=["cy@example.net"],
            bcc=["blind@example.net"],
            subject="Plan",
            body="<p>Hello <b>there</b></p>",
        ),
    )
    saved = await first.json()
    assert first.status == 200 and saved["ok"] and saved["mid"] and saved["cn"]
    draft = stored_draft(mail)
    assert draft["subject"] == "Plan" and draft["type"] == 2
    assert draft["body"].rstrip() == "<html><body><p>Hello <b>there</b></p></body></html>"
    assert draft["rows"] == [
        (int(RecipientType.ORIG), "alice@example.invalid", ""),
        (int(RecipientType.TO), "ada@example.net", "Ada"),
        (int(RecipientType.CC), "cy@example.net", ""),
        (int(RecipientType.BCC), "blind@example.net", ""),
    ]
    assert draft["message_id"] == f"<web.{CID}@example.invalid>"
    assert b"blind@example.net" not in draft["mime"], "a stored draft keeps Bcc as rows only"
    unchanged = await post(
        harness,
        "/mail/compose/save",
        form(
            mid=saved["mid"],
            cn=saved["cn"],
            to=["Ada <ada@example.net>"],
            cc=["cy@example.net"],
            bcc=["blind@example.net"],
            subject="Plan",
            body="<p>Hello <b>there</b></p>",
        ),
    )
    assert (await unchanged.json())["cn"] == saved["cn"], "nothing changed: no write, no new cn"
    edited = await post(
        harness,
        "/mail/compose/save",
        form(
            mid=saved["mid"],
            cn=saved["cn"],
            to=["ada@example.net"],
            subject="Plan B",
            body="<p>Changed</p>",
        ),
    )
    again = await edited.json()
    assert again["cn"] > saved["cn"]
    draft = stored_draft(mail)
    assert draft["subject"] == "Plan B" and "Changed" in draft["body"]
    assert [r for r in draft["rows"] if r[0] in (2, 3)] == []
    assert b"Plan B" in draft["mime"] and b"Changed" in draft["mime"], "the MIME is kept current"


async def test_a_draft_changed_elsewhere_is_a_conflict_until_forced(mail_web) -> None:
    harness, mail = mail_web
    saved = await (
        await post(harness, "/mail/compose/save", form(to=["a@example.net"], subject="One"))
    ).json()
    from pyexchangeserver.store import touch_item

    with session_scope(harness.factory) as session:
        touch_item(session, mail.item(session, saved["mid"]))
    stale = await post(
        harness,
        "/mail/compose/save",
        form(mid=saved["mid"], cn=saved["cn"], to=["a@example.net"], subject="Two"),
    )
    body = await stale.json()
    assert stale.status == 409 and body["conflict"] and body["cn"] > saved["cn"]
    assert stored_draft(mail)["subject"] == "One"
    forced = await post(
        harness,
        "/mail/compose/save",
        form(mid=saved["mid"], cn=body["cn"], force="1", to=["a@example.net"], subject="Two"),
    )
    assert forced.status == 200 and stored_draft(mail)["subject"] == "Two"


PAGE = "a" * 32
OTHER_PAGE = "b" * 32


def _written_elsewhere(mail: Mail, mid: int, body: str = "<p>Written on the phone</p>") -> int:
    """Another device edits the draft; the change number it has then."""
    from pyexchangeserver.store import touch_item

    with session_scope(mail.harness.factory) as session:
        item = mail.item(session, mid)
        item.body = body
        touch_item(session, item)
        return item.change_number


async def _begun(harness, page: str = PAGE, cid: str = CID) -> tuple[int, int]:  # noqa: ANN001
    """The first request of a page: ``(mid, cn)`` of the draft it makes."""
    first = form(compose_id=cid, page=page, step=1, to=["far@example.invalid"], body="<p>One</p>")
    answer = await (await post(harness, "/mail/compose/save", first)).json()
    return answer["mid"], answer["cn"]


async def test_a_page_whose_answer_was_lost_is_not_told_of_another_device(mail_web) -> None:
    """The server had made the save, and the answer never reached the page. Its next request came
    with the old change number, and the page asked about a change on another device. It was its own,
    and the "Reload" it offered threw away what had been typed since."""
    harness, mail = mail_web
    mid, known = await _begun(harness)
    mine = {"mid": mid, "cn": known, "page": PAGE, "to": ["far@example.invalid"]}
    for step, text in ((2, "Two"), (3, "Three")):
        answer = await post(
            harness, "/mail/compose/save", form(step=step, body=f"<p>{text}</p>", **mine)
        )
        assert answer.status == 200, (step, await answer.text())
    assert "Three" in stored_draft(mail)["body"]
    parts = {"mid": mid, "cn": known, "page": PAGE, "step": 4, "file_name": "a.txt"}
    fields = [_field_part(name, value) for name, value in parts.items()]
    up = await _multipart(harness, [*fields, _file_part(b"hello")])
    assert up.status == 200, await up.text()
    off = {"mid": mid, "cn": known, "page": PAGE, "step": 5, "number": 0}
    assert (await post(harness, "/mail/compose/attach/remove", off)).status == 200
    assert stored_draft(mail)["attachments"] == []
    sent = await post(harness, "/mail/compose/send", form(step=6, body="<p>Six</p>", **mine))
    assert sent.status == 200 and (await sent.json())["sent"]
    (copy,) = mids_in(mail, SpecialFolder.SENT)
    with session_scope(harness.factory) as session:
        assert "Six" in mail.item(session, copy).body


async def test_what_somebody_else_wrote_stays_a_conflict_for_a_page_that_counts(mail_web) -> None:
    harness, mail = mail_web
    mid, known = await _begun(harness)
    mine = {"mid": mid, "page": PAGE, "to": ["far@example.invalid"], "body": "<p>Mine</p>"}
    theirs = _written_elsewhere(mail, mid)
    # the number the page knows, the one of its own lost write (there is none), and none at all
    for step, cn in ((2, known), (3, known), (4, None)):
        refused = await post(harness, "/mail/compose/save", form(step=step, cn=cn, **mine))
        assert refused.status == 409 and (await refused.json())["cn"] == theirs
    assert "phone" in stored_draft(mail)["body"]
    # a page that does not even know that there is a draft is told which one it is
    unnamed = {name: value for name, value in mine.items() if name != "mid"}
    when = tomorrow()
    for path in ("/mail/compose/save", "/mail/compose/send", "/mail/compose/schedule"):
        late = await post(harness, path, form(step=5, cn=known, when=when, **mine))
        assert (late.status, await late.json()) == (409, {"conflict": True, "cn": theirs}), path
        late = await post(harness, path, form(step=5, when=when, **unnamed))
        assert late.status == 409, path
        assert await late.json() == {"conflict": True, "cn": theirs, "mid": mid}, path
    assert not mids_in(mail, SpecialFolder.SENT)
    # chosen by the user, the page's text goes over it; then its own writes are its own again
    kept = await post(harness, "/mail/compose/save", form(step=6, cn=known, force="1", **mine))
    assert kept.status == 200 and "Mine" in stored_draft(mail)["body"]
    again = await post(
        harness, "/mail/compose/save", form(step=7, cn=known, **{**mine, "body": "<p>More</p>"})
    )
    assert again.status == 200 and "More" in stored_draft(mail)["body"]


async def test_a_second_window_on_the_draft_is_somebody_else(mail_web) -> None:
    """Both windows have the draft's own compose id."""
    harness, mail = mail_web
    mid, known = await _begun(harness)
    theirs = form(
        page=OTHER_PAGE, step=1, mid=mid, cn=known, to=["far@example.invalid"], body="<p>Theirs</p>"
    )
    assert (await post(harness, "/mail/compose/save", theirs)).status == 200
    mine = form(
        page=PAGE, step=2, mid=mid, cn=known, to=["far@example.invalid"], body="<p>Mine</p>"
    )
    assert (await post(harness, "/mail/compose/save", mine)).status == 409
    assert "Theirs" in stored_draft(mail)["body"]


async def test_a_request_that_comes_late_changes_nothing(mail_web) -> None:
    """A request a later one of the same page has overtaken, or one the browser sent twice."""
    harness, mail = mail_web
    mid, known = await _begun(harness)
    to = ["far@example.invalid"]
    now = form(page=PAGE, step=6, mid=mid, cn=known, to=to, body="<p>Now</p>")
    current = (await (await post(harness, "/mail/compose/save", now)).json())["cn"]
    for step in (1, 5, 6):
        for draft in ({}, {"mid": mid, "cn": known}):
            old = form(page=PAGE, step=step, to=to, body="<p>Old</p>", **draft)
            answer = await post(harness, "/mail/compose/save", old)
            assert answer.status == 200
            assert await answer.json() == {
                "ok": True, "mid": mid, "cn": current, "attachments": []
            }  # fmt: skip
    old = form(page=PAGE, step=5, mid=mid, cn=known, to=to, body="<p>Old</p>")
    unsent = await post(harness, "/mail/compose/send", old)
    assert unsent.status == 422 and (await unsent.json())["cn"] == current
    unheld = await post(harness, "/mail/compose/schedule", [*old, ("when", tomorrow())])
    assert unheld.status == 422 and (await unheld.json())["cn"] == current
    assert "Now" in stored_draft(mail)["body"] and not mids_in(mail, SpecialFolder.SENT)

    def upload(step: int, name: str) -> list[bytes]:
        fields = {"page": PAGE, "step": step, "mid": mid, "cn": known, "file_name": name}
        return [*(_field_part(k, v) for k, v in fields.items()), _file_part(b"hello")]

    late = await _multipart(harness, upload(5, "late.txt"))
    assert late.status == 422 and (await late.json())["attachments"] == []
    for _ in range(2):
        twice = await _multipart(harness, upload(7, "once.txt"))
        assert [a["name"] for a in (await twice.json())["attachments"]] == ["once.txt"]
    off = {"page": PAGE, "step": 7, "mid": mid, "number": 0, "cn": known}
    kept = await post(harness, "/mail/compose/attach/remove", off)
    assert [a["name"] for a in (await kept.json())["attachments"]] == ["once.txt"]
    assert [a[1] for a in stored_draft(mail)["attachments"]] == ["once.txt"]


async def test_a_save_beside_an_upload_does_not_overtake_it(mail_web) -> None:
    """The save says which upload is still under way. One that the page does not wait for any more
    comes too late, and so does one that a later file has overtaken."""
    harness, mail = mail_web
    mid, known = await _begun(harness)

    async def save(step: int, text: str, **more: Any) -> dict[str, Any]:
        fields = form(page=PAGE, step=step, mid=mid, cn=known, body=f"<p>{text}</p>", **more)
        answer = await post(harness, "/mail/compose/save", fields)
        assert answer.status == 200, await answer.text()
        return await answer.json()

    async def upload(step: int, name: str) -> tuple[int, list[str]]:
        fields = {"page": PAGE, "step": step, "mid": mid, "cn": known, "file_name": name}
        parts = [_field_part(k, v) for k, v in fields.items()]
        answer = await _multipart(harness, [*parts, _file_part(b"hello")])
        return answer.status, [a["name"] for a in (await answer.json())["attachments"]]

    await save(3, "Three", upload=2)
    await save(5, "Five", upload=2)
    await save(4, "Four", upload=2)
    assert await upload(2, "two.txt") == (200, ["two.txt"])
    await save(4, "Four, late", upload=2)
    assert "Five" in stored_draft(mail)["body"]
    await save(6, "Six", upload=2)  # (it was posted before the page had the answer)
    assert await upload(2, "two.txt") == (200, ["two.txt"]), "the browser sent it twice"
    await save(8, "Eight", upload=7)
    await save(9, "Nine")  # (nothing of it had moved for a minute)
    assert await upload(7, "seven.txt") == (422, ["two.txt"])
    await save(12, "Twelve", upload=10)
    assert await upload(11, "eleven.txt") == (422, ["two.txt"])
    assert await upload(13, "thirteen.txt") == (200, ["two.txt", "thirteen.txt"])
    assert await upload(10, "ten.txt") == (422, ["two.txt", "thirteen.txt"])
    assert "Twelve" in stored_draft(mail)["body"]
    # what somebody else wrote is no more expected by the upload than by the save
    _written_elsewhere(mail, mid)
    answer = await post(
        harness, "/mail/compose/save", form(page=PAGE, step=15, mid=mid, cn=known, upload=14)
    )
    assert answer.status == 409
    fields = {"page": PAGE, "step": 14, "mid": mid, "cn": known, "file_name": "fourteen.txt"}
    parts = [_field_part(k, v) for k, v in fields.items()]
    assert (await _multipart(harness, [*parts, _file_part(b"hello")])).status == 409


async def test_a_late_answer_does_not_hand_on_what_somebody_else_wrote(mail_web) -> None:
    """With the change number of the phone's text the page would write over it unasked."""
    harness, mail = mail_web
    mid, _known = await _begun(harness)
    _written_elsewhere(mail, mid)
    late = await post(
        harness, "/mail/compose/save", form(page=PAGE, step=1, to=["far@example.invalid"])
    )
    assert late.status == 409


async def test_a_save_that_comes_after_dont_save_does_not_bring_the_draft_back(mail_web) -> None:
    harness, mail = mail_web
    mid, known = await _begun(harness)
    away = {"page": PAGE, "step": 3, "mid": mid, "cn": known}
    assert (await post(harness, "/mail/compose/discard", away)).status == 204
    late = await post(
        harness, "/mail/compose/save", form(page=PAGE, step=2, to=["far@example.invalid"])
    )
    assert late.status == 410 and not mids_in(mail, SpecialFolder.DRAFTS)


async def test_the_requests_of_one_page_wait_for_each_other(mail_web, monkeypatch) -> None:
    """A page that is left saves its text beside the Send that is still under way."""
    import asyncio
    import threading

    harness, mail = mail_web
    mid, known = await _begun(harness)
    committing, go = threading.Event(), threading.Event()
    original = drafts.commit_web_send

    def slow(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        committing.set()
        assert go.wait(20)
        return original(*args, **kwargs)

    monkeypatch.setattr(drafts, "commit_web_send", slow)
    mine = {"page": PAGE, "mid": mid, "cn": known, "to": ["far@example.invalid"]}
    send = asyncio.ensure_future(
        post(harness, "/mail/compose/send", form(step=2, body="<p>Go</p>", **mine))
    )
    assert await asyncio.to_thread(committing.wait, 20)
    save = asyncio.ensure_future(
        post(harness, "/mail/compose/save", form(step=3, body="<p>Go, and more</p>", **mine))
    )
    await asyncio.sleep(0.3)
    assert not save.done()
    go.set()
    assert (await (await send).json())["sent"]
    assert (await (await save).json()).get("sent") is True
    assert not mids_in(mail, SpecialFolder.DRAFTS)
    assert len(mids_in(mail, SpecialFolder.SENT)) == 1


async def test_what_a_page_wrote_is_remembered_for_so_many_pages(mail_web, monkeypatch) -> None:
    """A page that is forgotten is judged by its change number alone, as after a restart."""
    from pyexchangeserver.web.apps.mail import compose_routes

    harness, _mail = mail_web
    monkeypatch.setattr(compose_routes, "MAX_PAGES", 2)
    mid, known = await _begun(harness)
    mine = {"mid": mid, "cn": known, "page": PAGE}
    assert (
        await post(harness, "/mail/compose/save", form(step=2, subject="2", **mine))
    ).status == 200
    for page in ("c" * 32, "d" * 32):
        fields = form(page=page, step=1, compose_id=page)
        assert (await post(harness, "/mail/compose/save", fields)).status == 200
    assert (
        await post(harness, "/mail/compose/save", form(step=3, subject="3", **mine))
    ).status == 409


async def test_a_send_refused_after_its_save_says_what_the_draft_is_now(mail_web) -> None:
    """Else the page's next Send came with the old change number, and it was told that the draft
    was changed on another device."""
    harness, mail = mail_web
    many = [f"Very long name {n} {'x' * 150} <a{n}@example.invalid>" for n in range(190)]
    mid = mail.deliver(subject="With a file", attachments=[("a.txt", "text/plain", b"AAA")])
    fields = {"cc": many, "to": ["far@example.invalid"], "forward": mid, "forward_keep": "0"}
    when = tomorrow()
    for path, compose_id in (("send", "3" * 32), ("schedule", "4" * 32)):
        refused = await post(
            harness, f"/mail/compose/{path}", form(compose_id=compose_id, when=when, **fields)
        )
        answer = await refused.json()
        assert refused.status == 422 and "headers are too long" in answer["error"]
        draft = stored_draft(mail, answer["mid"])
        assert answer["cn"] == draft["cn"]
        assert [a["name"] for a in answer["attachments"]] == ["a.txt"]
        again = form(
            compose_id=compose_id,
            when=when,
            mid=answer["mid"],
            cn=answer["cn"],
            to=["far@example.invalid"],
        )
        assert (await post(harness, f"/mail/compose/{path}", again)).status == 200


async def test_a_draft_deleted_elsewhere_is_gone_and_a_bad_page_is_refused(mail_web) -> None:
    harness, mail = mail_web
    saved = await (await post(harness, "/mail/compose/save", form(to=["a@example.net"]))).json()
    assert (
        await post(
            harness, "/mail/actions/trash", {"mids": str(saved["mid"])}, **{"HX-Request": "true"}
        )
    ).status == 204
    gone = await post(
        harness, "/mail/compose/save", form(mid=saved["mid"], cn=saved["cn"], subject="x")
    )
    assert gone.status == 410 and (await gone.json())["gone"]
    assert (await post(harness, "/mail/compose/save", form(compose_id="not hex"))).status == 422


async def test_send_files_the_copy_delivers_locally_queues_the_rest_and_consumes_the_draft(
    mail_web,
) -> None:
    harness, mail = mail_web
    other = harness.add_user("bob@example.invalid")
    response = await post(
        harness,
        "/mail/compose/send",
        form(
            to=["bob@example.invalid", "far@example.invalid"],
            bcc=["blind@example.invalid"],
            subject="Hello Bob",
            body="<p>Hi <i>Bob</i></p>",
        ),
    )
    assert response.status == 200 and (await response.json())["sent"]
    assert not mids_in(mail, SpecialFolder.DRAFTS), "sending consumes the draft"
    (sent_mid,) = mids_in(mail, SpecialFolder.SENT)
    with session_scope(harness.factory) as session:
        copy = mail.item(session, sent_mid)
        assert (
            copy.subject == "Hello Bob"
            and copy.internet_message_id == f"<web.{CID}@example.invalid>"
        )
        kinds = sorted((int(r.recipient_type), r.email_address) for r in copy.recipients)
        assert (int(RecipientType.BCC), "blind@example.invalid") in kinds
        assert b"multipart/alternative" in copy.mime_blob and b"Hi Bob" in copy.mime_blob
        assert b"blind@example.invalid" not in copy.mime_blob, "no Bcc header on the wire message"
        queued = session.scalars(select(OutboundMessage)).all()
        assert len(queued) == 1
        assert sorted(json.loads(queued[0].envelope_to)) == [
            "blind@example.invalid",
            "far@example.invalid",
        ]
        assert queued[0].envelope_from == "alice@example.invalid"
        bob = user_by_address(session, "bob@example.invalid")
        assert bob is not None and bob.mailbox is not None
        inbox = folder_by_role(session, bob.mailbox.id, SpecialFolder.INBOX)
        assert inbox is not None
        delivered = session.scalars(select(Item).where(Item.folder_id == inbox.id)).all()
        assert [i.subject for i in delivered] == ["Hello Bob"]
        assert other.mailbox_id == bob.mailbox.id


async def test_send_is_idempotent_and_a_late_save_does_not_recreate_the_draft(mail_web) -> None:
    harness, mail = mail_web
    fields = form(to=["far@example.invalid"], subject="Once", body="<p>Once</p>")
    first = await (await post(harness, "/mail/compose/send", fields)).json()
    second = await (await post(harness, "/mail/compose/send", fields)).json()
    assert first["sent"] and second["sent"]
    assert len(mids_in(mail, SpecialFolder.SENT)) == 1
    with session_scope(harness.factory) as session:
        assert len(session.scalars(select(OutboundMessage)).all()) == 1
    late = await post(
        harness, "/mail/compose/save", form(to=["far@example.invalid"], subject="Once (late)")
    )
    assert (await late.json()).get("sent") is True
    assert not mids_in(mail, SpecialFolder.DRAFTS), "the late autosave created nothing"


async def test_send_checks_recipients_addresses_and_the_draft_it_belongs_to(mail_web) -> None:
    harness, mail = mail_web
    none = await post(harness, "/mail/compose/send", form(subject="Nobody"))
    assert none.status == 422 and "recipient" in (await none.json())["error"]
    bad = await post(harness, "/mail/compose/send", form(to=["not an address"], subject="Bad"))
    assert bad.status == 422
    assert (await bad.json())["error"] == "“not an address” is not an e-mail address."
    assert not mids_in(mail, SpecialFolder.SENT)
    saved = await (await post(harness, "/mail/compose/save", form(to=["a@example.invalid"]))).json()
    from pyexchangeserver.store import touch_item

    with session_scope(harness.factory) as session:
        touch_item(session, mail.item(session, saved["mid"]))
    stale = await post(
        harness,
        "/mail/compose/send",
        form(mid=saved["mid"], cn=saved["cn"], to=["a@example.invalid"]),
    )
    assert stale.status == 409 and not mids_in(mail, SpecialFolder.SENT), (
        "a stale Send sends nothing"
    )


async def test_a_from_the_user_may_not_use_is_rewritten_and_an_alias_is_kept(mail_web) -> None:
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        user = user_by_address(session, "alice@example.invalid")
        assert user is not None
        add_alias(session, user, "sales@example.invalid")
    await post(
        harness,
        "/mail/compose/send",
        form(**{"from": "sales@example.invalid"}, to=["x@example.invalid"], subject="As alias"),
    )
    forged = "f" * 32
    await post(
        harness,
        "/mail/compose/send",
        form(
            compose_id=forged,
            **{"from": "ceo@bank.example"},
            to=["x@example.invalid"],
            subject="Forged",
        ),
    )
    with session_scope(harness.factory) as session:
        rows = {
            i.subject: bytes(i.mime_blob or b"")
            for i in session.scalars(
                select(Item)
                .join(Folder, Folder.id == Item.folder_id)
                .where(Folder.special_role == "sent")
            )
        }
    assert b"From: sales@example.invalid" in rows["As alias"]
    assert b"ceo@bank.example" not in rows["Forged"] and b"alice@example.invalid" in rows["Forged"]


async def test_a_reply_marks_the_original_replied_and_threads_the_sent_copy(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        sender="Bob <bob@example.invalid>", subject="Question", message_id="<q@t.invalid>"
    )
    fields = form(
        to=["bob@example.invalid"],
        subject="Re: Question",
        in_reply_to="<q@t.invalid>",
        references="<q@t.invalid>",
        source=f"102:{mid}",
    )
    await post(harness, "/mail/compose/save", fields)
    draft = stored_draft(mail)
    assert (
        draft["props"][MSG_REFERENCES] == "<q@t.invalid>"
        and draft["props"][MSG_IN_REPLY_TO] == "<q@t.invalid>"
    )
    assert b"In-Reply-To: <q@t.invalid>" in draft["mime"]
    sent = await post(
        harness,
        "/mail/compose/send",
        form(
            mid=draft["mid"],
            cn=draft["cn"],
            to=["bob@example.invalid"],
            subject="Re: Question",
            in_reply_to="<q@t.invalid>",
            references="<q@t.invalid>",
            source=f"102:{mid}",
        ),
    )
    assert (await sent.json())["sent"]
    with session_scope(harness.factory) as session:
        original = mail.item(session, mid)
        assert (
            next(p.value_text for p in original.properties if p.prop_key == LAST_VERB_KEY) == "102"
        )
        (copy,) = session.scalars(
            select(Item)
            .join(Folder, Folder.id == Item.folder_id)
            .where(Folder.special_role == "sent")
        ).all()
        assert copy.conversation_id == original.conversation_id and copy.conversation_id is not None
    listed = await (
        await harness.client.get(f"/mail/folder/{mail.fid(SpecialFolder.INBOX)}")
    ).text()
    row = lxml_html.fromstring(listed).xpath(f'//a[@data-mid="{mid}"]')[0]
    assert row.xpath('.//use[contains(@href, "#reply")]'), "the list shows the replied arrow"


async def _upload(
    harness, mid, cn, name, data, content_type="application/octet-stream", *, cap_headers=None
):  # noqa: ANN001, ANN201
    token = await harness.csrf_token(harness.client)
    body = FormData()
    body.add_field("compose_id", CID)
    body.add_field("mid", str(mid))
    if cn is not None:
        body.add_field("cn", str(cn))
    body.add_field("file", data, filename=name, content_type=content_type)
    return await harness.client.post(
        "/mail/compose/attach", data=body, headers={"Origin": ORIGIN, "X-CSRF-Token": token}
    )


async def test_attachments_upload_remove_and_travel_with_the_sent_mail(mail_web) -> None:
    harness, mail = mail_web
    saved = await (
        await post(harness, "/mail/compose/save", form(to=["far@example.invalid"], subject="Files"))
    ).json()
    up = await _upload(harness, saved["mid"], saved["cn"], "pic.png", PNG, "image/png")
    done = await up.json()
    assert (
        up.status == 200
        and done["attachments"][0]["name"] == "pic.png"
        and done["cn"] > saved["cn"]
    )
    up2 = await _upload(harness, saved["mid"], done["cn"], "notes.txt", b"hello", "text/plain")
    both = await up2.json()
    assert [a["name"] for a in both["attachments"]] == ["pic.png", "notes.txt"]
    assert drafts._file_name("../../etc/pass\\wd") == "wd"  # noqa: SLF001
    assert drafts._file_name("a\r\nBcc: x@y.z.txt") == "a Bcc: x@y.z.txt"  # noqa: SLF001
    assert drafts._file_name("   ") == "attachment"  # noqa: SLF001
    draft = stored_draft(mail)
    assert len(draft["attachments"]) == 2 and b"pic.png" in draft["mime"], (
        "refresh_mime carries them"
    )
    removed = await post(
        harness, "/mail/compose/attach/remove", {"mid": saved["mid"], "number": 1, "cn": both["cn"]}
    )
    assert removed.status == 200 and len((await removed.json())["attachments"]) == 1
    stale = await post(
        harness,
        "/mail/compose/attach/remove",
        {"mid": saved["mid"], "number": 0, "cn": saved["cn"]},
    )
    assert stale.status == 409
    mine = await _upload(
        harness, saved["mid"], (await removed.json())["cn"], "weird.bin", b"x", "not a type"
    )
    assert (await mine.json())["attachments"][-1]["type"] in (
        "application/octet-stream",
        "application/x-msdownload",
    )
    sent = await post(
        harness,
        "/mail/compose/send",
        form(
            mid=saved["mid"],
            cn=(await mine.json())["cn"],
            to=["far@example.invalid"],
            subject="Files",
        ),
    )
    assert (await sent.json())["sent"]
    with session_scope(harness.factory) as session:
        (copy,) = session.scalars(
            select(Item)
            .join(Folder, Folder.id == Item.folder_id)
            .where(Folder.special_role == "sent")
        ).all()
        assert sorted(a.name for a in copy.attachments) == sorted(["pic.png", "weird.bin"])


async def test_an_upload_over_the_cap_is_refused_and_memory_stays_bounded(make_web) -> None:
    from ..harness import dev_config

    harness = await make_web(config=dev_config(web_max_body_bytes=6 * 1024 * 1024))
    mail = Mail(harness)
    saved = await (await post(harness, "/mail/compose/save", form(to=["a@example.invalid"]))).json()
    big = await _upload(harness, saved["mid"], saved["cn"], "huge.bin", b"\0" * (7 * 1024 * 1024))
    assert big.status == 413 and not stored_draft(mail)["attachments"]
    size = 5 * 1024 * 1024
    tracemalloc.start()
    ok = await _upload(harness, saved["mid"], saved["cn"], "max.bin", b"\1" * size)
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert ok.status == 200
    # The test process holds the client's copies too (the form, the request body): a generous
    # bound for the whole round trip; the server's own cost is measured on its own below.
    assert peak < 16 * size, f"peak {peak / size:.1f}x the file"
    total = await _upload(
        harness, saved["mid"], (await ok.json())["cn"], "more.bin", b"\2" * (2 * 1024 * 1024)
    )
    assert total.status == 413, "the total of a message's attachments is capped"


async def test_adding_the_largest_file_costs_a_bounded_multiple_of_its_size(make_web) -> None:
    """The draft's MIME is composed again from the rows (``compose.refresh_mime``: base64 and the
    serialised message, as for EWS CreateAttachment), so the server's peak is a multiple of the
    file: measured here at 8 MiB (the cap is 35 MiB a message), it must stay under 9 times."""
    harness = await make_web()
    mail = Mail(harness)
    saved = await (await post(harness, "/mail/compose/save", form(to=["a@example.invalid"]))).json()
    size = 8 * 1024 * 1024
    content = b"\3" * size
    tracemalloc.start()
    with session_scope(harness.factory) as session:
        outcome = drafts.add_file(
            session,
            mail.mailbox_id,
            saved["mid"],
            name="max.bin",
            content_type="application/octet-stream",
            content=content,
            change_number=None,
            cap=drafts.MAX_ATTACHMENTS_BYTES,
        )
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert outcome.status == "ok"
    assert peak < 9 * size, f"peak {peak / size:.1f}x the file"


async def test_a_forward_takes_the_originals_files_along_on_its_first_save(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        subject="With files",
        attachments=[("a.txt", "text/plain", b"AAA"), ("b.txt", "text/plain", b"BBB")],
        text="see",
    )
    panel = lxml_html.fromstring(
        await (await harness.client.get(f"/mail/compose?forward={mid}")).text()
    )
    numbers = panel.xpath("//li[@data-forward-number]/@data-forward-number")
    assert numbers == ["0", "1"] and panel.xpath('//*[@id="compose"]/@data-forward-from') == [
        str(mid)
    ]
    saved = await post(
        harness,
        "/mail/compose/save",
        form(
            to=["a@example.invalid"],
            subject="Fwd: With files",
            forward=mid,
            forward_keep="1",
            source=f"104:{mid}",
        ),
    )
    result = await saved.json()
    assert [a["name"] for a in result["attachments"]] == ["b.txt"]
    assert [a[1] for a in stored_draft(mail)["attachments"]] == ["b.txt"]


async def test_pasted_images_and_markup_the_editor_must_not_hold_are_cleaned(mail_web) -> None:
    harness, mail = mail_web
    saved = await post(
        harness,
        "/mail/compose/save",
        form(
            to=["a@example.invalid"],
            body=HOSTILE_EDITOR_HTML,
        ),
    )
    assert saved.status == 200
    body = stored_draft(mail)["body"]
    assert (
        "<img" not in body
        and "script" not in body
        and "onclick" not in body
        and "javascript:" not in body
    )
    assert 'href="https://ok.example/"' in body and "target=" not in body


async def test_the_reopened_draft_shows_its_files_and_keeps_its_compose_id(mail_web) -> None:
    harness, mail = mail_web
    saved = await (
        await post(
            harness,
            "/mail/compose/save",
            form(to=["a@example.invalid"], cc=["c@example.invalid"], subject="Resume"),
        )
    ).json()
    await _upload(harness, saved["mid"], saved["cn"], "doc.pdf", b"%PDF", "application/pdf")
    page = lxml_html.fromstring(
        await (await harness.client.get(f"/mail/compose?draft={saved['mid']}")).text()
    )
    assert page.xpath('//*[@id="compose"]/@data-compose-id') == [CID], (
        "the web's own draft keeps its id"
    )
    assert page.xpath('//*[@id="compose-subject"]/@value') == ["Resume"]
    assert page.xpath('//li[@data-number]//a[contains(@class,"compose-file-name")]/text()') == [
        "doc.pdf"
    ]
    assert page.xpath('//*[@data-chips="cc"]/span[contains(@class,"chip")]/@data-address') == [
        "c@example.invalid"
    ]
    assert (await harness.client.get("/mail/compose?draft=99999")).status == 404


async def test_discard_deletes_a_draft_and_leaves_everything_else_alone(mail_web) -> None:
    harness, mail = mail_web
    saved = await (await post(harness, "/mail/compose/save", form(to=["a@example.invalid"]))).json()
    kept = mail.deliver(subject="Not a draft")
    assert (await post(harness, "/mail/compose/discard", {"mid": kept})).status == 204
    assert mail.is_read(kept) is False and mids_in(mail, SpecialFolder.INBOX) == [kept]
    assert (await post(harness, "/mail/compose/discard", {"mid": saved["mid"]})).status == 204
    assert not mids_in(mail, SpecialFolder.DRAFTS)


async def test_dont_save_keeps_what_was_written_elsewhere(mail_web) -> None:
    """ "Don't Save" in an old window deleted everything that had been written on the phone since,
    for good."""
    harness, mail = mail_web
    mid, known = await _begun(harness)
    theirs = _written_elsewhere(mail, mid)
    for page in ({}, {"page": PAGE, "step": 2}):
        kept = await post(harness, "/mail/compose/discard", {"mid": mid, "cn": known, **page})
        assert kept.status == 409 and (await kept.json())["cn"] == theirs
    assert "phone" in stored_draft(mail)["body"]
    assert (await post(harness, "/mail/compose/discard", {"mid": mid, "cn": theirs})).status == 204
    assert not mids_in(mail, SpecialFolder.DRAFTS)
    # a page whose last answer was lost knows an older number of its own: the draft is still its own
    mid, known = await _begun(harness, OTHER_PAGE, "5" * 32)
    mine = form(compose_id="5" * 32, page=OTHER_PAGE, step=2, mid=mid, cn=known, body="<p>Two</p>")
    assert (await post(harness, "/mail/compose/save", mine)).status == 200
    away = {"page": OTHER_PAGE, "step": 3, "mid": mid, "cn": known}
    assert (await post(harness, "/mail/compose/discard", away)).status == 204
    assert not mids_in(mail, SpecialFolder.DRAFTS)


async def test_suggestions_come_from_contacts_then_the_directory(mail_web) -> None:
    harness, mail = mail_web
    harness.add_user("carla@example.invalid")
    with session_scope(harness.factory) as session:
        folder = session.scalar(
            select(Folder).where(
                Folder.mailbox_id == mail.mailbox_id, Folder.special_role == "contacts"
            )
        )
        assert folder is not None
        create_item(
            session,
            folder=folder,
            message_class="IPM.Contact",
            subject="Carl Contact",
            properties=[
                ItemProperty(
                    prop_key="eas:Contacts:FirstName", prop_type=PT_UNICODE, value_text="Carl"
                ),
                ItemProperty(
                    prop_key="eas:Contacts:LastName", prop_type=PT_UNICODE, value_text="Contact"
                ),
                ItemProperty(
                    prop_key="eas:Contacts:Email1Address",
                    prop_type=PT_UNICODE,
                    value_text="carl@example.net",
                ),
                ItemProperty(
                    prop_key="eas:Contacts:Email2Address",
                    prop_type=PT_UNICODE,
                    value_text="carl.work@example.net",
                ),
            ],
        )
    found = await (await harness.client.get("/mail/compose/suggest?q=car")).json()
    assert [p["address"] for p in found] == [
        "carl@example.net",
        "carl.work@example.net",
        "carla@example.invalid",
    ]
    assert found[0]["name"] == "Carl Contact"
    assert await (await harness.client.get("/mail/compose/suggest?q=")).json() == []
    assert await (await harness.client.get("/mail/compose/suggest?q=%25")).json() == [], (
        "wildcards are literal"
    )


async def test_the_eight_suggestions_are_those_that_are_meant(mail_web) -> None:
    """The list was cut before it was put in order: of thirty people with an address at
    leeds.example it had eight, and never Lee Chan."""
    harness, mail = mail_web
    colleagues = [("Colleague", f"No{n}", "", f"c{n}@leeds.example") for n in range(30)]
    unwritable = ("Lee", "Nobody", "", "lee@nowhere")  # (no address a mail can go to)
    add_contacts(mail, *colleagues, unwritable, ("Lee", "Chan", "Chan, Lee", "lc@example.net"))
    for typed in ("le", "lee", "lee c", "chan lee"):
        answer = await harness.client.get("/mail/compose/suggest", params={"q": typed})
        found = await answer.json()
        lee = {"name": "Lee Chan", "address": "lc@example.net", "also": ["Chan, Lee"]}
        assert found[0] == lee, typed
        assert len(found) == (1 if "chan" in typed else 8)
        assert "lee@nowhere" not in [person["address"] for person in found]


async def test_nothing_in_compose_is_reachable_across_mailboxes(mail_web) -> None:
    harness, mail = mail_web
    saved = await (
        await post(harness, "/mail/compose/save", form(to=["a@example.invalid"], subject="Mine"))
    ).json()
    intruder = harness.browser(harness.add_user("mallory@example.invalid"))
    token = await harness.csrf_token(intruder)
    headers = {"Origin": ORIGIN, "X-CSRF-Token": token}
    await assert_cross_mailbox_404(
        intruder, f"/mail/compose?draft={saved['mid']}", "/mail/compose?draft=987654"
    )
    for path, data in (
        ("/mail/compose/attach/remove", {"mid": saved["mid"], "number": 0}),
        ("/mail/compose/discard", {"mid": saved["mid"]}),
    ):
        response = await intruder.post(path, data=data, headers=headers, allow_redirects=False)
        assert response.status in (204, 410), path
    gone = await intruder.post(
        "/mail/compose/save",
        data=form(mid=saved["mid"], to=["x@example.invalid"], subject="Hijack"),
        headers=headers,
    )
    assert gone.status == 410
    assert stored_draft(mail)["subject"] == "Mine", "the owner's draft was not touched"


async def test_a_message_with_no_threading_headers_stores_none(mail_web) -> None:
    harness, mail = mail_web
    await post(harness, "/mail/compose/save", form(to=["a@example.invalid"]))
    props = stored_draft(mail)["props"]
    assert MSG_REFERENCES not in props and MSG_IN_REPLY_TO not in props
    assert drafts.valid_address("a@example.invalid") and not drafts.valid_address("a@b")
    for slip in ("a@b.example.", "a@b.example.t", "a@b..example", "a@.b.example"):
        assert not drafts.valid_address(slip)
    assert drafts.parse_people(["Ada <ada@example.net>, bob@example.net", "junk"]) == (
        [drafts.Person("Ada", "ada@example.net"), drafts.Person("", "bob@example.net")],
        ["junk"],
    )


def test_a_display_name_the_strict_parser_rejects_does_not_drop_the_recipient() -> None:
    """web-compose-1: the panel posted `Name <addr>` with the name unquoted, and one that is still
    open since then does; a name holding an `@`, `[...]` or an unbalanced parenthesis made the whole
    value ('', '') and the person was dropped without being reported."""
    people, bad = drafts.parse_people(
        [
            "Carl Doe [EXT] <carl@example.net>",
            "jane@example.org <jane@example.org>",
            "Bob (x <bob@example.net>",
            "Dee <dee@example.net>",
        ]
    )
    assert bad == []
    assert [p.address for p in people] == [
        "carl@example.net",
        "jane@example.org",
        "bob@example.net",
        "dee@example.net",
    ]
    assert people[0].name == "Carl Doe [EXT]"
    # Several in one value, and a bad one is still reported as bad.
    people, bad = drafts.parse_people(["A [x] <a@example.net>, junk, B <b@example.net>"])
    assert [p.address for p in people] == ["a@example.net", "b@example.net"]
    assert bad == ["junk"]


def test_a_name_in_quotes_is_read_as_it_is_meant() -> None:
    """The panel puts a name in quotes when anything in it means something in a list. So it does
    with somebody who has no address yet, whom the draft keeps."""
    written = [
        r'"Moor, Ben" <ben@example.net>',
        r'"Sales: Anna" <anna@example.net>, "10:30" <walk@example.net>',
        r'"24\" screens; \\new" <shop@example.net>',
        r'"Lee, \"Jo\"" <jo@>',
    ]
    people, bad = drafts.parse_people(written, unfinished=True)
    assert [(p.name, p.address) for p in people] == [
        ("Moor, Ben", "ben@example.net"),
        ("Sales: Anna", "anna@example.net"),
        ("10:30", "walk@example.net"),
        ('24" screens; \\new', "shop@example.net"),
        ('Lee, "Jo"', "jo@"),
    ]
    assert bad == ['Lee, "Jo"']


# --------------------------------------------------------------------------------------------
# Audit fixes: bounded recipient parsing (W3), uploads (W6, W11), forward cap (W5), XML-illegal
# characters (W7), a draft gone elsewhere (W4)
# --------------------------------------------------------------------------------------------


async def test_a_huge_recipient_list_is_refused_before_it_is_parsed(mail_web, monkeypatch) -> None:
    """Audit W3: `getaddresses` ran ON THE EVENT LOOP over everything posted as To/Cc/Bcc, before
    the 200-recipient cap was looked at: a 3 MB list stalled every protocol of the process for
    ~10 s. The size is checked first and the parsing is done off the loop."""
    harness, _mail = mail_web
    parsed: list[int] = []
    original = drafts.parse_people

    def spy(values, **kwargs):  # noqa: ANN001, ANN202
        values = list(values)
        parsed.append(sum(len(v) for v in values))
        return original(values, **kwargs)

    monkeypatch.setattr(drafts, "parse_people", spy)
    many = ",".join(f"u{i}@d{i}.invalid" for i in range(150_000))  # 3.4 MB
    refused = await post(harness, "/mail/compose/save", form(to=[many]))
    assert refused.status == 422 and "200 recipients" in (await refused.json())["error"]
    # 1500 fields: under the request-body guard's field cap (web/core/bodyguard.py, which answers
    # 400 above 2000), so this is the compose route's own refusal
    flood = await post(harness, "/mail/compose/send", form(to=["a@x.invalid"] * 1500))
    assert flood.status == 422
    assert parsed == [], "nothing that large reached the address parser"
    # the size caps are generous: 200 recipients with long display names go through
    names = [f'"{"N" * 80} {i}" <u{i}@example.invalid>' for i in range(200)]
    assert sum(len(n) for n in names) < drafts.MAX_RECIPIENT_CHARS
    ok = await post(harness, "/mail/compose/save", form(to=names))
    assert ok.status == 200 and len(parsed) == 3, "To, Cc and Bcc, parsed once each"
    over = await post(
        harness, "/mail/compose/save", form(compose_id="1" * 32, to=names, cc=["x@y.zz"])
    )
    assert over.status == 422, "201 recipients"


async def test_recipients_are_parsed_off_the_event_loop(mail_web, monkeypatch) -> None:
    import threading

    harness, _mail = mail_web
    threads: list[str] = []
    original = drafts.parse_people

    def spy(values, **kwargs):  # noqa: ANN001, ANN202
        threads.append(threading.current_thread().name)
        return original(values, **kwargs)

    monkeypatch.setattr(drafts, "parse_people", spy)
    assert (await post(harness, "/mail/compose/save", form(to=["a@example.net"]))).status == 200
    assert threads and all(name != threading.main_thread().name for name in threads), threads


URLENCODED = {"Content-Type": "application/x-www-form-urlencoded"}


async def test_the_posted_form_is_decoded_off_the_event_loop_and_bounded(
    mail_web, monkeypatch
) -> None:
    """aiohttp decodes a urlencoded form on the event loop: 4 MB of percent escapes took most of
    a second, stalling every protocol of the process. Save and Send decode it on the executor,
    under a size and a field bound."""
    import threading
    from urllib.parse import urlencode

    from pyexchangeserver.web.apps.mail import compose_routes

    harness, _mail = mail_web
    threads: list[str] = []
    original = compose_routes._decode_form  # noqa: SLF001

    def spy(raw):  # noqa: ANN001, ANN202
        threads.append(threading.current_thread().name)
        return original(raw)

    monkeypatch.setattr(compose_routes, "_decode_form", spy)
    assert (await post(harness, "/mail/compose/save", form(to=["a@example.net"]))).status == 200
    assert threads and all(name != threading.main_thread().name for name in threads), threads
    # more fields than a compose form ever has
    many = urlencode([("compose_id", CID)] + [("to", f"u{n}@example.net") for n in range(1200)])
    refused = await post(harness, "/mail/compose/save", many, **URLENCODED)
    assert refused.status == 422
    # a body over the cap is refused before it is read
    big = urlencode({"compose_id": CID, "body": "x" * (compose_routes.MAX_FORM_BYTES + 10)})
    assert (await post(harness, "/mail/compose/save", big, **URLENCODED)).status == 413


async def test_parse_people_stops_reading_a_list_past_its_limit() -> None:
    entries = ",".join(f"u{i}@example{i}.invalid" for i in range(1000))
    people, bad = drafts.parse_people([entries], limit=10)
    assert len(people) + len(bad) == 11
    everyone, _ = drafts.parse_people([entries])
    assert len(everyone) == 1000


async def test_an_address_with_a_control_character_is_no_address(mail_web) -> None:
    """An address with a control character was valid (stored, mailed, put in XML). A draft keeps
    the entry like any other that is no address yet, without the character, and no address comes
    of it."""
    harness, mail = mail_web
    assert not drafts.valid_address("a\x01b@example.invalid")
    assert not drafts.valid_address("a\x7fb@example.invalid")
    sent = await post(
        harness, "/mail/compose/send", form(to=["a\x01b@example.invalid"], compose_id="2" * 32)
    )
    assert sent.status == 422 and "not an e-mail address" in (await sent.json())["error"]
    saved = await post(
        harness, "/mail/compose/save", form(to=["a\x01b@example.invalid", "ok@example.net"])
    )
    assert saved.status == 200
    assert [r[1] for r in stored_draft(mail)["rows"] if r[0] == int(RecipientType.TO)] == [
        "a b@example.invalid",
        "ok@example.net",
    ]
    assert b"\x01" not in stored_draft(mail)["mime"]


async def test_a_draft_gone_elsewhere_stays_gone_and_is_never_made_again_from_a_send(
    mail_web,
) -> None:
    """Audit W4: Send answered 410 and compose.js then forgot the draft (mid = null) and the next
    Send made a NEW draft from the fields and mailed it without the attachments the panel listed.
    A request that names the draft keeps getting 410; nothing is made, nothing is sent."""
    from pyexchangeserver.store import OutboundMessage

    harness, mail = mail_web
    fields = form(to=["far@example.invalid"], subject="Contract", compose_id="e" * 32)
    saved = await (await post(harness, "/mail/compose/save", fields)).json()
    assert (
        await post(
            harness, "/mail/actions/trash", {"mids": str(saved["mid"])}, **{"HX-Request": "true"}
        )
    ).status == 204
    # the draft is in Trash now: it is no draft any more
    for _ in range(2):
        again = await post(
            harness, "/mail/compose/send", [*fields, ("mid", str(saved["mid"])), ("cn", "1")]
        )
        assert again.status == 410
    assert not mids_in(mail, SpecialFolder.SENT) and not mids_in(mail, SpecialFolder.DRAFTS)
    with session_scope(harness.factory) as session:
        assert not session.scalars(select(OutboundMessage.id)).all()


async def _multipart(harness, parts: list[bytes], *, boundary: str = "BOUND"):  # noqa: ANN001, ANN202
    token = await harness.csrf_token(harness.client)
    body = b"".join(b"--" + boundary.encode() + b"\r\n" + part + b"\r\n" for part in parts)
    body += b"--" + boundary.encode() + b"--\r\n"
    return await harness.client.post(
        "/mail/compose/attach",
        data=body,
        headers={
            "Origin": ORIGIN,
            "X-CSRF-Token": token,
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )


async def test_a_malformed_upload_is_a_422_not_a_500(mail_web) -> None:
    """Audit W11: a part whose own type is multipart/* raised `ValueError: boundary missed`; a
    field with an unknown charset or transfer encoding raised in `part.text()`."""
    harness, _mail = mail_web
    saved = await (
        await post(harness, "/mail/compose/save", form(to=["far@example.invalid"]))
    ).json()
    field = lambda name, value: (  # noqa: E731
        f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}'.encode()
    )
    mid = field("mid", saved["mid"])
    nested = (
        b'Content-Disposition: form-data; name="cn"\r\nContent-Type: multipart/mixed\r\n\r\njunk'
    )
    assert (await _multipart(harness, [mid, nested])).status == 422
    odd_charset = (
        b'Content-Disposition: form-data; name="cn"\r\n'
        b"Content-Type: text/plain; charset=bogus-9\r\n\r\n" + str(saved["cn"]).encode()
    )
    odd_encoding = (
        b'Content-Disposition: form-data; name="note"\r\n'
        b"Content-Transfer-Encoding: base64\r\n\r\n!!!not base64!!!"
    )
    plain_file = (
        b'Content-Disposition: form-data; name="file"; filename="ok.txt"\r\n'
        b"Content-Type: text/plain\r\n\r\nhello"
    )
    done = await _multipart(harness, [mid, odd_charset, odd_encoding, plain_file])
    assert done.status == 200 and (await done.json())["attachments"][0]["name"] == "ok.txt"
    token = await harness.csrf_token(harness.client)
    for body, ctype in (
        (b"nothing", "text/plain"),
        (b"--B\r\ntruncated", "multipart/form-data; boundary=B"),
        (b"x", "multipart/form-data"),
    ):
        response = await harness.client.post(
            "/mail/compose/attach",
            data=body,
            headers={"Origin": ORIGIN, "X-CSRF-Token": token, "Content-Type": ctype},
        )
        assert response.status in (400, 422), (ctype, response.status)


def _file_part(content: bytes, *, name: str = "file", kind: str = "text/plain") -> bytes:
    """The part of a file as a browser writes it: only the quote and the line ends of a name are
    escaped."""
    written = name.replace("\n", "%0A").replace("\r", "%0D").replace('"', "%22")
    head = f'Content-Disposition: form-data; name="file"; filename="{written}"\r\n'
    return head.encode() + f"Content-Type: {kind}\r\n\r\n".encode() + content


def _field_part(name: str, value: object) -> bytes:
    return f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}'.encode()


async def test_a_file_keeps_its_name_whatever_is_in_it(mail_web) -> None:
    """In the header of a file's part a browser writes a quote as ``%22``, and the reader of the
    parts splits the header at every semicolon: ``24" monitor.pdf`` arrived as ``24%22
    monitor.pdf``, and a name with two semicolons was no file at all. The page sends the name and
    the type in fields of their own."""
    harness, mail = mail_web
    saved = await (await post(harness, "/mail/compose/save", form(to=["a@example.invalid"]))).json()
    names = [
        '24" monitor.pdf',
        "24%22 monitor.pdf",
        "Smith, J.; Jones, K.; Brown, L.; 2021.pdf",
        "Tom &amp; Jerry &#8211; tickets.pdf",
        "\u8b70" * 80 + ".pdf",
        "\U0001f5bc" * 251 + ".pdf",
    ]
    for name in names:
        answer = await _multipart(
            harness,
            [
                _field_part("mid", saved["mid"]),
                _field_part("file_name", name),
                _field_part("file_type", "application/pdf"),
                _file_part(b"%PDF " + name.encode(), kind="application/octet-stream"),
            ],
        )
        assert answer.status == 200, await answer.text()
        last = (await answer.json())["attachments"][-1]
        assert (last["name"], last["type"]) == (name, "application/pdf")
    draft = stored_draft(mail)
    assert [a[1] for a in draft["attachments"]] == names
    assert draft["mime"].count(b"Content-Type: application/pdf") == len(names)


async def test_a_page_that_sends_no_name_of_its_own_has_the_parts_header_read(mail_web) -> None:
    """A page that was open before the server was updated."""
    harness, _mail = mail_web
    saved = await (await post(harness, "/mail/compose/save", form(to=["a@example.invalid"]))).json()
    names = ["plain.csv", "one; semicolon.csv", "two; or; more; of them.csv"]
    for name in names:
        file = _file_part(b"x", name=name, kind="text/csv; charset=utf-8")
        answer = await _multipart(harness, [_field_part("mid", saved["mid"]), file])
        assert answer.status == 200, await answer.text()
    assert [(a["name"], a["type"]) for a in (await answer.json())["attachments"]] == [
        (name, "text/csv") for name in names
    ]


async def test_a_saved_web_page_is_a_file_like_any_other(mail_web) -> None:
    """Chrome and Edge label ``.mhtml`` ``multipart/related``. The reader of the parts took the
    file for a multipart of its own, and the upload was refused."""
    harness, mail = mail_web
    saved = await (await post(harness, "/mail/compose/save", form(to=["a@example.invalid"]))).json()
    page = (
        b"From: <Saved by Blink>\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/related; boundary="X"\r\n\r\n'
        b"--X\r\nContent-Type: text/html\r\n\r\n<p>Twelve chairs</p>\r\n--X--\r\n"
    )
    mid = _field_part("mid", saved["mid"])
    label = "multipart/related"
    before = await _multipart(harness, [mid, _file_part(page, name="shop.mhtml", kind=label)])
    assert before.status == 200, await before.text()
    now = await _multipart(
        harness,
        [
            mid,
            _field_part("file_name", "shop.mhtml"),
            _field_part("file_type", label),
            _file_part(page, kind=label),
        ],
    )
    assert now.status == 200, await now.text()
    assert [(a["name"], a["size"], a["type"]) for a in (await now.json())["attachments"]] == [
        ("shop.mhtml", len(page), "application/octet-stream")
    ] * 2
    with session_scope(harness.factory) as session:
        item = mail.item(session, saved["mid"])
        assert [bytes(a.content) for a in item.attachments] == [page, page]


async def test_a_file_of_a_type_the_browser_does_not_know_goes_as_it_is(mail_web) -> None:
    """The field for the type is empty then, and the server guessed from the name: a letter kept in
    a file was mailed as a message (``message/rfc822``), and who opened it read its base64."""
    harness, _mail = mail_web
    to = {"to": ["a@example.net"]}
    saved = await (await post(harness, "/mail/compose/save", form(**to))).json()
    letter = b"From: Ann <ann@example.org>\r\nSubject: An old letter\r\n\r\nThe old text.\r\n"
    names = ["letter.eml", "shop.mhtml", "photos.tar.gz"]
    for name in names:
        parts = {"mid": saved["mid"], "file_name": name, "file_type": ""}
        file = _file_part(letter, kind="application/octet-stream")
        answer = await _multipart(harness, [*(_field_part(k, v) for k, v in parts.items()), file])
        assert (await answer.json())["attachments"][-1]["type"] == "application/octet-stream"
    draft = {"mid": saved["mid"], "cn": (await answer.json())["cn"], **to}
    assert (await (await post(harness, "/mail/compose/send", form(**draft))).json())["sent"]
    with session_scope(harness.factory) as session:
        (queued,) = session.scalars(select(OutboundMessage)).all()
        message = message_from_bytes(bytes(queued.mime_blob), policy=policy.default)
    files = {f.get_filename(): f.get_payload(decode=True) for f in message.iter_attachments()}
    assert files == dict.fromkeys(names, letter)


async def test_a_form_field_of_an_upload_is_read_only_as_far_as_it_is_used(
    mail_web, monkeypatch
) -> None:
    """Audit W6: `part.text()` read a field WHOLE (up to the 64 MiB body) before it was cut to 200
    characters. Now at most FIELD_MAX bytes are read; the rest is skipped as the reader moves on."""
    from aiohttp import BodyPartReader

    harness, _mail = mail_web
    saved = await (
        await post(harness, "/mail/compose/save", form(to=["far@example.invalid"]))
    ).json()

    async def whole(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        raise AssertionError(f"form field {self.name!r} was read whole")

    monkeypatch.setattr(BodyPartReader, "text", whole)
    monkeypatch.setattr(BodyPartReader, "read", whole)
    junk = b'Content-Disposition: form-data; name="huge"\r\n\r\n' + b"9" * 3_000_000
    mid = f'Content-Disposition: form-data; name="mid"\r\n\r\n{saved["mid"]}'.encode()
    file = (
        b'Content-Disposition: form-data; name="file"; filename="a.txt"\r\n'
        b"Content-Type: text/plain\r\n\r\nhello"
    )
    response = await _multipart(harness, [junk, mid, file])
    assert response.status == 200, await response.text()
    # (a file's name is read a little further than the other fields, and no further than that)
    long_name = _field_part("file_name", "n" * 3_000_000)
    response = await _multipart(harness, [mid, long_name, file])
    assert response.status == 200, await response.text()
    assert (await response.json())["attachments"][-1]["name"] == "n" * 255


async def test_at_most_two_uploads_are_stored_at_once(mail_web, monkeypatch) -> None:
    """Audit W6: the upload slot was given back before the file was stored, so finished uploads
    queued for the database holding their bytes."""
    import asyncio
    import threading
    import time

    harness, _mail = mail_web
    saved = await (
        await post(harness, "/mail/compose/save", form(to=["far@example.invalid"]))
    ).json()
    live = peak = 0
    lock = threading.Lock()
    original = drafts.add_file

    def spy(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        time.sleep(0.05)
        try:
            return original(*args, **kwargs)
        finally:
            with lock:
                live -= 1

    monkeypatch.setattr(drafts, "add_file", spy)
    answers = await asyncio.gather(
        *(_upload(harness, saved["mid"], None, f"f{n}.txt", b"x" * 100) for n in range(6))
    )
    assert all(a.status in (200, 409) for a in answers), [a.status for a in answers]
    assert peak <= 2, f"{peak} files were being stored at once"


async def test_the_files_of_a_forward_are_held_to_the_attachment_total(make_web) -> None:
    """Audit W5: a forward copied every chosen file whatever the total (`add_file` caps it)."""
    from ..harness import dev_config

    cap = 1024 * 1024
    harness = await make_web(config=dev_config(web_max_body_bytes=cap))
    mail = Mail(harness)
    blob = b"\5" * (cap // 2 + 1000)
    mid = mail.deliver(
        subject="Big files",
        attachments=[(f"{n}.bin", "application/octet-stream", blob) for n in range(3)],
    )
    keep = "0,1,2"
    # Send with a forward over the cap: refused whole, nothing made, nothing mailed
    refused = await post(
        harness,
        "/mail/compose/send",
        form(to=["far@example.invalid"], forward=mid, forward_keep=keep, compose_id="7" * 32),
    )
    assert refused.status == 422 and "do not fit" in (await refused.json())["error"]
    assert not mids_in(mail, SpecialFolder.DRAFTS) and not mids_in(mail, SpecialFolder.SENT)
    # a save keeps what fits and says what it left out; the chips come from the stored draft
    saved = await post(
        harness,
        "/mail/compose/save",
        form(to=["far@example.invalid"], forward=mid, forward_keep=keep, compose_id="8" * 32),
    )
    result = await saved.json()
    assert saved.status == 200 and "2 attachments do not fit" in result["note"]
    assert [a["name"] for a in result["attachments"]] == ["0.bin"]
    assert sum(a[2] for a in stored_draft(mail)["attachments"]) <= cap


async def test_text_the_mail_app_stores_holds_no_character_xml_cannot(mail_web) -> None:
    """Audit W7: a control character in a subject, file name, display name, In-Reply-To or body
    was stored and made EWS's answer malformed XML for the Mac."""
    harness, mail = mail_web
    fields = form(
        to=["Ab\x02c <a@example.invalid>"],
        subject="s\x01u\x0bb",
        body="<p>x\x0cy\u0003z</p>",
        in_reply_to="<id\x04@example.invalid>",
        references="<r\x05@example.invalid>",
    )
    saved = await (await post(harness, "/mail/compose/save", fields)).json()
    draft = stored_draft(mail)
    assert draft["subject"] == "sub" and "\x0c" not in draft["body"] and "\x03" not in draft["body"]
    assert [r[2] for r in draft["rows"] if r[0] == int(RecipientType.TO)] == ["Abc"]
    assert all("\x04" not in v and "\x05" not in v for v in draft["props"].values() if v)
    file = (
        b"Content-Disposition: form-data; name=\"file\"; filename*=utf-8''re%06port%1F.txt\r\n"
        b"Content-Type: text/plain\r\n\r\nhello"
    )
    mid = f'Content-Disposition: form-data; name="mid"\r\n\r\n{saved["mid"]}'.encode()
    up = await _multipart(harness, [mid, file])
    assert (await up.json())["attachments"][0]["name"] == "report.txt"
    # the Mac reads these as XML: a folder-less check on the draft's EWS form
    from xml.etree import ElementTree

    from pyexchangeserver.ews.serializers import serialize_item

    with session_scope(harness.factory) as session:
        item = mail.item(session, saved["mid"])
        xml = serialize_item(item, "Default")
    ElementTree.fromstring(
        '<r xmlns:t="http://schemas.microsoft.com/exchange/services/2006/types">' + xml + "</r>"
    )


async def test_the_send_envelope_reads_the_headers_only(mail_web) -> None:
    """Audit W6: the envelope parsed the whole message, decoding every attachment, twice (the
    message to send and the stored draft) to read three headers."""
    from pyexchangeserver.content.mime import parse_message

    harness, mail = mail_web
    saved = await (
        await post(
            harness,
            "/mail/compose/save",
            form(
                to=["Ada <ada@example.net>"],
                cc=["bob@example.net"],
                bcc=["hidden@example.net"],
                subject="Files",
            ),
        )
    ).json()
    await _upload(harness, saved["mid"], saved["cn"], "big.bin", b"\x07" * 300_000)
    with session_scope(harness.factory) as session:
        item = mail.item(session, saved["mid"])
        raw = item.mime_blob
        assert raw is not None and len(raw) > 300_000
        block = drafts._header_block(raw)  # noqa: SLF001
        assert len(block) < 2000 and b"big.bin" not in block
        full = parse_message(raw)
        found = drafts.envelope_addresses(item, raw)
        assert found == ["ada@example.net", "bob@example.net", "hidden@example.net"]
        assert {a.address for a in [*full.to, *full.cc]} <= set(found)


def test_the_header_block_ends_at_the_first_blank_line() -> None:
    block = drafts._header_block  # noqa: SLF001
    assert block(b"A: 1\r\nB: 2\r\n\r\nbody\r\n\r\nmore") == b"A: 1\r\nB: 2\r\n\r\n"
    assert block(b"A: 1\nB: 2\n\nbody") == b"A: 1\nB: 2\r\n\r\n"
    assert block(b"A: 1\r\nB: 2") == b"A: 1\r\nB: 2"
