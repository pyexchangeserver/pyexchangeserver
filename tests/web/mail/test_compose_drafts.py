"""Drafts begun with another program, on a phone or a Mac, and finished in webmail: what goes out is
what the panel showed. A signed or encrypted one goes out as it was made when nothing was changed.

Most tests drive the shipped ``compose.js`` on the panel the server sent (``composer.py``)."""

from __future__ import annotations

import json
import secrets
from email import message_from_bytes
from email.message import Message
from email.policy import default as default_policy
from typing import Any

import pytest
from sqlalchemy import select

from pyexchangeserver.content.mime import part_text
from pyexchangeserver.content.textconv import html_to_text
from pyexchangeserver.scheduledsend import now_utc, release_steps
from pyexchangeserver.slotsteps import run_blocking
from pyexchangeserver.store import (
    Mailbox,
    OutboundMessage,
    SpecialFolder,
    User,
    add_alias,
    delete_item,
    session_scope,
    set_delegate,
    update_item,
)

from ..harness import WebHarness
from ..jsrunner import NO_RUNTIME, NODE
from .composer import REMOVE, SAVE, SCHEDULE, SEND, Composer, composer
from .helpers import Mail, tomorrow
from .test_compose import _upload, form, post
from .test_compose_answers import files_of, part, wires
from .test_compose_page import FAR, sent, stored

needs_page = pytest.mark.skipif(NODE is None, reason=NO_RUNTIME)

# --------------------------------------------------------------------------------------------
# Signed and encrypted drafts
# --------------------------------------------------------------------------------------------

SIGNED_NOTICE = (
    "This message was signed on another device. If you change it here, the signature is removed."
)
SEALED_NOTICE = "This message is encrypted. You can send it as it is, but not change it here."
LETTER = "<html><body><p>The price is <b>400</b>.</p></body></html>"
SIGNATURE = part(
    'application/pkcs7-signature; name="smime.p7s"',
    b"the signature",
    'Content-Disposition: attachment; filename="smime.p7s"',
)
PGP_SIGNATURE = b"Content-Type: application/pgp-signature\r\n\r\n-----BEGIN PGP SIGNATURE-----\r\n"


def boxed(kind: str, *parts: bytes) -> tuple[str, bytes]:
    """The Content-Type and the body of a multipart."""
    return f'{kind}; boundary="B"', b"".join(b"--B\r\n" + p + b"\r\n" for p in parts) + b"--B--\r\n"


HTML_TEXT = b"Content-Type: text/html; charset=utf-8\r\n\r\n" + LETTER.encode() + b"\r\n"
PLAIN_TEXT = b"Content-Type: text/plain; charset=utf-8\r\n\r\nThe price is 400.\r\n"
SMIME = 'multipart/signed; protocol="application/pkcs7-signature"; micalg=sha-256'
PGP = 'multipart/signed; protocol="application/pgp-signature"; micalg=pgp-sha256'

SIGNED = {
    "html": boxed(SMIME, HTML_TEXT, SIGNATURE),
    "plain text": boxed(SMIME, PLAIN_TEXT, SIGNATURE),
    "PGP": boxed(PGP, HTML_TEXT, PGP_SIGNATURE),
}
SEALED = {
    "S/MIME": (
        'application/pkcs7-mime; smime-type=enveloped-data; name="smime.p7m"',
        b"MIAGCSqGSIb3DQEHA6CAMIACAQAxggFK\r\n",
    ),
    "PGP": boxed(
        'multipart/encrypted; protocol="application/pgp-encrypted"',
        b"Content-Type: application/pgp-encrypted\r\n\r\nVersion: 1\r\n",
        b'Content-Type: application/octet-stream; name="encrypted.asc"\r\n\r\n-----BEGIN PGP\r\n',
    ),
}


PICTURE = part(
    'image/png; name="house.png"',
    b"the picture",
    'Content-Disposition: inline; filename="house.png"',
    "Content-Id: <house@phone.example>",
)
SHOWN = b'Content-Type: text/html\r\n\r\n<p>The house:</p><img src="cid:house@phone.example">\r\n'
WITH_PICTURE = (
    b'Content-Type: multipart/related; boundary="R"\r\n\r\n--R\r\n'
    + SHOWN
    + b"--R\r\n"
    + PICTURE
    + b"--R--\r\n"
)


