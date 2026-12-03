"""The reader, the body URL, attachments and the signed part URLs."""

from __future__ import annotations

import re

from lxml import html as lxml_html

from pyexchangeserver.store import session_scope
from pyexchangeserver.web.apps.mail import model
from pyexchangeserver.web.apps.mail.parts import PartSigner

from ..harness import ORIGIN, dev_config
from .helpers import PNG, Mail, build_message
from .test_pages import post

HTML = "<p>Hello <b>there</b></p><img src='cid:logo'><img src='https://t.example/pixel.gif'>"


def signer_of(harness) -> PartSigner:  # noqa: ANN001
    for resource in harness.app.router.resources():
        if getattr(resource, "canonical", "") == "/mail/part/{token}":
            route = next(iter(resource))
            return route.handler.__self__.signer
    raise AssertionError("no part route")


async def reader(harness, mid: int) -> lxml_html.HtmlElement:  # noqa: ANN001
    response = await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    assert response.status == 200
    return lxml_html.fromstring(f"<div>{await response.text()}</div>")


def html_mail(mail: Mail, **extra) -> int:  # noqa: ANN003
    return mail.deliver(subject="Newsletter", html=HTML, inline_image=("logo", PNG), **extra)


# ---- the body URL ----------------------------------------------------------------------------


async def test_the_body_url_has_its_own_strict_policy_and_a_cleaned_body(mail_web) -> None:
    harness, mail = mail_web
    mid = html_mail(mail)
    response = await harness.client.get(f"/mail/message/{mid}/body")
    assert response.status == 200
    csp = response.headers["Content-Security-Policy"]
    assert "default-src 'none'" in csp and "img-src 'self';" in csp
    assert "frame-ancestors 'self'" in csp and "form-action 'none'" in csp
    assert "sandbox allow-popups allow-popups-to-escape-sandbox" in csp
    assert "script-src" not in csp and "'unsafe-inline'" in csp  # style only
    assert response.headers["X-Frame-Options"] == "SAMEORIGIN"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"] == "private, no-store"
    text = await response.text()
    assert "<b>there</b>" in text
    assert "t.example" not in text, "remote images are blocked by default"
    assert re.search(r'<img src="/mail/part/[\w.-]+">', text), "the cid image is a signed part URL"
    assert "cid:" not in text


async def test_remote_content_loads_on_request_and_the_policy_follows(mail_web) -> None:
    harness, mail = mail_web
    mid = html_mail(mail)
    response = await harness.client.get(f"/mail/message/{mid}/body?remote=1")
    assert "img-src 'self' https:" in response.headers["Content-Security-Policy"]
    assert 'src="https://t.example/pixel.gif"' in await response.text()


async def test_plain_text_is_escaped_and_linkified_never_parsed(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="plain", text="<script>alert(1)</script> https://ok.example/x\n")
    text = await (await harness.client.get(f"/mail/message/{mid}/body")).text()
    assert "<script>alert" not in text and "&lt;script&gt;" in text
    assert '<a href="https://ok.example/x"' in text


async def test_a_message_without_a_body_is_an_empty_document(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="empty", text=None)
    response = await harness.client.get(f"/mail/message/{mid}/body")
    assert response.status == 200 and "<body>" in await response.text()


# ---- the reader ------------------------------------------------------------------------------


async def test_the_reader_shows_header_details_attachments_and_the_frame(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        sender="Bob Sender <bob@example.net>",
        to="Alice <alice@example.invalid>, Dan <dan@example.net>",
        cc="Eve <eve@example.net>",
        subject="Plans",
        html=HTML,
        inline_image=("logo", PNG),
        attachments=[
            ("photo.png", "image/png", PNG),
            ("report.pdf", "application/pdf", b"%PDF-1.4"),
        ],
    )
    tree = await reader(harness, mid)
    assert tree.xpath('//h2[@class="mail-subject"]/text()') == ["Plans"]
    assert tree.xpath('//span[@class="mail-from"]/text()') == ["Bob Sender"]
    assert "To: Alice, Dan, Eve" in "".join(tree.xpath('//div[contains(@class,"mail-to")]//text()'))
    details = "".join(tree.xpath('//div[@class="mail-details-body"]//text()'))
    assert "Cc:" in details and "Eve" in details and "alice@example.invalid" in details
    frame = tree.xpath("//iframe")[0]
    assert frame.get("src") == f"/mail/message/{mid}/body"
    assert frame.get("sandbox") == "allow-popups allow-popups-to-escape-sandbox"
    chips = tree.xpath('//a[contains(@class, "mail-file")]')
    assert [c.get("download") for c in chips] == ["photo.png", "report.pdf"]
    previews = tree.xpath('//a[@class="mail-preview"]')
    assert len(previews) == 1 and previews[0].get("href").endswith("?inline=1")
    assert tree.xpath('//div[@class="mail-attachments"]//a[contains(@href, "attachment/0")]') == []
    assert [c.get("href") for c in tree.xpath('//a[@class="mail-chip"]')][:1] == [
        "/mail/compose?to=bob%40example.net"
    ]


