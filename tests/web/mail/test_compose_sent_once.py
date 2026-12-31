"""A message goes out once, and "Message sent" is true: what a repeated Send or Send later is told
after an answer that was lost, or in another window, and what comes of a copy of a draft.

Most tests drive the shipped ``compose.js`` on the panel the server sent (``composer.py``)."""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime, timedelta
from email import message_from_bytes

import pytest
from sqlalchemy import select

from pyexchangeserver.store import (
    OutboundMessage,
    SpecialFolder,
    copy_item,
    move_item,
    session_scope,
)
from pyexchangeserver.store.service import folder_by_role
from pyexchangeserver.web.apps.mail import compose_routes

from ..harness import WebHarness
from ..jsrunner import NO_RUNTIME, NODE
from .composer import REMOVE, SAVE, SCHEDULE, SEND, Request, composer
from .helpers import Mail, mids_in, tomorrow
from .test_compose import form, post
from .test_compose_answers import files_of, wires
from .test_compose_drafts import drafted, release
from .test_compose_page import FAR, begin, sent, stored

needs_page = pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)

LETTER = "<div>The price is 400.</div>"
CORRECTED = "<div>The price is 500.</div>"
GONE = "An earlier version of this message has gone."
FIRST = "Choose Save as New Draft first."
NO_ANSWER = "Could not send. Check your connection and try again."
PAGE = "a" * 32
#: What a draft made on a phone looks like.
PHONE = (
    "text/html; charset=utf-8",
    b"<html><body><p>The price is <b>400</b>.</p></body></html>\r\n",
)


def texts(messages: list[dict]) -> list[str]:
    """The price in each message."""
    return ["".join(re.findall(r"\d+", message["body"])) for message in messages]


def message_ids(harness: WebHarness) -> list[str]:
    return [str(message_from_bytes(raw)["Message-ID"]) for raw in wires(harness)]


def held_for(harness: WebHarness) -> list[datetime]:
    """The time of every message that waits."""
    with session_scope(harness.factory) as session:
        rows = session.scalars(
            select(OutboundMessage).where(OutboundMessage.state == "scheduled")
        ).all()
        return [row.next_attempt_at.replace(tzinfo=UTC) for row in rows if row.next_attempt_at]


# --------------------------------------------------------------------------------------------
# An answer that was lost
# --------------------------------------------------------------------------------------------