def drafted(mail: Mail, kind: str, body: bytes, **headers: str | None) -> int:
    """A draft another program saved, with a message of that type; its ``mid``."""
    fields = {
        "From": "Alice <alice@example.invalid>",
        "To": f"Far <{FAR}>",
        "Subject": "Offer",
        "Date": "Mon, 06 Jul 2026 10:00:00 +0000",
        "Message-ID": "<offer@phone.example>",
        "MIME-Version": "1.0",
        "Content-Type": kind,
        **headers,
    }
    if kind.startswith("application/"):
        fields["Content-Transfer-Encoding"] = "base64"
    head = "".join(f"{n}: {value}\r\n" for n, value in fields.items() if value).encode()
    return mail.deliver(head + b"\r\n" + body, role=SpecialFolder.DRAFTS)


def release(harness: WebHarness) -> None:
    """The time of the message that waits has come."""
    waiting = select(OutboundMessage).where(OutboundMessage.state == "scheduled")
    with session_scope(harness.factory) as session:
        held = session.scalars(waiting).one()
        row, due = held.id, held.next_attempt_at
    assert due is not None and due > now_utc()
    steps = release_steps(harness.factory, harness.factory, row, now=due)
    assert run_blocking(steps) == "sent"


async def finish(page: Composer, how: str, harness: WebHarness) -> None:
    """Send, or Send later and the time comes."""
    if how == "Send":
        await page.press("send")
        assert page.toasts == ["Message sent"], page.status
    else:
        await page.schedule(tomorrow())
        assert page.toasts[0].startswith("Scheduled for"), page.refusal
        release(harness)


def texts_of(raw: bytes) -> set[str]:
    """What the text parts of a message say, each once."""
    return {
        " ".join(html_to_text(part_text(part)).split())
        for part in message_from_bytes(raw, policy=default_policy).walk()
        if part.get_content_maintype() == "text" and not part.get_filename()
    }


def wire_of(harness: WebHarness) -> tuple[Message, bytes]:
    """The one message on its way, and its body as it is written."""
    (raw,) = wires(harness)
    return message_from_bytes(raw), raw.partition(b"\r\n\r\n")[2]


HOW = pytest.mark.parametrize("how", ["Send", "Send later"])


@needs_page
@HOW
@pytest.mark.parametrize("which", SIGNED)
async def test_a_signed_draft_goes_out_as_it_was_signed(mail_web, which, how) -> None:
    """Webmail wrote a plain text beside the HTML that was signed: the mail came with a signature
    that is not good."""
    harness, mail = mail_web
    kind, body = SIGNED[which]
    async with composer(harness, f"draft={drafted(mail, kind, body)}") as page:
        assert page.notice == SIGNED_NOTICE and page.files == []
        await finish(page, how, harness)
    wire, as_sent = wire_of(harness)
    assert wire["Content-Type"] == kind and as_sent == body
    assert [m["subject"] for m in sent(mail)] == ["Offer"] and stored(mail) == []


CHANGES: dict[str, Any] = {
    "text": {"text": "The price is 500."},
    "subject": {"subject": "Offer 2"},
    "people": {"to": [FAR, "carol@example.net"]},
    "file": {"files": {"terms.pdf": b"%PDF"}},
}