async def test_the_remote_bar_appears_until_the_sender_is_allowed(make_web) -> None:
    # "Always" is a promise about a sender, kept for mail our own inbound pipeline stamped as
    # really from them (audit mail-read R4; the forged-From cases are in test_reading_hostile_mail)
    harness = await make_web(
        config=dev_config(inbound_auth_enabled=True, authserv_id="mx.example.invalid")
    )
    mail = Mail(harness)
    stamp = b"Authentication-Results: mx.example.invalid; dmarc=pass header.from=example.net\r\n"
    mid = mail.deliver(
        stamp + build_message(subject="Newsletter", html=HTML, inline_image=("logo", PNG))
    )
    tree = await reader(harness, mid)
    assert tree.xpath(f'//div[@data-remote-bar="{mid}"]')
    response = await post(harness, f"/mail/message/{mid}/remote")
    assert response.status == 204 and "mail-remote-allowed" in response.headers["HX-Trigger"]
    assert not (await reader(harness, mid)).xpath("//div[@data-remote-bar]")
    # ...and the body now loads remote images without being asked, for this sender only
    body = await harness.client.get(f"/mail/message/{mid}/body")
    assert "img-src 'self' https:" in body.headers["Content-Security-Policy"]
    other = mail.deliver(
        subject="Other sender",
        sender="Mallory <mallory@example.org>",
        html="<img src='https://t.example/x.gif'>",
    )
    assert (await reader(harness, other)).xpath("//div[@data-remote-bar]")