@needs_page
@pytest.mark.parametrize("next_", ["Send", "Save", "by itself", "Send later", "Close"])
@pytest.mark.parametrize("changed", ["nothing", "text", "looks", "subject", "people"])
async def test_after_a_send_without_an_answer_the_page_says_what_became_of_it(
    mail_web, changed, next_
) -> None:
    """The mail had gone. The sender corrected the price and pressed Send again: "Message sent",
    and the correction went nowhere."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        await page.attach(("terms.pdf", b"terms"), ("plan.png", b"plan"))
        page.lose.append(SEND)
        await page.press("send")
        assert page.status == NO_ANSWER and page.open
        if changed == "text":
            await page.write(CORRECTED)
        elif changed == "looks":
            await page.write(f"<b>{LETTER}</b>")
        elif changed == "subject":
            await page.subject("The offer")
        elif changed == "people":
            await page.press("more")
            await page.to("carol@example.net", "cc")
        if next_ == "Send":
            await page.press("send")
        elif next_ == "Save":
            await page.press("save")
        elif next_ == "by itself":
            await page.tick(31)
        elif next_ == "Send later":
            await page.schedule(tomorrow())
        else:
            await page.press("close")
            await page.choose("save")
        if changed == "nothing":
            late = next_ == "Send later"
            said = "Not scheduled: the message was sent already" if late else "Message sent"
            assert page.toasts == [said] and not page.open
        else:
            assert page.open and page.gone and page.bar == GONE and page.toasts == []
            assert page.html == {"text": CORRECTED, "looks": f"<b>{LETTER}</b>"}.get(
                changed, LETTER
            )
            assert not page.later and not page.question
            assert "Cancel sending" not in page.buttons, "there is nothing to cancel"
            await page.press("send")
            await page.press("save")
            await page.tick(60)
            assert page.status == FIRST
            await page.press("savenew")
            assert page.status == "Draft saved" and not page.gone
            assert page.attached == ["terms.pdf", "plan.png"]
            (draft,) = stored(mail)
            assert draft["mid"] == page.mid and draft["files"] == ["terms.pdf", "plan.png"]
            await page.press("send")
            assert page.toasts == ["Message sent"]
    assert stored(mail) == [] and mids_in(mail, SpecialFolder.OUTBOX) == []
    count = 1 if changed == "nothing" else 2
    assert len(sent(mail)) == len(wires(harness)) == len(set(message_ids(harness))) == count
    for raw in wires(harness):
        assert files_of(raw) == {"terms.pdf": b"terms", "plan.png": b"plan"}
    assert texts(sent(mail)) == ["400", "500"][:count] if changed == "text" else ["400"] * count


@needs_page
@pytest.mark.parametrize("asked", ["Send", "Save", "by itself"])
async def test_an_older_server_is_not_asked_without_end(mail_web, monkeypatch, asked) -> None:
    """The server was set back to the version before while the answer was on its way. That one says
    every time that the message has gone, and nothing about what was written since: the page asked
    again at once, seventy times in five seconds, and said "Saving…"."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        await page.attach(("terms.pdf", b"terms"))
        page.lose.append(SEND)
        await page.press("send")
        monkeypatch.setattr(compose_routes, "_earlier", lambda *_: {})
        asks: list[Request] = []
        arrive = page.arrive

        async def counted(request: Request) -> None:
            asks.append(request)
            assert len(asks) < 9, "it asks without end"
            await arrive(request)

        monkeypatch.setattr(page, "arrive", counted)
        await page.write(CORRECTED)
        if asked == "by itself":
            await page.tick(31)
        else:
            await page.press(asked.lower())
        assert len(asks) == 1 and page.open and page.gone and page.bar == GONE
        assert page.html == CORRECTED and page.toasts == []
        assert page.files[0]["failed"] and page.attached == [], "(it says nothing of the files)"
        await page.take_off("terms.pdf")
        await page.press("savenew")
        assert page.status == "Draft saved" and not page.gone
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert texts(sent(mail)) == ["400", "500"] and stored(mail) == []


@needs_page
@pytest.mark.parametrize("asked", ["Send", "Save", "by itself"])
@pytest.mark.parametrize("first", ["Send", "Send later"])
@pytest.mark.parametrize("written", ["words", "an address"])
async def test_what_is_written_while_the_page_asks_is_not_lost(
    mail_web, written, first, asked
) -> None:
    """The answer said that the message had gone, and the panel closed over the correction, or over
    the address that was being typed."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        page.lose.append(SEND if first == "Send" else SCHEDULE)
        if first == "Send":
            await page.press("send")
        else:
            await page.schedule(tomorrow())
            await page.key("Escape", "#compose-later-when")
        page.hold.add(SAVE)
        if asked == "Send":
            await page.press("send")
        elif asked == "Save":
            await page.press("save")
        else:
            await page.tick(31)
        if written == "words":
            await page.write(CORRECTED)
        else:
            await page._do("fill", selector="#compose-to", text="carol@example.net")
        page.hold.clear()
        await page.answer(SAVE)
        assert page.open and page.gone and page.bar.startswith("An earlier version of this message")
        assert page.toasts == [] and page.html == (CORRECTED if written == "words" else LETTER)
        await page.press("savenew")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    (last,) = [m for m in sent(mail) if m["body"].count("500") or len(m["to"]) == 2]
    assert last["to"] == ([FAR] if written == "words" else [FAR, "carol@example.net"])


@needs_page
@pytest.mark.parametrize("then", ["attach", "take off"])
async def test_a_file_that_is_changed_after_such_a_send_is_not_lost(mail_web, then) -> None:
    """It was "Message sent without “late.txt”", and the panel was gone."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        await page.attach(("a.txt", b"a"), ("b.txt", b"b"))
        page.lose.append(SEND)
        await page.press("send")
        if then == "attach":
            await page.attach(("late.txt", b"late"))
        else:
            await page.take_off("b.txt")
        assert page.gone and page.bar == GONE
        await page.press("savenew")
        files = ["a.txt", "b.txt", "late.txt"] if then == "attach" else ["a.txt"]
        assert page.attached == files == stored(mail)[0]["files"]
        assert len(page.files) == len(files)
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert [m["files"] for m in sent(mail)] == [["a.txt", "b.txt"], files]