@needs_page
@HOW
@pytest.mark.parametrize("what", CHANGES)
@pytest.mark.parametrize("which", SIGNED)
async def test_what_is_changed_in_a_signed_draft_is_what_goes(mail_web, which, what, how) -> None:
    """The mail went out as it had been signed, without a word that the changes were not in it. Now
    it is an ordinary message, as when a phone changes such a draft."""
    harness, mail = mail_web
    async with composer(harness, f"draft={drafted(mail, *SIGNED[which])}") as page:
        if what == "text":
            await page.write("<div>The price is 500.</div>")
        elif what == "subject":
            await page.subject("Offer 2")
        elif what == "people":
            await page.to("carol@example.net")
        else:
            await page.attach(("terms.pdf", b"%PDF"), kind="application/pdf")
            assert page.attached == ["terms.pdf"], page.files
        await finish(page, how, harness)
    changed: Any = {"text": "The price is 400.", "subject": "Offer", "to": [FAR], "files": {}}
    changed |= CHANGES[what]
    wire, _ = wire_of(harness)
    assert wire["Subject"] == changed["subject"]
    kinds = [p.get_content_type() for p in wire.walk()]
    assert "multipart/signed" not in kinds and not [k for k in kinds if "signature" in k]
    assert files_of(wires(harness)[0]) == changed["files"]
    assert texts_of(wires(harness)[0]) == {changed["text"]}
    (copy,) = sent(mail)
    assert sorted(copy["to"]) == sorted(changed["to"]) and copy["files"] == list(changed["files"])


@needs_page
async def test_a_signed_draft_that_was_changed_is_an_ordinary_draft(mail_web) -> None:
    """It says nothing of a signature when it is opened again, and its headers are what they
    were."""
    harness, mail = mail_web
    mid = drafted(mail, *SIGNED["html"], **{"X-Mailer": "Phone Mail", "Importance": "high"})
    async with composer(harness, f"draft={mid}") as page:
        await page.write("<div>The price is 500.</div>")
        await page.press("save")
        assert page.status == "Draft saved"
    with session_scope(harness.factory) as session:
        item = mail.item(session, mid)
        assert item.attachments == [] and item.internet_message_id == "<offer@phone.example>"
        raw = bytes(item.mime_blob or b"")
    stored_as = message_from_bytes(raw)
    assert stored_as.get_content_type() == "text/html" and b"500" in raw and b"400" not in raw
    assert [stored_as[name] for name in ("X-Mailer", "Importance")] == ["Phone Mail", "high"]
    async with composer(harness, f"draft={mid}") as page:
        assert page.notice == "" and "500" in page.html


@needs_page
@HOW
@pytest.mark.parametrize("which", SEALED)
async def test_an_encrypted_draft_can_be_sent_and_not_changed(mail_web, which, how) -> None:
    """The panel took every change, said "Draft saved", and the message went as it had been."""
    harness, mail = mail_web
    kind, body = SEALED[which]
    mid = drafted(mail, kind, body)
    async with composer(harness, f"draft={mid}") as page:
        assert page.notice == SEALED_NOTICE and not page.writable
        assert page.chips["to"] == ["Far"]
        offered = set(page.buttons)
        assert not {"Attach a file", "Format", "Undo", "Redo", "Remove Far"} & offered
        assert not [name for name in offered if name.startswith("Remove")]
        assert {"Close", "Send later", "Send"} <= offered
        await finish(page, how, harness)
    wire, as_sent = wire_of(harness)
    assert wire["Content-Type"] == kind and as_sent == body
    assert stored(mail) == [] and [m["to"] for m in sent(mail)] == [[FAR]]


@needs_page
async def test_the_panel_of_an_encrypted_draft_never_writes_over_it(mail_web) -> None:
    """It holds none of the text, so it must not be able to put what it holds in place of what is
    there: also when the draft was changed or deleted on the phone meanwhile."""
    harness, mail = mail_web
    mid = drafted(mail, *SEALED["S/MIME"])
    async with composer(harness, f"draft={mid}") as page:
        with session_scope(harness.factory) as session:
            update_item(session, mail.item(session, mid), subject="Offer, last version")
        await page.press("send")
        assert page.conflict and "Keep mine" not in page.buttons and "Reload" in page.buttons
        assert page.status == ""
        await page.press("send")
        assert page.status == "Choose Reload first."
        await page.press("close")
        assert not page.open and not page.question
    async with composer(harness, f"draft={mid}") as page:
        with session_scope(harness.factory) as session:
            delete_item(session, mail.item(session, mid))
        await page.press("send")
        assert page.gone and "Save as New Draft" not in page.buttons
        await page.press("send")
        assert page.status == "This draft was deleted elsewhere."
        await page.press("close")
        assert not page.open and not page.question
    assert [m["subject"] for m in stored(mail)] == [] and wires(harness) == []


