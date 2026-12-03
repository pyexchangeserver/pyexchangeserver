"""Audit mail-read: how the web shows mail that anyone on the internet can send.

R2 opening a message does not clean its whole conversation; R3 every attachment the body does not
show is listed; R4 "always load remote content from this sender" is not granted to a forged From;
R5 a malformed paging cursor is not a 500. (R1 is in ``test_hostile_html``, R7 and R8 in
``test_downloads_and_frames``.)
"""

from __future__ import annotations

import base64
from datetime import timedelta
from urllib.parse import quote

import pytest
from sqlalchemy import update

from pyexchangeserver.store import Item, SpecialFolder, session_scope
from pyexchangeserver.web.apps.mail import model
from pyexchangeserver.web.apps.mail import routes as mail_routes
from pyexchangeserver.web.apps.mail.sanitize import MAX_BODY_CHARS

from ..harness import dev_config
from .helpers import PNG, Mail, build_message
from .test_pages import post
from .test_reader import reader

# ---- R2: opening a message cleans one body, not the conversation --------------------------------


async def test_opening_a_message_does_not_clean_every_body_of_its_conversation(
    mail_web, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness, mail = mail_web
    big = "<p>" + ("x" * 300_000) + "</p><img src='https://t.example/p.gif'>"
    root = "<root-0@attacker.example>"
    mids = [
        mail.deliver(
            subject="Re: offer",
            sender="Mallory <m@attacker.example>",
            html=big,
            message_id=root if n == 0 else f"<reply-{n}@attacker.example>",
            references=None if n == 0 else root,
            in_reply_to=None if n == 0 else root,
        )
        for n in range(50)
    ]
    calls: list[int] = []
    real = mail_routes.clean_html

    def counting(markup, **kwargs):  # noqa: ANN001, ANN003, ANN202
        calls.append(len(markup))
        return real(markup, **kwargs)

    monkeypatch.setattr(mail_routes, "clean_html", counting)
    response = await harness.client.get(f"/mail/message/{mids[-1]}", headers={"HX-Request": "true"})
    assert response.status == 200
    # the reader shows one open body; the others are folded until opened
    assert len(calls) <= 1, f"{len(calls)} bodies ({sum(calls):,} chars) cleaned for one GET"


async def test_a_folded_message_of_a_conversation_still_gets_its_remote_bar(mail_web) -> None:
    harness, mail = mail_web
    root = "<c-0@example.net>"
    first = mail.deliver(
        subject="Pics",
        html="<p>look</p><img src='https://t.example/a.gif'>",
        message_id=root,
        age=timedelta(hours=2),
    )
    second = mail.deliver(
        subject="Re: Pics",
        html="<p>no images here</p>",
        message_id="<c-1@example.net>",
        references=root,
        in_reply_to=root,
    )
    tree = await reader(harness, second)
    assert tree.xpath(f'//div[@data-remote-bar="{first}"]'), "the folded card has its bar"
    assert not tree.xpath(f'//div[@data-remote-bar="{second}"]')


async def test_the_database_cuts_a_body_before_python_reads_it(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="big", html="<p>x</p>")
    with session_scope(harness.factory) as session:
        session.execute(
            update(Item)
            .where(Item.mailbox_id == mail.mailbox_id, Item.mid == mid)
            .values(body="a" * (MAX_BODY_CHARS + 5000))
        )
    with session_scope(harness.factory) as session:
        data = model.message_body(session, mail.mailbox_id, mail.user_id, mid)
        assert data is not None and data.body is not None and len(data.body) == MAX_BODY_CHARS
        bodies = model.bodies_of(session, mail.mailbox_id, [mid])
        assert len(bodies[mid][0] or "") == MAX_BODY_CHARS
        assert len(model.bodies_of(session, mail.mailbox_id, [mid], chars=100)[mid][0] or "") == 100
        assert model.bodies_of(session, mail.mailbox_id, []) == {}


# ---- R3: every attachment the body does not show is listed --------------------------------------

PLAIN_WITH_INLINE_IMAGE = (
    b"From: Bob <bob@example.net>\r\n"
    b"To: alice@example.invalid\r\n"
    b"Subject: photo\r\n"
    b"Message-ID: <inline-photo@t.invalid>\r\n"
    b"MIME-Version: 1.0\r\n"
    b'Content-Type: multipart/mixed; boundary="b1"\r\n'
    b"\r\n"
    b"--b1\r\n"
    b"Content-Type: text/plain; charset=utf-8\r\n"
    b"\r\n"
    b"See the photo.\r\n"
    b"--b1\r\n"
    b"Content-Type: image/png; name=photo.png\r\n"
    b"Content-Disposition: inline; filename=photo.png\r\n"
    b"Content-ID: <photo-1@t.invalid>\r\n"
    b"Content-Transfer-Encoding: base64\r\n"
    b"\r\n" + base64.encodebytes(PNG).replace(b"\n", b"\r\n") + b"--b1--\r\n"
)


def html_with_cid_image(content_type: str, markup: str, *, name: str = "pic.bin") -> bytes:
    return (
        b"From: Bob <bob@example.net>\r\nTo: alice@example.invalid\r\nSubject: image\r\n"
        b"Message-ID: <cid-image@t.invalid>\r\nMIME-Version: 1.0\r\n"
        b'Content-Type: multipart/related; boundary="b2"\r\n\r\n'
        b"--b2\r\nContent-Type: text/html; charset=utf-8\r\n\r\n" + markup.encode() + b"\r\n"
        b"--b2\r\n"
        + f"Content-Type: {content_type}; name={name}\r\n".encode()
        + f"Content-Disposition: inline; filename={name}\r\n".encode()
        + b"Content-ID: <pic-1@t.invalid>\r\nContent-Transfer-Encoding: base64\r\n\r\n"
        b"SUkqAAgAAAA=\r\n--b2--\r\n"
    )


def chips(tree) -> list[str]:  # noqa: ANN001
    return [c.get("download") for c in tree.xpath('//a[contains(@class, "mail-file")]')]


def paperclips(mail: Mail, mid: int) -> bool:
    with session_scope(mail.harness.factory) as session:
        folder = model.folder_scope(session, mail.mailbox_id, str(mail.fid(SpecialFolder.INBOX)))
        assert folder is not None
        page = model.list_messages(session, mail.mailbox_id, folder, threaded=False)
    return next(row for row in page.messages if row.mid == mid).has_attachment


async def test_an_inline_image_in_a_plain_text_mail_is_reachable(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(PLAIN_WITH_INLINE_IMAGE)
    tree = await reader(harness, mid)
    assert chips(tree) == ["photo.png"]
    assert tree.xpath('//a[@class="mail-preview"]'), "a PNG gets its preview"
    assert paperclips(mail, mid)
    # ...and the chip's download works
    href = tree.xpath('//a[contains(@class, "mail-file")]/@href')[0]
    download = await harness.client.get(href)
    assert download.status == 200 and await download.read() == PNG


@pytest.mark.parametrize(
    "content_type", ["image/tiff", "image/bmp", "image/heic", "image/svg+xml", "image/jpg"]
)
async def test_a_cid_image_of_a_type_the_body_cannot_show_is_reachable(
    mail_web, content_type: str
) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        html_with_cid_image(content_type, '<p>fax</p><img src="cid:pic-1@t.invalid">')
    )
    tree = await reader(harness, mid)
    assert chips(tree) == ["pic.bin"], content_type
    body = await (await harness.client.get(f"/mail/message/{mid}/body")).text()
    assert "/mail/part/" not in body
    assert paperclips(mail, mid)


async def test_a_cid_image_the_body_shows_is_not_listed_twice(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(html_with_cid_image("image/png", '<p>hi</p><img src="cid:pic-1@t.invalid">'))
    tree = await reader(harness, mid)
    assert chips(tree) == []
    body = await (await harness.client.get(f"/mail/message/{mid}/body")).text()
    assert "/mail/part/" in body
    assert not paperclips(mail, mid)


async def test_an_inline_image_the_html_never_refers_to_is_listed(mail_web) -> None:
    """Marked inline, with a Content-ID, a type the body serves, and nothing in the HTML asking
    for it: the reader knows, because it cleaned the body."""
    harness, mail = mail_web
    mid = mail.deliver(html_with_cid_image("image/png", "<p>nothing here refers to it</p>"))
    assert chips(await reader(harness, mid)) == ["pic.bin"]
    # the reference may be spelled any way the sanitizer reads: case, brackets, percent-encoding
    other = mail.deliver(
        html_with_cid_image("image/png", '<img src="CID:%3CPIC-1@t.invalid%3E">').replace(
            b"cid-image@t.invalid", b"cid-image-2@t.invalid"
        )
    )
    assert chips(await reader(harness, other)) == []


# ---- R4: a forged From does not inherit an allowance --------------------------------------------

STAMP = "Authentication-Results: mx.example.invalid; spf=pass smtp.mailfrom=news@shop.example; "


def stamped(verdicts: str, **message) -> bytes:  # noqa: ANN003
    """A message with the header our inbound pipeline prepends (``stamp_inbound``)."""
    return (STAMP + verdicts + "\r\n").encode() + build_message(**message)


SHOP = "Shop <news@shop.example>"
PIXEL = "<img src='https://tracker.example/open?u=alice'>"


async def allowed_sender(harness, mail: Mail) -> None:  # noqa: ANN001
    first = mail.deliver(stamped("dmarc=pass header.from=shop.example", sender=SHOP, html=PIXEL))
    assert (await post(harness, f"/mail/message/{first}/remote")).status == 204


async def test_always_for_this_sender_is_not_granted_to_a_spoofed_from(make_web) -> None:
    harness = await make_web()
    mail = Mail(harness)
    real = mail.deliver(subject="Newsletter", sender=SHOP, html=PIXEL)
    assert (await post(harness, f"/mail/message/{real}/remote")).status == 204
    forged = mail.deliver(
        subject="Your order",
        sender=SHOP,  # anyone can write this From
        html="<img src='https://tracker.attacker.example/open?u=alice'>",
    )
    response = await harness.client.get(f"/mail/message/{forged}/body")
    text = await response.text()
    assert "tracker.attacker.example" not in text, "the forged mail's tracking pixel loads"
    assert "img-src 'self';" in response.headers["Content-Security-Policy"]
    assert (await reader(harness, forged)).xpath("//div[@data-remote-bar]"), "and the bar offers it"


async def test_the_allowance_holds_for_mail_our_pipeline_authenticated(make_web) -> None:
    harness = await make_web(
        config=dev_config(inbound_auth_enabled=True, authserv_id="mx.example.invalid")
    )
    mail = Mail(harness)
    await allowed_sender(harness, mail)
    for verdicts in (
        "dmarc=pass header.from=shop.example (p=reject)",
        "dkim=pass header.d=shop.example; dmarc=none header.from=shop.example",
        "dkim=pass header.d=shop.example",
        "spf=fail; dkim=pass header.d=SHOP.example.; dmarc=pass header.from=shop.example",
    ):
        mid = mail.deliver(stamped(verdicts, sender=SHOP, subject=verdicts, html=PIXEL))
        response = await harness.client.get(f"/mail/message/{mid}/body")
        assert 'src="https://tracker.example/open' in await response.text(), verdicts
        assert not (await reader(harness, mid)).xpath("//div[@data-remote-bar]"), verdicts


async def test_the_allowance_does_not_hold_when_the_verdict_does_not_say_so(make_web) -> None:
    harness = await make_web(
        config=dev_config(inbound_auth_enabled=True, authserv_id="mx.example.invalid")
    )
    mail = Mail(harness)
    await allowed_sender(harness, mail)
    not_enough = {
        "failed DMARC": "dmarc=fail header.from=shop.example (p=none)",
        "DMARC for another domain": "dmarc=pass header.from=attacker.example",
        "DKIM for another domain": "dkim=pass header.d=attacker.example; dmarc=fail",
        "DKIM by a subdomain does not cover the parent": "dkim=pass header.d=mail.shop.example",
        "DKIM that failed": "dkim=fail header.d=shop.example",
        "SPF alone": "spf=pass smtp.mailfrom=news@shop.example",
        "a result hidden inside a quoted value": (
            'spf=pass smtp.mailfrom="x; dmarc=pass header.from=shop.example"@evil.example'
        ),
        "no verdict": "none",
    }
    for label, verdicts in not_enough.items():
        mid = mail.deliver(stamped(verdicts, sender=SHOP, subject=label, html=PIXEL))
        text = await (await harness.client.get(f"/mail/message/{mid}/body")).text()
        assert "tracker.example" not in text, label
        assert (await reader(harness, mid)).xpath("//div[@data-remote-bar]"), label


async def test_only_the_header_that_names_our_authserv_id_is_believed(make_web) -> None:
    harness = await make_web(
        config=dev_config(inbound_auth_enabled=True, authserv_id="mx.example.invalid")
    )
    mail = Mail(harness)
    await allowed_sender(harness, mail)
    elsewhere = (
        b"Authentication-Results: mx.other.example; dmarc=pass header.from=shop.example\r\n"
    ) + build_message(sender=SHOP, subject="another receiver's verdict", html=PIXEL)
    # a header the sender wrote under our name, BELOW the one we stamped (which says fail)
    forged = (
        b"Authentication-Results: mx.example.invalid; dmarc=fail header.from=shop.example\r\n"
        b"Authentication-Results: mx.example.invalid; dmarc=pass header.from=shop.example\r\n"
    ) + build_message(sender=SHOP, subject="a forged copy below ours", html=PIXEL)
    for raw in (elsewhere, forged):
        mid = mail.deliver(raw)
        text = await (await harness.client.get(f"/mail/message/{mid}/body")).text()
        assert "tracker.example" not in text


async def test_a_server_that_stamps_nothing_vouches_for_no_sender(make_web) -> None:
    harness = await make_web()  # no PYEXCHANGE_INBOUND_AUTH
    mail = Mail(harness)
    await allowed_sender(harness, mail)
    mid = mail.deliver(
        stamped("dmarc=pass header.from=shop.example", sender=SHOP, subject="s", html=PIXEL)
    )
    assert (
        "tracker.example"
        not in await (await harness.client.get(f"/mail/message/{mid}/body")).text()
    )


async def test_load_remote_content_in_every_message_needs_no_sender(make_web) -> None:
    from pyexchangeserver.store import user_by_address
    from pyexchangeserver.web.core.prefs import set_pref

    harness = await make_web()
    mail = Mail(harness)
    with session_scope(harness.factory) as session:
        user = user_by_address(session, "alice@example.invalid")
        assert user is not None
        set_pref(session, user.id, model.PREF_REMOTE_ALL, "1")
    mid = mail.deliver(subject="anyone", sender="Mallory <m@attacker.example>", html=PIXEL)
    text = await (await harness.client.get(f"/mail/message/{mid}/body")).text()
    assert "tracker.example" in text
    assert not (await reader(harness, mid)).xpath("//div[@data-remote-bar]")


# ---- R5: a malformed cursor is the first page ---------------------------------------------------


@pytest.mark.parametrize(
    "after",
    [
        "--5.1",
        "1.\u00b2",
        "1.99999999999999999999999",
        "\u0663.\u0664",
        "99999999999999999999.1",
        "1.",
        ".1",
        "x.y",
    ],
)
async def test_a_malformed_more_cursor_is_not_a_500(mail_web, after: str) -> None:
    harness, mail = mail_web
    mail.deliver(subject="x")
    inbox = mail.fid(SpecialFolder.INBOX)
    response = await harness.client.get(f"/mail/pane/more?folder={inbox}&after={quote(after)}")
    assert response.status == 200, after


def test_the_cursor_reads_ascii_digits_and_nothing_else() -> None:
    cursor = model.parse_cursor("1700000000000000.42")
    assert cursor is not None and cursor.mid == 42 and cursor.encode() == "1700000000000000.42"
    negative = model.parse_cursor("-5.7")
    assert negative is not None and negative.mid == 7
    for bad in (
        None,
        "",
        "5",
        "5.",
        ".5",
        "--5.1",
        "1.\u00b2",
        "\u0663.\u0664",
        "1." + "9" * 19,
        "9" * 20 + ".1",
    ):
        assert model.parse_cursor(bad) is None, bad
    assert model.parse_cursor("9" * 18 + ".1") is None, "a date past the year 9999"


def test_a_stored_reply_verb_that_is_not_ascii_digits_is_ignored() -> None:
    assert model._verb_of("103") == 103 and model._verb_of(" 104 ") == 104
    assert (
        model._verb_of("\u00b2") is None
        and model._verb_of("\u0663") is None
        and model._verb_of(None) is None
    )