@needs_page
async def test_a_send_that_never_arrived_is_sent_as_it_is_now(mail_web) -> None:
    """The page cannot tell it from one whose answer was lost, and asks."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        page.offline.append(SEND)
        await page.press("send")
        assert page.status == NO_ANSWER
        await page.write(CORRECTED)
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert texts(sent(mail)) == ["500"]


@needs_page
async def test_a_new_draft_can_be_saved_when_its_first_answer_is_lost_too(mail_web) -> None:
    """It has a compose id of its own by then: it is found under that, and made once."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        page.lose.append(SEND)
        await page.press("send")
        await page.write(CORRECTED)
        await page.press("send")
        page.lose += [SAVE, SAVE]  # (the button takes the focus with it: a save of its own)
        await page.press("savenew")
        assert page.status == "Could not save. Will try again."
        await page.tick(31)
        assert page.status == "Draft saved" and len(stored(mail)) == 1
        page.lose.append(SEND)
        await page.press("send")
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert texts(sent(mail)) == ["400", "500"] and stored(mail) == []


@needs_page
async def test_the_new_draft_of_a_forward_has_the_files_of_the_original(mail_web) -> None:
    """The first Send made its draft itself, so the page has the original's files listed still."""
    harness, mail = mail_web
    files = [("offer.pdf", "application/pdf", b"offer"), ("plan.png", "image/png", b"plan")]
    mid = mail.deliver(subject="Offer", text="see", attachments=files)
    async with composer(harness, f"forward={mid}") as page:
        await page.to(FAR)
        page.lose.append(SEND)
        await page.press("send")
        await page.write(CORRECTED)
        await page.press("send")
        assert page.bar == GONE
        await page.press("savenew")
        assert page.attached == ["offer.pdf", "plan.png"]
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert [m["files"] for m in sent(mail)] == [["offer.pdf", "plan.png"]] * 2


@needs_page
async def test_files_that_cannot_be_taken_along_any_more_are_red(mail_web) -> None:
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        await page.attach(("a.txt", b"a"))
        page.lose.append(SEND)
        await page.press("send")
        await page.write(CORRECTED)
        await page.press("send")
        with session_scope(harness.factory) as session:
            (copy,) = mids_in(mail, SpecialFolder.SENT)
            session.delete(mail.item(session, copy))
        await page.press("savenew")
        assert page.status.startswith("Draft saved. 1 attachment is not there any more")
        assert [f["line"] for f in page.files] == ["a.txt— not attached"]
        await page.press("send")
        assert page.status.startswith("“a.txt” is not attached.")


# --------------------------------------------------------------------------------------------
# Another window
# --------------------------------------------------------------------------------------------


@needs_page
@pytest.mark.parametrize("pressed", ["send", "save"])
@pytest.mark.parametrize("same", [True, False], ids=["same text", "other text"])
async def test_what_another_window_sent_is_compared_with_the_panel(mail_web, same, pressed) -> None:
    """Two windows have one draft open. The second said "Message sent" of a text that was in the
    second alone."""
    harness, mail = mail_web
    async with composer(harness) as first:
        await begin(first, LETTER)
        async with composer(harness, f"draft={first.mid}") as second:
            if not same:
                await second.write(CORRECTED)
            await first.press("send")
            assert first.toasts == ["Message sent"]
            await second.press(pressed)
            if same and pressed == "send":
                assert second.toasts == ["Message sent"]
            elif not same:
                assert second.gone and second.bar == GONE
                assert second.html == CORRECTED
    assert texts(sent(mail)) == ["400"]