def posted(mail: Mail, mid: int, **changed: Any) -> list[tuple[str, str]]:
    """What a page from before the update posts for the draft: it does not say whether anything was
    changed."""
    with session_scope(mail.harness.factory) as session:
        cn = mail.item(session, mid).change_number
    fields = {"mid": mid, "cn": cn, "to": [f"Far <{FAR}>"], "subject": "Offer", **changed}
    return form(compose_id=secrets.token_hex(16), **fields)


@pytest.mark.parametrize("which", SIGNED)
async def test_a_page_from_before_the_update_sends_a_signed_draft_as_it_is(mail_web, which) -> None:
    """What it posts is compared with what is stored."""
    harness, mail = mail_web
    kind, body = SIGNED[which]
    text = "<div>The price is <b>400</b>.<br></div>"
    fields = posted(mail, drafted(mail, kind, body), body=text)
    assert (await post(harness, SEND, fields)).status == 200
    wire, as_sent = wire_of(harness)
    assert wire["Content-Type"] == kind and as_sent == body


@pytest.mark.parametrize("what", ["text", "subject", "people", "sender", "file"])
async def test_a_page_from_before_the_update_changes_a_signed_draft(mail_web, what) -> None:
    harness, mail = mail_web
    with session_scope(harness.factory) as session:
        add_alias(session, session.get_one(User, mail.user_id), "sales@example.invalid")
    mid = drafted(mail, *SIGNED["html"])
    changed = {
        "text": {"body": "<div>The price is 500.</div>"},
        "subject": {"subject": "Offer 2"},
        "people": {"bcc": ["carol@example.net"]},
        "sender": {"from": "sales@example.invalid"},
        "file": {},
    }[what]
    if what == "file":
        upload = await _upload(harness, mid, None, "terms.pdf", b"%PDF")
        assert [a["name"] for a in (await upload.json())["attachments"]] == ["terms.pdf"]
    fields = posted(mail, mid, **{"body": "<div>The price is 400.</div>", **changed})
    assert (await post(harness, SEND, fields)).status == 200
    wire, _ = wire_of(harness)
    assert "multipart/signed" not in [p.get_content_type() for p in wire.walk()]


async def test_an_encrypted_draft_refuses_every_change(mail_web) -> None:
    """Whoever asks: a page from before the update offers to change it."""
    harness, mail = mail_web
    mid = drafted(mail, *SEALED["PGP"])
    with session_scope(harness.factory) as session:
        before = bytes(mail.item(session, mid).mime_blob or b"")
    for path in (SAVE, SEND, SCHEDULE):
        fields = posted(mail, mid, body="<div>New text</div>", when=tomorrow())
        answer = await post(harness, path, fields)
        assert (answer.status, (await answer.json())["error"]) == (422, SEALED_NOTICE), path
    off = {"mid": mid, "number": 1}
    for answer in (
        await _upload(harness, mid, None, "terms.pdf", b"%PDF"),
        await post(harness, REMOVE, off),
    ):
        assert (answer.status, (await answer.json())["error"]) == (422, SEALED_NOTICE)
    with session_scope(harness.factory) as session:
        assert bytes(mail.item(session, mid).mime_blob or b"") == before
    assert wires(harness) == []


async def test_nothing_was_changed_is_true_of_one_state_of_the_draft(mail_web) -> None:
    """The page says it of the draft with the change number it names. Where that is another by now,
    or the user chose to put the panel's text over it, the text is looked at."""
    harness, mail = mail_web
    mid = drafted(mail, "text/html; charset=utf-8", LETTER.encode())
    text = {"body": "<div>The price is 500.</div>", "unchanged": "1"}
    old = posted(mail, mid, **text)
    with session_scope(harness.factory) as session:
        update_item(session, mail.item(session, mid), subject="Offer 2")
    assert (await post(harness, SAVE, old)).status == 409
    for fields in ([*old, ("force", "1")], posted(mail, mid, **{**text, "cn": ""})):
        assert (await post(harness, SAVE, fields)).status == 200
        assert "500" in stored(mail)[0]["body"] and stored(mail)[0]["subject"] == "Offer"