async def test_a_message_without_remote_images_has_no_bar(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(subject="clean", html="<p>no images</p>")
    assert not (await reader(harness, mid)).xpath("//div[@data-remote-bar]")


async def test_the_reader_says_which_of_your_addresses_it_was_sent_to(make_web) -> None:
    harness = await make_web()
    mail = Mail(harness)
    mid = mail.deliver(subject="to me", to="Someone <someone@list.example>, alice@example.invalid")
    tree = await reader(harness, mid)
    sent_to = tree.xpath(
        '//div[@class="mail-details-line"][span[text()="Sent to:"]]/span[2]/text()'
    )
    assert sent_to == ["alice@example.invalid"]
    undisclosed = mail.deliver(subject="bcc", to="list@list.example")
    assert not (await reader(harness, undisclosed)).xpath('//span[text()="Sent to:"]')


# ---- attachments -----------------------------------------------------------------------------


def _number_of(harness, mail: Mail, mid: int, name: str) -> int:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        detail = model.message_detail(session, mail.mailbox_id, mail.user_id, mid)
    assert detail is not None
    return next(a.number for a in detail.attachments if a.name == name)


async def test_attachments_download_with_the_safe_headers(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        subject="files",
        attachments=[
            ('naïve "quoted".html', "text/html", b"<script>alert(1)</script>"),
            ("photo.png", "image/png", PNG),
            ("data.pdf", "application/pdf", b"%PDF-1.4 body"),
        ],
    )
    html_number = _number_of(harness, mail, mid, 'naïve "quoted".html')
    response = await harness.client.get(f"/mail/message/{mid}/attachment/{html_number}")
    assert response.status == 200
    assert response.headers["Content-Type"] == "application/octet-stream"
    disposition = response.headers["Content-Disposition"]
    assert disposition.startswith("attachment;") and "filename*=UTF-8''na%C3%AFve" in disposition
    assert '"' not in disposition.split("filename=")[1].split(";")[0].strip('"')
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'none'" in response.headers["Content-Security-Policy"]
    assert await response.read() == b"<script>alert(1)</script>"

    pdf = _number_of(harness, mail, mid, "data.pdf")
    wanted_inline = await harness.client.get(f"/mail/message/{mid}/attachment/{pdf}?inline=1")
    assert wanted_inline.headers["Content-Disposition"].startswith("attachment;")
    assert wanted_inline.headers["Content-Type"] == "application/pdf"

    png = _number_of(harness, mail, mid, "photo.png")
    preview = await harness.client.get(f"/mail/message/{mid}/attachment/{png}?inline=1")
    assert preview.headers["Content-Disposition"].startswith("inline;")
    assert preview.headers["Content-Type"] == "image/png"
    assert await preview.read() == PNG
    download = await harness.client.get(f"/mail/message/{mid}/attachment/{png}")
    assert download.headers["Content-Disposition"].startswith("attachment;")
    assert (await harness.client.get(f"/mail/message/{mid}/attachment/99")).status == 404


# ---- signed part URLs ------------------------------------------------------------------------


async def _part_url(harness, mid: int) -> str:  # noqa: ANN001
    text = await (await harness.client.get(f"/mail/message/{mid}/body")).text()
    match = re.search(r'src="(/mail/part/[^"]+)"', text)
    assert match
    return match.group(1)


async def test_a_valid_token_serves_the_image_without_any_cookie(mail_web) -> None:
    harness, mail = mail_web
    mid = html_mail(mail)
    url = await _part_url(harness, mid)
    anonymous = harness.browser()  # no session cookie at all: the sandboxed frame has none
    response = await anonymous.get(url, allow_redirects=False)
    assert response.status == 200
    assert await response.read() == PNG
    assert response.headers["Content-Type"] == "image/png"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.headers["Content-Security-Policy"] == "default-src 'none'"


async def test_a_tampered_expired_or_foreign_token_is_a_plain_404(make_web) -> None:
    harness = await make_web()
    mail = Mail(harness)
    mid = html_mail(mail)
    url = await _part_url(harness, mid)
    anonymous = harness.browser()
    good = (await anonymous.get(url)).status
    assert good == 200
    token = url.rsplit("/", 1)[1]
    payload, _, mac = token.partition(".")
    # (the FIRST characters: the last one of an unpadded base64 text can carry unused bits, so
    # changing it may decode to the same bytes and leave a token that is still valid)
    tampered = f"{payload}.{'A' if mac[0] != 'A' else 'B'}{mac[1:]}"
    swapped = f"{'A' if payload[0] != 'A' else 'B'}{payload[1:]}.{mac}"
    for bad in (tampered, swapped, "garbage", "a.b", token + "x"):
        response = await anonymous.get(f"/mail/part/{bad}", allow_redirects=False)
        assert response.status == 404 and await response.read() == b"", bad

    signer = signer_of(harness)
    number = _image_number(harness, mail, mid)
    old = PartSigner(signer._key, lifetime=-1)  # noqa: SLF001 - an already expired token
    expired = old.sign(mail.mailbox_id, mid, number)
    assert (await anonymous.get(f"/mail/part/{expired}")).status == 404
    # a token for ANOTHER mailbox's id names nothing in this one, and the other way round
    bob = harness.add_user("bob@example.invalid")
    foreign = signer.sign(bob.mailbox_id, mid, number)
    assert (await anonymous.get(f"/mail/part/{foreign}")).status == 404
    # a token signed under another key is no token at all
    stranger = PartSigner(b"x" * 32).sign(mail.mailbox_id, mid, number)
    assert (await anonymous.get(f"/mail/part/{stranger}")).status == 404


def _image_number(harness, mail: Mail, mid: int) -> int:  # noqa: ANN001
    with session_scope(harness.factory) as session:
        detail = model.message_detail(session, mail.mailbox_id, mail.user_id, mid)
    assert detail is not None
    return next(a.number for a in detail.attachments if a.content_id)


async def test_a_part_that_is_not_an_image_is_refused_even_with_a_valid_token(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        subject="pdf",
        attachments=[
            ("a.pdf", "application/pdf", b"%PDF"),
            ("v.svg", "image/svg+xml", b"<svg onload='x'/>"),
        ],
    )
    signer = signer_of(harness)
    anonymous = harness.browser()
    for name in ("a.pdf", "v.svg"):
        number = _number_of(harness, mail, mid, name)
        token = signer.sign(mail.mailbox_id, mid, number)
        assert (await anonymous.get(f"/mail/part/{token}")).status == 404, name


async def test_a_cid_for_a_non_image_part_is_not_linked(mail_web) -> None:
    harness, mail = mail_web
    mid = mail.deliver(
        subject="x", html="<img src='cid:doc'>", attachments=[("a.pdf", "application/pdf", b"%PDF")]
    )
    text = await (await harness.client.get(f"/mail/message/{mid}/body")).text()
    assert "/mail/part/" not in text


def test_the_signer_round_trips_and_expires() -> None:
    now = [1000.0]
    signer = PartSigner(b"k" * 32, lifetime=600, clock=lambda: now[0])
    token = signer.sign(1, 2, 3)
    part = signer.verify(token)
    assert part is not None and (part.mailbox_id, part.mid, part.number) == (1, 2, 3)
    now[0] += 601
    assert signer.verify(token) is None
    assert signer.verify("") is None and signer.verify("." * 5) is None


async def test_the_part_route_needs_no_session_but_the_body_does(make_web) -> None:
    harness = await make_web()
    mail = Mail(harness)
    mid = html_mail(mail)
    anonymous = harness.browser()
    response = await anonymous.get(f"/mail/message/{mid}/body", allow_redirects=False)
    assert response.status == 303 and response.headers["Location"].startswith("/signin")
    assert ORIGIN  # (the origin constant is what POSTs carry; GET parts need none)