async def test_a_file_of_a_message_that_went_has_no_draft(mail_web) -> None:
    """The other window sent it: also to a request that the browser repeats the draft is gone. The
    page asks about the message with its next save."""
    harness, mail = mail_web
    letter = {"compose_id": secrets.token_hex(16), "to": [FAR], "body": LETTER}
    saved = await (await post(harness, SAVE, form(page=PAGE, step=1, **letter))).json()
    named = {"mid": saved["mid"], "cn": saved["cn"]}
    other = form(page="b" * 32, step=1, **named, **letter)
    assert (await (await post(harness, SEND, other)).json())["sent"]
    for step in (1, 2):
        off = {"compose_id": letter["compose_id"], "page": PAGE, "step": step, "number": 0}
        told = await post(harness, REMOVE, {**off, **named})
        assert (told.status, await told.json()) == (410, {"gone": True})
    again = form(page=PAGE, step=3, **named, **letter)
    assert (await (await post(harness, SAVE, again)).json()) == {"ok": True, "sent": True}


# --------------------------------------------------------------------------------------------
# A copy of a draft, and a message that was sent and is a draft again
# --------------------------------------------------------------------------------------------


def copied(mail: Mail, mid: int) -> int:
    """The Mac duplicates the draft: the copy has the same Message-ID."""
    with session_scope(mail.harness.factory) as session:
        item = mail.item(session, mid)
        return copy_item(session, item, item.folder).mid


@needs_page
@pytest.mark.parametrize("how", ["send", "later"])
async def test_a_copy_of_a_draft_goes_out_as_well(mail_web, how) -> None:
    """The offer went to the first customer. The copy, for the second, was "Message sent", and
    stayed in Drafts."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        await page.press("save")
        copy = copied(mail, page.mid)
        await page.press("send")
        assert page.toasts == ["Message sent"]
    async with composer(harness, f"draft={copy}") as page:
        await page.to("second@example.net", "cc")
        if how == "send":
            page.lose.append(SEND)
            await page.press("send")
            assert page.status == NO_ANSWER and len(sent(mail)) == 2
            await page.press("send")
            assert page.toasts == ["Message sent"]
        else:
            await page.schedule(tomorrow())
            assert page.toasts[0].startswith("Scheduled for")
            release(harness)
    assert stored(mail) == [] and len(sent(mail)) == 2
    assert len(set(message_ids(harness))) == 2, "a server drops a second mail with one id"


@needs_page
async def test_a_sent_mail_that_is_moved_to_drafts_can_be_sent_again(mail_web) -> None:
    """To send it to somebody else. It has a new Message-ID: a server may drop the second mail with
    one it has seen."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        await page.press("send")
    with session_scope(harness.factory) as session:
        (mid,) = mids_in(mail, SpecialFolder.SENT)
        folder = folder_by_role(session, mail.mailbox_id, SpecialFolder.DRAFTS)
        assert folder is not None
        again = move_item(session, mail.item(session, mid), folder, assign_new_mid=True).mid
    async with composer(harness, f"draft={again}") as page:
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert stored(mail) == [] and len(wires(harness)) == len(set(message_ids(harness))) == 2


async def test_a_page_that_has_the_id_of_a_message_that_went_sends_its_draft(mail_web) -> None:
    """It was opened before the copy was made, or before the update: the server gives the message
    another id, the same one when the Send is repeated."""
    harness, mail = mail_web
    compose_id = secrets.token_hex(16)
    first = form(compose_id=compose_id, to=[FAR], subject="Offer", body=LETTER)
    saved = await (await post(harness, SAVE, first)).json()
    copy = copied(mail, saved["mid"])
    gone = [*first, ("mid", str(saved["mid"])), ("cn", str(saved["cn"]))]
    assert (await (await post(harness, SEND, gone)).json()) == {"ok": True, "sent": True}
    second = form(compose_id=compose_id, mid=copy, to=[FAR], subject="Offer", body=CORRECTED)
    for _ in range(2):
        assert (await (await post(harness, SEND, second)).json()) == {"ok": True, "sent": True}
        assert texts(sent(mail)) == ["400", "500"]
    assert len(set(message_ids(harness))) == len(wires(harness)) == 2
    other = form(compose_id=compose_id, mid=copy, to=[FAR], subject="Offer", body=LETTER)
    answer = await post(harness, SEND, other)
    assert (answer.status, (await answer.json())["error"]) == (422, GONE)