@pytest.mark.parametrize("path", [SAVE, SEND])
async def test_nobody_gets_an_unchanged_draft_who_is_not_in_the_panel(mail_web, path) -> None:
    """A page that is wrong about it cannot send the draft to somebody who was taken off, or leave
    somebody out who was added."""
    harness, mail = mail_web
    mid = drafted(mail, "text/html; charset=utf-8", LETTER.encode())
    others = {"to": ["carol@example.net"], "bcc": ["dan@example.net"], "unchanged": "1"}
    answer = await post(harness, path, posted(mail, mid, **others))
    assert answer.status == 200 and (await answer.json())["ok"]
    if path == SEND:
        with session_scope(harness.factory) as session:
            (row,) = session.scalars(select(OutboundMessage)).all()
            assert sorted(json.loads(row.envelope_to)) == ["carol@example.net", "dan@example.net"]
    else:
        assert stored(mail)[0]["to"] == ["carol@example.net"]


# --------------------------------------------------------------------------------------------
# Who a draft is from
# --------------------------------------------------------------------------------------------

#: The From of a draft that is not what the panel shows, "Alice Example <alice@example.invalid>".
SENDERS = {
    "an alias that was taken away": "Alice <old@example.invalid>",
    "another account of the program": "Alice <alice@other.example>",
    "somebody whose mail is used again": "Ann <ann@sender.example>",
    "nobody": None,
    "the address without the name": "alice@example.invalid",
    "a name that was corrected since": "Alice Exmaple <alice@example.invalid>",
}
AS_SHOWN = "Alice Example <alice@example.invalid>"


def named(mail: Mail) -> None:
    with session_scope(mail.harness.factory) as session:
        user = session.get(User, mail.user_id)
        assert user is not None
        user.display_name = "Alice Example"


@needs_page
@HOW
@pytest.mark.parametrize("lost", [False, True], ids=["", "the first answer is lost"])
@pytest.mark.parametrize("whose", SENDERS)
async def test_a_draft_goes_from_the_sender_the_panel_shows(mail_web, whose, lost, how) -> None:
    """Nothing was changed, so it was to go as it is stored: "Scheduled for ...", and when its time
    came it was refused for its sender. One that went at once came without the name."""
    harness, mail = mail_web
    named(mail)
    mid = drafted(mail, "text/html; charset=utf-8", LETTER.encode(), From=SENDERS[whose])
    async with composer(harness, f"draft={mid}") as page:
        if lost:
            page.lose.append(SEND if how == "Send" else SCHEDULE)
            await (page.press("send") if how == "Send" else page.schedule(tomorrow()))
            assert page.open and not page.gone
        await finish(page, how, harness)
    wire, _ = wire_of(harness)
    assert (wire["From"], wire["Sender"]) == (AS_SHOWN, None)
    assert texts_of(wires(harness)[0]) == {"The price is 400."}
    assert len(sent(mail)) == 1 and stored(mail) == []


@needs_page
async def test_a_draft_in_the_name_of_a_colleague_goes_from_the_sender_the_panel_shows(
    mail_web,
) -> None:
    """Alice may send for Bob, but not from webmail, which offers her own addresses alone."""
    harness, mail = mail_web
    named(mail)
    bob = harness.add_user("bob@example.invalid")
    with session_scope(harness.factory) as session:
        mailbox, alice = session.get(Mailbox, bob.mailbox_id), session.get(User, mail.user_id)
        assert mailbox is not None and alice is not None
        set_delegate(session, mailbox, alice, can_send_on_behalf=True)
    mid = drafted(mail, "text/html", LETTER.encode(), From="Bob <bob@example.invalid>")
    async with composer(harness, f"draft={mid}") as page:
        await finish(page, "Send", harness)
    wire, _ = wire_of(harness)
    assert (wire["From"], wire["Sender"]) == (AS_SHOWN, None)


