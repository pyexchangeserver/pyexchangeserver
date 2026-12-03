"""A header value holding any ``str.splitlines`` boundary cannot be composed (audit-proto W2).

``compose.header_safe`` replaced only CR, LF and NUL, but the email package refuses every
``str.splitlines()`` boundary (VT, FF, FS, GS, RS, NEL, U+2028, U+2029) in a header value. A
hostile inbound message whose Subject / From name / attachment file name decodes to one of those
made Reply / Forward impossible from the web (every autosave and Send answered 500), and the same
text is what an EWS draft edit rebuilds the MIME from."""

from __future__ import annotations

import base64
import html
import re

import pytest

from ..harness import ORIGIN

LS = " "


def _word(text: str) -> str:
    return "=?utf-8?b?" + base64.b64encode(text.encode()).decode() + "?="


def _hostile(subject: str, name: str, filename: str | None = None) -> bytes:
    head = (
        f"From: {_word(name)} <bob@example.net>\r\n"
        "To: alice@example.invalid\r\n"
        f"Subject: {_word(subject)}\r\n"
        "Date: Mon, 19 Oct 2026 10:00:00 +0000\r\n"
        "Message-ID: <hostile@example.net>\r\n"
        "MIME-Version: 1.0\r\n"
    )
    if filename is None:
        return (head + "Content-Type: text/plain; charset=utf-8\r\n\r\nhello\r\n").encode()
    encoded = "".join(f"%{b:02X}" for b in filename.encode())
    return (
        head + 'Content-Type: multipart/mixed; boundary="b1"\r\n\r\n'
        "--b1\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nhello\r\n"
        "--b1\r\nContent-Type: application/pdf\r\n"
        f"Content-Disposition: attachment; filename*=utf-8''{encoded}\r\n"
        "Content-Transfer-Encoding: base64\r\n\r\n"
        + base64.b64encode(b"%PDF-1.4 x").decode()
        + "\r\n--b1--\r\n"
    ).encode()


async def _csrf(harness) -> dict[str, str]:  # noqa: ANN001
    return {"Origin": ORIGIN, "X-CSRF-Token": await harness.csrf_token(harness.client)}


def _grab(pattern: str, markup: str) -> str:
    match = re.search(pattern, markup)
    assert match, pattern
    return match.group(1)


def _value(markup: str, element_id: str) -> str:
    match = re.search(rf'id="{element_id}"[^>]*value="([^"]*)"', markup)
    assert match, element_id
    return html.unescape(match.group(1))


async def _post(harness, path: str, fields: dict[str, str]) -> int:  # noqa: ANN001
    response = await harness.client.post(path, data=fields, headers=await _csrf(harness))
    return response.status


@pytest.mark.parametrize("brk", [LS, "\x0b", "\x85", "\x0c", "\x1c"])
async def test_reply_to_a_subject_holding_a_line_separator_can_be_saved_and_sent(
    mail_web, brk
) -> None:
    harness, mail = mail_web
    mid = mail.deliver(_hostile(f"Invoice{brk}due", "Bob"))
    page = await (await harness.client.get(f"/mail/compose?reply={mid}")).text()
    assert brk not in _value(page, "compose-subject")  # the panel offers the reply's subject clean
    subject = f"Re: Invoice{brk}due"  # ... but what is posted back may hold anything
    compose_id = _grab(r'data-compose-id="([0-9a-f]+)"', page)
    fields = {
        "compose_id": compose_id,
        "from": "",
        "to": "bob@example.net",
        "subject": subject,
        "body": "<div>ok</div>",
        "source": f"102:{mid}",
    }
    assert await _post(harness, "/mail/compose/save", fields) == 200
    assert await _post(harness, "/mail/compose/send", fields) == 200


@pytest.mark.parametrize("brk", [LS, "\x0b"])
async def test_reply_to_a_sender_name_holding_a_line_separator_can_be_saved(mail_web, brk) -> None:
    harness, mail = mail_web
    mid = mail.deliver(_hostile("Plain", f"Bob{brk}Smith"))
    page = await (await harness.client.get(f"/mail/compose?reply={mid}")).text()
    name = _grab(r'data-name="([^"]*)"', page)
    compose_id = _grab(r'data-compose-id="([0-9a-f]+)"', page)
    fields = {
        "compose_id": compose_id,
        "from": "",
        "to": f"{html.unescape(name)} <bob@example.net>",
        "subject": "Re: Plain",
        "body": "<div>ok</div>",
    }
    assert await _post(harness, "/mail/compose/save", fields) == 200


@pytest.mark.parametrize("brk", [LS, "\x0b"])
async def test_forward_of_a_file_named_with_a_line_separator_can_be_saved(mail_web, brk) -> None:
    harness, mail = mail_web
    mid = mail.deliver(_hostile("Files", "Bob", filename=f"report{brk}2026.pdf"))
    page = await (await harness.client.get(f"/mail/compose?forward={mid}")).text()
    compose_id = _grab(r'data-compose-id="([0-9a-f]+)"', page)
    numbers = re.findall(r'data-forward-number="(\d+)"', page)
    assert numbers
    fields = {
        "compose_id": compose_id,
        "from": "",
        "to": "carl@example.invalid",
        "subject": "Fwd: Files",
        "body": "<div>see</div>",
        "forward": str(mid),
        "forward_keep": ",".join(numbers),
    }
    assert await _post(harness, "/mail/compose/save", fields) == 200


@pytest.mark.parametrize("brk", [LS, "\x85"])
async def test_an_upload_named_with_a_line_separator_is_accepted(mail_web, brk) -> None:
    from aiohttp import FormData

    harness, _mail = mail_web
    saved = await (
        await harness.client.post(
            "/mail/compose/save",
            data={"compose_id": "ab" * 16, "to": "a@example.invalid", "body": "<p>x</p>"},
            headers=await _csrf(harness),
        )
    ).json()
    data = FormData()
    data.add_field("compose_id", "ab" * 16)
    data.add_field("mid", str(saved["mid"]))
    data.add_field("cn", str(saved["cn"]))
    data.add_field("file", b"hello", filename=f"a{brk}b.txt", content_type="text/plain")
    response = await harness.client.post(
        "/mail/compose/attach", data=data, headers=await _csrf(harness)
    )
    assert response.status == 200