# --------------------------------------------------------------------------------------------
# Send later
# --------------------------------------------------------------------------------------------


@needs_page
@pytest.mark.parametrize("next_", ["Send later", "Send", "by itself", "Close"])
@pytest.mark.parametrize("begun", ["here", "on the phone"])
@pytest.mark.parametrize("changed", [False, True], ids=["as it was", "changed"])
async def test_after_a_send_later_without_an_answer_the_page_says_that_it_waits(
    mail_web, changed, begun, next_
) -> None:
    """The message waited for its time. The page called its draft deleted and offered to save a
    second one, or held it a second time: it went twice."""
    harness, mail = mail_web
    query = f"draft={drafted(mail, *PHONE)}" if begun == "on the phone" else ""
    when = tomorrow()
    async with composer(harness, query) as page:
        if begun == "here":
            await page.to(FAR)
            await page.write(LETTER)
        page.lose.append(SCHEDULE)
        await page.schedule(when)
        assert page.refusal == "Could not schedule. Check your connection and try again."
        assert len(held_for(harness)) == 1
        if next_ != "Send later":
            await page.key("Escape", "#compose-later-when")
        if changed:
            await page.write(CORRECTED)
        if next_ == "Send later":
            await page.schedule(when)
        elif next_ == "Send":
            await page.press("send")
        elif next_ == "Close":
            await page.press("close")
            await page.choose("save")
        else:
            await page.tick(31)
        if changed:
            assert page.gone and page.html == CORRECTED and page.toasts == []
            assert page.bar.startswith("An earlier version of this message is scheduled for ")
            await page.press("send")
            assert page.status == "Choose Cancel sending or Save as New Draft first."
            await page.press("savenew")
            assert page.status == "Draft saved"
            assert texts(stored(mail)) == ["500"]
        else:
            assert page.toasts[0].startswith("Scheduled for ") and not page.open
            assert stored(mail) == []
        assert sent(mail) == [] and wires(harness) == []
    assert len(held_for(harness)) == len(mids_in(mail, SpecialFolder.OUTBOX)) == 1
    assert texts(stored(mail, SpecialFolder.OUTBOX)) == ["400"]


@needs_page
@pytest.mark.parametrize("then", ["send", "later"])
@pytest.mark.parametrize("begun", ["here", "on the phone", "forward"])
async def test_the_version_that_waits_can_be_cancelled_from_the_panel(
    mail_web, begun, then
) -> None:
    """Else both go out, the correction now and the mistake at its time. The files are those of the
    panel: one was taken off when the answer was lost."""
    harness, mail = mail_web
    query = f"draft={drafted(mail, *PHONE)}" if begun == "on the phone" else ""
    files = [(f"{n}.txt", "text/plain", n.encode()) for n in ("one", "two", "three")]
    if begun == "forward":
        original = mail.deliver(subject="Offer", text="see", attachments=files)
        query = f"forward={original}"
    async with composer(harness, query) as page:
        if begun != "on the phone":
            await page.to(FAR)
        if begun == "forward":
            await page.take_off("one.txt")
        else:
            await page.write(LETTER)
            await page.attach(*((name, content) for name, _kind, content in files[1:]))
        page.lose.append(SCHEDULE)
        await page.schedule(tomorrow())
        await page.key("Escape", "#compose-later-when")
        await page.write(CORRECTED)
        await page.take_off("two.txt")
        await page.press("send")
        assert page.bar.startswith("An earlier version of this message is scheduled for ")
        assert "Cancel sending" in page.buttons and len(held_for(harness)) == 1
        await page.press("unhold")
        assert not page.gone and page.html == CORRECTED
        assert page.status.startswith("Draft saved") and page.attached == ["three.txt"]
        assert held_for(harness) == [] and mids_in(mail, SpecialFolder.OUTBOX) == []
        (draft,) = stored(mail)
        assert draft["mid"] == page.mid and draft["files"] == ["three.txt"]
        if then == "send":
            await page.press("send")
            assert page.toasts == ["Message sent"]
        else:
            await page.schedule(tomorrow())
            assert page.toasts[0].startswith("Scheduled for ")
            release(harness)
    assert texts(sent(mail)) == ["500"] and [files_of(raw) for raw in wires(harness)] == [
        {"three.txt": b"three"}
    ]