@needs_page
@HOW
@pytest.mark.parametrize("whose", [*SENDERS, "a program beside the user", "two people"])
@pytest.mark.parametrize("which", ["a phone's", "signed", "encrypted"])
async def test_a_draft_keeps_all_but_its_sender(mail_web, which, whose, how) -> None:
    """The iPhone writes the address without the name. A draft with photos in its text was written
    anew for that, and they came as files below it. A signed text keeps its signature."""
    harness, mail = mail_web
    named(mail)
    kind, body = {
        "a phone's": boxed("multipart/alternative", PLAIN_TEXT, WITH_PICTURE),
        "signed": SIGNED["html"],
        "encrypted": SEALED["S/MIME"],
    }[which]
    sender: dict[str, str | None] = {"From": SENDERS.get(whose, "Alice <alice@example.invalid>")}
    if whose == "a program beside the user":
        sender["Sender"] = "Robot <robot@program.example>"
    elif whose == "two people":
        sender["From"] = "Alice <alice@example.invalid>, Ann <ann@sender.example>"
    mid = drafted(mail, kind, body, **sender)
    async with composer(harness, f"draft={mid}") as page:
        await finish(page, how, harness)
    wire, as_sent = wire_of(harness)
    assert (wire["From"], wire["Sender"], wire["Subject"]) == (AS_SHOWN, None, "Offer")
    assert wire["Content-Type"] == kind and as_sent == body
    assert [m["to"] for m in sent(mail)] == [[FAR]] and stored(mail) == []


@needs_page
@HOW
@pytest.mark.parametrize("which", ["a phone's", "signed"])
@pytest.mark.parametrize("lost", ["the save", "two saves", "the save and the Send", "the Send"])
async def test_a_draft_keeps_all_but_its_sender_on_a_broken_line(
    mail_web, which, lost, how
) -> None:
    """The server had written the sender into the draft, and the answer that said so was lost. The
    page came with the change number from before: its draft was written anew from the panel, and
    the photos in its text came as files below it."""
    harness, mail = mail_web
    named(mail)
    phone = boxed("multipart/alternative", PLAIN_TEXT, WITH_PICTURE)
    kind, body = phone if which == "a phone's" else SIGNED["html"]
    mid = drafted(mail, kind, body, From="alice@example.invalid")
    async with composer(harness, f"draft={mid}") as page:
        if lost != "the Send":
            page.offline.append(SEND)
            await page.press("send")  # (it does not arrive: the page asks what became of it)
            for _ in range(2 if lost == "two saves" else 1):
                page.lose.append(SAVE)
                await page.press("send")
                assert page.open and SAVE not in page.lose
        if "Send" in lost:
            page.lose.append(SEND if how == "Send" else SCHEDULE)
            await (page.press("send") if how == "Send" else page.schedule(tomorrow()))
            assert page.open and page.lose == []
        await finish(page, how, harness)
    wire, as_sent = wire_of(harness)
    assert wire["From"] == AS_SHOWN and wire["Content-Type"] == kind and as_sent == body
    assert len(sent(mail)) == 1 and stored(mail) == []


async def test_only_the_sender_of_an_unchanged_draft_is_written(mail_web) -> None:
    """A Send or a Send later begins with a save, which writes it into the draft: every other
    device sees the draft as it was."""
    harness, mail = mail_web
    named(mail)
    kind, body = boxed("multipart/alternative", PLAIN_TEXT, WITH_PICTURE)
    others = {"Cc": "ben@example.net", "Reply-To": "Desk <desk@example.net>", "X-Mailer": "Phone"}
    mid = drafted(mail, kind, body, From="alice@example.invalid", **others)

    def as_stored() -> tuple[Any, bytes]:
        with session_scope(harness.factory) as session:
            item = mail.item(session, mid)
            raw = bytes(item.mime_blob or b"")
            assert item.size == len(raw)
            texts = (item.subject, item.body, item.native_body_type, item.body_preview)
            files = [(a.name, a.content_id, a.is_inline, a.content) for a in item.attachments]
            people = {
                (int(r.recipient_type), r.email_address, r.display_name) for r in item.recipients
            }
            return (texts, files, people), raw

    async def save() -> None:
        fields = posted(
            mail, mid, cc=["ben@example.net"], unchanged="1", body="<div>As shown</div>"
        )
        assert (await post(harness, SAVE, fields)).status == 200

    (texts, files, people), raw = as_stored()
    await save()
    (texts_now, files_now, people_now), raw_now = as_stored()
    assert (texts_now, files_now) == (texts, files)
    alice = (0, "alice@example.invalid")
    assert (*alice, "") in people
    assert people_now == people - {(*alice, "")} | {(*alice, "Alice Example")}
    was, now = message_from_bytes(raw), message_from_bytes(raw_now)
    assert now["From"] == AS_SHOWN and raw_now.partition(b"\r\n\r\n")[2] == body
    del was["From"], now["From"]
    assert now.items() == was.items()
    await save()  # (and there is nothing to write any more)
    assert as_stored()[1] == raw_now


# --------------------------------------------------------------------------------------------
# Any other draft
# --------------------------------------------------------------------------------------------

OTHERS = {
    "both texts": boxed("multipart/alternative", PLAIN_TEXT, HTML_TEXT),
    "a picture between texts": boxed("multipart/mixed", SHOWN, PICTURE, HTML_TEXT),
    "plain text": ("text/plain; charset=utf-8", b"The price is 400.\r\n"),
}


@needs_page
@HOW
@pytest.mark.parametrize("which", OTHERS)
async def test_a_draft_in_which_nothing_is_changed_goes_as_it_was_written(
    mail_web, which, how
) -> None:
    """Opened to be read once more, and sent. A picture stands where it stood in the text, though
    the editor cannot show it."""
    harness, mail = mail_web
    kind, body = OTHERS[which]
    async with composer(harness, f"draft={drafted(mail, kind, body)}") as page:
        assert page.notice == ""
        assert page.attached == (["house.png"] if "picture" in which else [])
        await finish(page, how, harness)
    wire, as_sent = wire_of(harness)
    assert str(wire["Message-ID"]).startswith("<web.") and "Jul 2026" not in wire["Date"]
    if which == "a picture between texts":  # (its first text is given its plain text)
        assert [p.get_content_type() for p in wire.walk()] == [
            "multipart/mixed",
            "multipart/alternative",
            "text/plain",
            "text/html",
            "image/png",
            "text/html",
        ]
        (picture,) = [p for p in wire.walk() if p.get_content_type() == "image/png"]
        assert picture["Content-ID"] == "<house@phone.example>"
        assert picture.get_content_disposition() == "inline"
    else:
        assert wire["Content-Type"] == kind and as_sent == body


#: What the servers on its way wrote into a mail, and what a mailing list did.
TRACES = {
    "Return-Path": "<walkers-bounces@list.example>",
    "Received": "from list.example by mx.example.invalid; Mon, 06 Jul 2026 10:01:00 +0000",
    "Authentication-Results": "mx.example.invalid; dkim=pass header.d=example.invalid",
    "DKIM-Signature": "v=1; a=rsa-sha256; d=example.invalid; s=k; h=from; bh=AA==; b=AA==",
    "ARC-Seal": "i=1; a=rsa-sha256; d=list.example; s=k; cv=none; b=AA==",
    "X-Spam-Status": "Yes, score=9.10 required=6.00",
    "X-Spam-Score": "9.10",
    "List-Id": "<walkers.list.example>",
}


NESTED = b"From: Zoe <zoe@remote.example>\r\nSubject: Inner\r\n\r\nHello, " + b"and so on, " * 200
AGAIN = {
    "with a picture": boxed("multipart/alternative", PLAIN_TEXT, WITH_PICTURE),
    "signed": SIGNED["html"],
    "with a mail in it": boxed(
        "multipart/mixed", PLAIN_TEXT, b"Content-Type: message/rfc822\r\n\r\n" + NESTED + b"\r\n"
    ),
    "the report of a bounce": boxed(
        "multipart/report; report-type=delivery-status",
        PLAIN_TEXT,
        b"Content-Type: message/delivery-status\r\n\r\nReporting-MTA: dns; mx.example\r\n\r\n"
        b"Final-Recipient: rfc822; ann@sender.example\r\nAction: failed\r\n",
    ),
}