@needs_page
@pytest.mark.parametrize("lost", [False, True])
async def test_a_version_that_has_gone_cannot_be_cancelled_any_more(mail_web, lost) -> None:
    """Its time came while the panel asked. (And a cancel whose answer is lost is made once.)"""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        await page.attach(("terms.pdf", b"terms"))
        page.lose.append(SCHEDULE)
        await page.schedule(tomorrow())
        await page.key("Escape", "#compose-later-when")
        await page.write(CORRECTED)
        await page.press("send")
        if lost:
            page.lose += [SAVE, SAVE]  # (the button takes the focus with it: a save of its own)
        else:
            release(harness)
        await page.press("unhold")
        if lost:
            assert page.status == "Could not save. Will try again."
            assert held_for(harness) == [] and texts(stored(mail)) == ["500"]
            await page.press("send")
        else:
            assert page.bar == GONE and "Cancel sending" not in page.buttons
            await page.press("savenew")
            assert page.attached == ["terms.pdf"]
            await page.press("send")
        assert page.toasts == ["Message sent"]
    assert texts(sent(mail)) == (["500"] if lost else ["400", "500"])
    assert [m["files"] for m in sent(mail)] == [["terms.pdf"]] * len(sent(mail))


@needs_page
@pytest.mark.parametrize("off", [0, 1])
async def test_of_two_files_that_look_the_same_the_one_that_was_taken_off_stays_off(
    mail_web, off
) -> None:
    """The files of the version that waits are those of the draft that it is again."""
    harness, mail = mail_web
    twins = [("scan.pdf", b"salaries"), ("scan.pdf", b"contract")]
    async with composer(harness) as page:
        await begin(page, LETTER)
        await page.attach(*twins)
        page.lose.append(SCHEDULE)
        await page.schedule(tomorrow())
        await page.key("Escape", "#compose-later-when")
        await page.take_off("scan.pdf", off)
        assert page.gone
        await page.press("unhold")
        assert page.attached == ["scan.pdf"] and len(page.files) == 1
        await page.press("send")
        assert page.toasts == ["Message sent"]
    (raw,) = wires(harness)
    assert files_of(raw) == {"scan.pdf": twins[1 - off][1]}