@needs_page
@HOW
@pytest.mark.parametrize("which", AGAIN)
@pytest.mark.parametrize("whose", ["alice@example.invalid", "Ann <ann@sender.example>"])
async def test_a_mail_that_is_used_again_does_not_say_how_it_came(
    mail_web, whose, which, how
) -> None:
    """A mail that was received, moved to Drafts on the Mac and sent from webmail: the marks of its
    first way are not those of this one. All else of it is as it was."""
    harness, mail = mail_web
    named(mail)
    kind, body = AGAIN[which]
    mid = drafted(mail, kind, body, From=whose, **TRACES)
    async with composer(harness, f"draft={mid}") as page:
        await finish(page, how, harness)
    wire, as_sent = wire_of(harness)
    assert wire["From"] == AS_SHOWN and [name for name in TRACES if wire[name]] == ["List-Id"]
    assert wire["Content-Type"] == kind and as_sent == body


@needs_page
@HOW
async def test_nor_does_it_when_somebody_is_added(mail_web, how) -> None:
    """A mail that was received is addressed to the user: who sends it on puts others into To."""
    harness, mail = mail_web
    kind, body = AGAIN["with a picture"]
    mid = drafted(mail, kind, body, **TRACES)
    async with composer(harness, f"draft={mid}") as page:
        await page.to("carol@example.net")
        await finish(page, how, harness)
    wire, _ = wire_of(harness)
    assert [name for name in TRACES if wire[name]] == ["List-Id"]


@needs_page
@HOW
async def test_a_web_page_that_is_used_again_does_not_say_how_it_came(mail_web, how) -> None:
    """One without a plain text is given it on its way out."""
    harness, mail = mail_web
    named(mail)
    mid = drafted(mail, "text/html", LETTER.encode(), From="alice@example.invalid", **TRACES)
    async with composer(harness, f"draft={mid}") as page:
        await finish(page, how, harness)
    wire, _ = wire_of(harness)
    assert wire["From"] == AS_SHOWN and [name for name in TRACES if wire[name]] == ["List-Id"]
    assert [p.get_content_type() for p in wire.walk()] == [
        "multipart/alternative",
        "text/plain",
        "text/html",
    ]


LONG = "A chair for the garden, and a table. " * 40
UNREADABLE = {
    "plain text in one line": ("text/plain; charset=utf-8", LONG.encode() + b"\r\n"),
    "HTML in one line": boxed(
        "multipart/alternative",
        b"Content-Type: text/plain\r\n\r\nA chair\r\n",
        b"Content-Type: text/html\r\n\r\n<p>" + LONG.encode() + b"</p>\r\n",
    ),
    "no word about the charset": ("text/plain", "Sch\u00f6ne Gr\u00fc\u00dfe\r\n".encode()),
}


@needs_page
@HOW
@pytest.mark.parametrize("which", UNREADABLE)
async def test_a_draft_that_no_server_has_to_take_is_written_anew(mail_web, which, how) -> None:
    """Some programs write a text in one line, or do not say how its letters are written. "Message
    sent", and the other side refused the mail, or showed "Sch??ne"."""
    harness, mail = mail_web
    async with composer(harness, f"draft={drafted(mail, *UNREADABLE[which])}") as page:
        await finish(page, how, harness)
    (raw,) = wires(harness)
    assert max(len(line) for line in raw.split(b"\r\n")) <= 998
    said = [p for p in message_from_bytes(raw).walk() if p.get_content_maintype() == "text"]
    assert {p.get_content_charset() for p in said} == {"utf-8"}
    expected = "Sch\u00f6ne Gr\u00fc\u00dfe" if "charset" in which else LONG.strip()
    assert expected in texts_of(raw)
    assert [m["subject"] for m in sent(mail)] == ["Offer"] and stored(mail) == []