@needs_page
async def test_what_was_cancelled_and_changed_elsewhere_is_not_written_over(mail_web) -> None:
    """**Edit** in Scheduled, in another window, had brought it back to Drafts already."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        mid = page.mid
        page.lose.append(SCHEDULE)
        await page.schedule(tomorrow())
        await page.key("Escape", "#compose-later-when")
        await page.write(CORRECTED)
        await page.press("send")
        with session_scope(harness.factory) as session:
            row_id = session.scalars(select(OutboundMessage.id)).one()
        assert (await post(harness, f"/mail/scheduled/{row_id}/edit")).status == 303
        async with composer(harness, f"draft={mid}") as other:
            await other.write("<div>The price is 600.</div>")
            await other.press("save")
        await page.press("unhold")
        assert page.conflict and not page.gone and texts(stored(mail)) == ["600"]
        await page.press("keep")
        assert page.status == "Draft saved" and texts(stored(mail)) == ["500"]
        await page.press("send")
        assert page.toasts == ["Message sent"]
    assert texts(sent(mail)) == ["500"] and held_for(harness) == []


@needs_page
async def test_send_later_for_another_day_after_a_lost_answer_is_for_that_day(mail_web) -> None:
    """The page asked how the draft was first, was told of the first day, and closed with that."""
    harness, _mail = mail_web
    first, second = (datetime.now(UTC) + timedelta(days=n) for n in (1, 3))
    async with composer(harness) as page:
        await begin(page, LETTER)
        page.lose.append(SCHEDULE)
        await page.schedule(at(first))
        assert [f"{due:%d}" for due in held_for(harness)] == [f"{first:%d}"]
        await page.schedule(at(second))
        assert page.toasts[0].startswith("Scheduled for ") and not page.open
    assert [at(due) for due in held_for(harness)] == [at(second)]


@needs_page
async def test_a_file_taken_off_after_a_send_later_that_failed_does_not_go(
    mail_web, monkeypatch
) -> None:
    """The server had stored the forward with both files, and stopped before it held it. The page
    knew of no draft that a file could be taken from."""
    harness, mail = mail_web
    original = mail.deliver(
        subject="The offer",
        html=LETTER,
        attachments=[
            ("terms.pdf", "application/pdf", b"terms"),
            ("private.txt", "text/plain", b"private"),
        ],
    )

    def stopped(*_args, **_options) -> None:
        raise RuntimeError("stopped")

    async with composer(harness, f"forward={original}") as page:
        await page.to(FAR)
        with monkeypatch.context() as patched:
            patched.setattr(compose_routes, "schedule_draft", stopped)
            await page.schedule(tomorrow())
        assert page.open and page.later and held_for(harness) == []
        assert stored(mail)[0]["files"] == ["terms.pdf", "private.txt"]
        page.offline.append(SAVE)
        await page.key("Escape", "#compose-later-when")
        await page.take_off("private.txt")
        await page.schedule(tomorrow())
        assert page.toasts[0].startswith("Scheduled for ") and not page.open
    release(harness)
    (raw,) = wires(harness)
    assert files_of(raw) == {"terms.pdf": b"terms"}


@needs_page
@pytest.mark.parametrize("begun", ["here", "on the phone"])
async def test_a_message_that_waited_and_has_gone_is_known_too(mail_web, begun) -> None:
    """The page was asleep until after its time."""
    harness, mail = mail_web
    query = f"draft={drafted(mail, *PHONE)}" if begun == "on the phone" else ""
    async with composer(harness, query) as page:
        if begun == "here":
            await page.to(FAR)
            await page.write(LETTER)
        page.lose.append(SCHEDULE)
        await page.schedule(tomorrow())
        release(harness)
        await page.schedule(tomorrow())
        assert page.toasts == ["Not scheduled: the message was sent already"] and not page.open
    assert texts(sent(mail)) == ["400"] and len(wires(harness)) == 1
    assert mids_in(mail, SpecialFolder.OUTBOX) == stored(mail) == []


@needs_page
async def test_dont_save_says_that_the_message_waits_all_the_same(mail_web) -> None:
    """The answer to Send later was lost, and the user gave the message up: it was not thrown away,
    and nothing said that it would go out."""
    harness, mail = mail_web
    async with composer(harness) as page:
        await begin(page, LETTER)
        page.lose.append(SCHEDULE)
        await page.schedule(tomorrow())
        await page.key("Escape", "#compose-later-when")
        await page.press("close")
        await page.choose("discard")
        assert not page.open
        assert page.toasts[0].startswith("The message is scheduled for ")
    assert len(held_for(harness)) == 1


def at(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M")


async def test_a_second_send_later_moves_the_time(mail_web) -> None:
    """Pressed again with another time, by somebody who was told that it had not worked: the answer
    named the first time, and that was the one it went at."""
    harness, mail = mail_web
    first = (datetime.now(UTC) + timedelta(days=1)).replace(second=0, microsecond=0)
    second = first + timedelta(hours=3)
    letter = {"to": [FAR], "subject": "Offer", "body": LETTER}
    one = await (await post(harness, SCHEDULE, form(when=at(first), **letter))).json()
    assert one["scheduled"] and held_for(harness) == [first]
    two = await (await post(harness, SCHEDULE, form(when=at(second), **letter))).json()
    assert two["scheduled"] and two["when"] != one["when"]
    assert held_for(harness) == [second] and len(mids_in(mail, SpecialFolder.OUTBOX)) == 1
    other = await post(harness, SCHEDULE, form(when=at(first), **{**letter, "body": CORRECTED}))
    answer = await other.json()
    assert other.status == 422 and answer["error"] == (
        f"An earlier version of this message is scheduled for {two['when']}."
    )
    assert held_for(harness) == [second] and stored(mail) == []


async def test_a_message_that_went_is_not_scheduled(mail_web) -> None:
    harness, mail = mail_web
    letter = {"to": [FAR], "subject": "Offer", "body": LETTER}
    assert (await post(harness, SEND, form(**letter))).status == 200
    again = await post(harness, SCHEDULE, form(when=tomorrow(), **letter))
    assert again.status == 422
    assert (await again.json()) == {"error": "This message was sent already.", "sent": True}
    assert held_for(harness) == [] and stored(mail) == []


@pytest.mark.parametrize("path", [SAVE, SEND])
async def test_a_page_from_before_the_update_is_told_that_a_draft_that_waits_is_gone(
    mail_web, path
) -> None:
    """It knows no other answer. What it then saves as a new draft is one, and goes out."""
    harness, mail = mail_web
    letter = {"to": [FAR], "subject": "Offer", "body": LETTER}
    saved = await (await post(harness, SAVE, form(**letter))).json()
    named = {"mid": saved["mid"], "cn": saved["cn"]}
    assert (await post(harness, SCHEDULE, form(when=tomorrow(), **named, **letter))).status == 200
    told = await post(harness, path, form(**named, **letter))
    assert (told.status, await told.json()) == (410, {"gone": True})
    new = await (await post(harness, path, form(**letter))).json()
    if path == SAVE:
        assert stored(mail)[0]["mid"] == new["mid"] != saved["mid"]
        new = await (await post(harness, SEND, form(mid=new["mid"], cn=new["cn"], **letter))).json()
    assert new == {"ok": True, "sent": True} and len(wires(harness)) == 1
    known = await post(harness, path, form(page=PAGE, step=1, **named, **letter))
    assert (await known.json())["scheduled"], "a page of today is told"


# --------------------------------------------------------------------------------------------
# What counts as the same
# --------------------------------------------------------------------------------------------

BODIES = {
    "blanks": ("<div>a&nbsp; b</div><div><br></div>", "<div>a&nbsp; b</div><div><br></div>"),
    "beyond ASCII": ("<div>Grüße 照片 &amp; é 😀</div>", "<div>Grüße 照片 &amp; é 😀</div>"),
    "a long line": (f"<div>{'word ' * 400}</div>", f"<div>{'word ' * 400}</div>"),
    "a quotation": (
        '<div>Yes.</div><blockquote type="cite"><div>Noon?</div></blockquote>',
        '<div>Yes.</div><blockquote type="cite"><div>Noon?</div></blockquote>',
    ),
}


@pytest.mark.parametrize("which", BODIES)
async def test_a_repeated_send_of_any_text_is_known(mail_web, which) -> None:
    harness, mail = mail_web
    first, second = BODIES[which]
    people = {"to": ["Zoë <Far@Example.invalid>"], "cc": ["ann@bücher.example"], "bcc": [FAR]}
    letter = {"subject": "Grüße:  zwei   Leerzeichen", **people}
    for body in (first, second):
        answer = await post(harness, SEND, form(body=body, **letter))
        assert (await answer.json()) == {"ok": True, "sent": True}
    changed = {
        "text": {"body": first + "<div>PS</div>", **letter},
        "subject": {"body": first, **letter, "subject": "Grüße"},
        "blind copy": {"body": first, **letter, "bcc": []},
        "copy to somebody else": {"body": first, **letter, "cc": ["bob@example.net"]},
    }
    for what, fields in changed.items():
        answer = await post(harness, SEND, form(**fields))
        assert (answer.status, (await answer.json()).get("error")) == (422, GONE), what
        late = await (await post(harness, SAVE, form(**fields))).json()
        assert late["sent"] and late["earlier"]["mid"] == mids_in(mail, SpecialFolder.SENT)[0], what
    assert len(wires(harness)) == 1 and stored(mail) == []
