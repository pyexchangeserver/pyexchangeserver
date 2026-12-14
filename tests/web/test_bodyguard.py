"""Audit A1: a request body is bounded in bytes AND fields before anything parses it.

The reviewer's proof: an anonymous ``POST /signin`` with the pre-session cookie and ``a&a&a&...``
froze the event loop (aiohttp's ``MultiDict`` insert is quadratic in repeated keys), and the
event loop is shared with EAS, EWS and SMTP. The web layer now refuses such a body before the CSRF
check parses it; these tests keep the loop-lag measurement and the legitimate big posts working.
"""

from __future__ import annotations

import asyncio
import gzip
import re
import time
from collections.abc import AsyncIterator
from urllib.parse import parse_qsl

import pytest
from aiohttp import FormData
from multidict import MultiDict

from pyexchangeserver.web.core import bodyguard
from pyexchangeserver.web.core.bodyguard import (
    FORM_MAX_FIELDS,
    PUBLIC_FORM_MAX_BYTES,
    PUBLIC_FORM_MAX_FIELDS,
    UPLOAD_ROUTES,
    BodyLimits,
)

from .harness import ORIGIN, PASSWORD, WebFactory, WebHarness, dev_config, sign_in

#: The longest the event loop may be held by ANY one refused or accepted request here.
MAX_LOOP_LAG = 0.2
FORM_HEADERS = {"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"}


class LoopLag:
    """A ticker coroutine: the longest gap between two of its wake-ups is how long the event
    loop was held by whatever ran meanwhile."""

    def __init__(self) -> None:
        self.longest = 0.0
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def _tick(self) -> None:
        last = time.monotonic()
        while not self._stop.is_set():
            await asyncio.sleep(0.005)
            now = time.monotonic()
            self.longest = max(self.longest, now - last)
            last = now

    async def __aenter__(self) -> LoopLag:
        self._task = asyncio.create_task(self._tick())
        await asyncio.sleep(0.02)
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._stop.set()
        assert self._task is not None
        await self._task


async def _signed_in_post(
    harness: WebHarness, path: str, body: bytes | str | list[tuple[str, str]], **headers: str
):  # noqa: ANN201
    token = await harness.csrf_token(harness.client)
    return await harness.client.post(
        path,
        data=body,
        headers={"Origin": ORIGIN, "X-CSRF-Token": token, **headers},
        allow_redirects=False,
    )


# ---- the proof: anonymous sign-in ------------------------------------------------------------


async def test_an_anonymous_signin_post_with_200k_repeated_keys_is_refused_without_a_stall(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    browser = harness.browser()
    page = await browser.get("/signin")  # anyone gets a valid pre-session cookie
    assert re.search(r'name="csrf_token"', await page.text())
    body = b"a&" * 200_000  # 400 KB; the old cap was 64 MiB
    async with LoopLag() as lag:
        started = time.monotonic()
        response = await browser.post(
            "/signin", data=body, headers=FORM_HEADERS, allow_redirects=False
        )
        await response.read()
        took = time.monotonic() - started
    assert response.status == 413
    assert lag.longest < MAX_LOOP_LAG, f"the loop was held for {lag.longest:.2f}s"
    assert took < 2.0


async def test_a_small_anonymous_body_of_many_fields_is_refused_by_the_field_cap(
    make_web: WebFactory,
) -> None:
    """Under the byte cap but still thousands of repeated keys: 16 KiB is 8000 fields."""
    harness = await make_web(signed_in=False)
    browser = harness.browser()
    await browser.get("/signin")
    body = b"a&" * (PUBLIC_FORM_MAX_BYTES // 2)
    assert len(body) <= PUBLIC_FORM_MAX_BYTES
    async with LoopLag() as lag:
        response = await browser.post(
            "/signin", data=body, headers=FORM_HEADERS, allow_redirects=False
        )
    assert response.status == 400
    assert lag.longest < MAX_LOOP_LAG


async def test_the_field_separators_are_what_is_counted_both_ampersand_and_semicolon(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    browser = harness.browser()
    await browser.get("/signin")
    for separator in (b"&", b";"):
        body = (b"a=1" + separator) * (PUBLIC_FORM_MAX_FIELDS + 1)
        response = await browser.post(
            "/signin", data=body, headers=FORM_HEADERS, allow_redirects=False
        )
        assert response.status == 400, separator


async def test_a_legitimate_sign_in_still_works_and_so_does_a_long_password(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    harness.add_user("alice@example.invalid")
    harness.add_user("bob@example.invalid", password="p" * 1000)
    ok = await sign_in(harness.browser(), "alice@example.invalid", PASSWORD)
    assert ok.status == 303
    long_password = await sign_in(harness.browser(), "bob@example.invalid", "p" * 1000)
    assert long_password.status == 303


async def test_the_public_routes_take_no_chunked_body_and_no_multipart(
    make_web: WebFactory,
) -> None:
    harness = await make_web(signed_in=False)
    browser = harness.browser()
    await browser.get("/signin")

    async def chunks() -> AsyncIterator[bytes]:
        yield b"username=a&"
        yield b"password=b"

    chunked = await browser.post(
        "/signin", data=chunks(), headers=FORM_HEADERS, allow_redirects=False
    )
    assert chunked.status == 411
    form = FormData(default_to_multipart=True)
    form.add_field("username", "a")
    multipart = await browser.post(
        "/signin", data=form, headers={"Origin": ORIGIN}, allow_redirects=False
    )
    assert multipart.status == 415


# ---- signed-in routes ------------------------------------------------------------------------


async def test_a_signed_in_post_of_40k_repeated_keys_is_refused_without_a_stall(
    make_web: WebFactory, gc_quiet: None
) -> None:
    harness = await make_web()
    body = b"mid&" * 40_000  # the size that cost 2.5 s of the loop before
    async with LoopLag() as lag:
        response = await _signed_in_post(
            harness, "/contacts/delete", body, **{"Content-Type": FORM_HEADERS["Content-Type"]}
        )
    assert response.status == 400
    assert lag.longest < MAX_LOOP_LAG


async def test_bulk_posts_of_500_ids_still_work(make_web: WebFactory) -> None:
    harness = await make_web()
    # 500 repeated ``mid`` fields (the contacts selection) ...
    pairs = [("mid", str(n)) for n in range(1, 501)]
    contacts = await _signed_in_post(harness, "/contacts/delete", pairs)
    assert contacts.status == 303
    # ... and 500 ids in one field (the mail actions' ``mids``).
    mids = ",".join(str(n) for n in range(1, 501))
    mail = await _signed_in_post(
        harness, "/mail/actions/mark-read", [("mids", mids), ("folder", "1")]
    )
    assert mail.status in (204, 303, 404, 422)  # the ids are nobody's; the body was accepted
    assert mail.status != 400 and mail.status != 413


async def test_the_largest_field_count_costs_the_loop_a_bounded_few_milliseconds() -> None:
    """The reason for the cap: quadratic or not, a body AT the cap parses in a blink."""
    body = ("a&" * FORM_MAX_FIELDS).encode()
    started = time.perf_counter()
    out: MultiDict[str] = MultiDict()
    out.extend(parse_qsl(body.decode(), keep_blank_values=True))
    took = time.perf_counter() - started
    assert len(out) >= FORM_MAX_FIELDS
    assert took < 0.1, f"{FORM_MAX_FIELDS} repeated fields took {took:.3f}s to parse"


async def test_the_largest_legitimate_form_passes_the_byte_cap(make_web: WebFactory) -> None:
    """The draft body is cut at 2 000 000 characters (``drafts.MAX_BODY_CHARS``); a three-byte
    character is nine bytes once percent-encoded, so a compose save can be 18 MB. A stand-in
    route reads such a body like the compose handler does (``request.post()``); plain letters
    stand for the escapes, which cost the same bytes and much less parse time."""
    from aiohttp import web

    from pyexchangeserver.web.apps.mail import drafts

    async def size_of_body(request: web.Request) -> web.Response:
        form = await request.post()
        return web.json_response({"chars": len(str(form["body"])), "fields": len(form)})

    harness = await make_web(routes=[("POST", "/test/size", size_of_body)])
    size = drafts.MAX_BODY_CHARS * 9
    encoded = "compose_id=0123&body=" + "x" * size
    assert size > 17 * 1024 * 1024
    assert len(encoded) < BodyLimits.for_config(harness.config).form_bytes
    response = await _signed_in_post(
        harness,
        "/test/size",
        encoded,
        **{"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
    )
    assert response.status == 200
    assert await response.json() == {"chars": size, "fields": 2}


async def test_a_compose_save_with_a_large_body_still_works(make_web: WebFactory) -> None:
    harness = await make_web()
    body = "<p>" + "caf\u00e9 &amp; <b>x</b> " * 40_000 + "</p>"  # about a megabyte of markup
    response = await _signed_in_post(
        harness,
        "/mail/compose/save",
        [
            ("compose_id", "0123456789abcdef0123456789abcdef"),
            ("from", ""),
            ("subject", "Big"),
            ("to", "far@example.invalid"),
            ("body", body),
        ],
    )
    assert response.status == 200, await response.text()


async def test_a_signed_in_body_over_the_form_cap_is_refused_before_it_is_read(
    make_web: WebFactory,
) -> None:
    harness = await make_web(config=dev_config(web_max_body_bytes=200_000))
    big = b"a=" + b"x" * 300_000
    response = await _signed_in_post(
        harness, "/mail/compose/discard", big, **{"Content-Type": FORM_HEADERS["Content-Type"]}
    )
    assert response.status == 413


async def test_a_chunked_signed_in_body_is_bounded_too(make_web: WebFactory) -> None:
    harness = await make_web(config=dev_config(web_max_body_bytes=200_000))
    token = await harness.csrf_token(harness.client)

    async def endless() -> AsyncIterator[bytes]:
        for _ in range(100):
            yield b"a=" + b"x" * 10_000 + b"&"

    response = await harness.client.post(
        "/mail/compose/discard",
        data=endless(),
        headers={
            "Origin": ORIGIN,
            "X-CSRF-Token": token,
            "Content-Type": FORM_HEADERS["Content-Type"],
        },
        allow_redirects=False,
    )
    assert response.status == 413


async def test_a_chunked_body_of_many_fields_is_counted_like_any_other(
    make_web: WebFactory,
) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)

    async def fields() -> AsyncIterator[bytes]:
        for _ in range(100):
            yield b"mid&" * 1000

    async with LoopLag() as lag:
        response = await harness.client.post(
            "/contacts/delete",
            data=fields(),
            headers={
                "Origin": ORIGIN,
                "X-CSRF-Token": token,
                "Content-Type": FORM_HEADERS["Content-Type"],
            },
            allow_redirects=False,
        )
    assert response.status == 400
    assert lag.longest < MAX_LOOP_LAG


async def test_a_compressed_body_is_refused(make_web: WebFactory) -> None:
    harness = await make_web()
    packed = gzip.compress(b"mid&" * 50_000)
    response = await _signed_in_post(
        harness,
        "/contacts/delete",
        packed,
        **{"Content-Type": FORM_HEADERS["Content-Type"], "Content-Encoding": "gzip"},
    )
    assert response.status == 415


async def test_a_form_in_another_charset_or_not_utf8_is_refused(make_web: WebFactory) -> None:
    harness = await make_web()
    utf7 = await _signed_in_post(
        harness,
        "/contacts/delete",
        b"mid+ACY-mid",
        **{"Content-Type": "application/x-www-form-urlencoded; charset=utf-7"},
    )
    assert utf7.status == 415
    broken = await _signed_in_post(
        harness,
        "/contacts/delete",
        b"mid=\xff\xfe",
        **{"Content-Type": FORM_HEADERS["Content-Type"]},
    )
    assert broken.status == 400


# ---- multipart -------------------------------------------------------------------------------


async def test_multipart_is_only_accepted_where_a_handler_streams_it(make_web: WebFactory) -> None:
    harness = await make_web()
    paths = {r.canonical for r in harness.app.router.resources()}
    assert paths >= UPLOAD_ROUTES
    form = FormData(default_to_multipart=True)
    for _ in range(100):
        form.add_field("mid", "1")
    token = await harness.csrf_token(harness.client)
    response = await harness.client.post(
        "/contacts/delete",
        data=form,
        headers={"Origin": ORIGIN, "X-CSRF-Token": token},
        allow_redirects=False,
    )
    assert response.status == 415


async def test_an_upload_of_100k_parts_is_refused_without_a_stall(make_web: WebFactory) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    boundary = "xBOUNDARYx"
    part = f'--{boundary}\r\nContent-Disposition: form-data; name="a"\r\n\r\n\r\n'.encode()
    body = part * 100_000 + f"--{boundary}--\r\n".encode()
    assert len(body) < harness.config.web_max_body_bytes
    async with LoopLag() as lag:
        response = await harness.client.post(
            "/mail/compose/attach",
            data=body,
            headers={
                "Origin": ORIGIN,
                "X-CSRF-Token": token,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            allow_redirects=False,
        )
    assert response.status == 422
    assert lag.longest < MAX_LOOP_LAG


async def test_an_upload_declared_over_the_cap_is_refused_up_front(make_web: WebFactory) -> None:
    harness = await make_web(config=dev_config(web_max_body_bytes=1_000_000))
    token = await harness.csrf_token(harness.client)
    form = FormData()
    form.add_field("compose_id", "0123456789abcdef0123456789abcdef")
    form.add_field("mid", "1")
    form.add_field("file", b"\0" * 3_000_000, filename="big.bin")
    response = await harness.client.post(
        "/mail/compose/attach",
        data=form,
        headers={"Origin": ORIGIN, "X-CSRF-Token": token},
        allow_redirects=False,
    )
    assert response.status == 413


async def test_an_upload_streams_past_the_form_cap_up_to_the_configured_size(
    make_web: WebFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``client_max_size`` is the FORM cap now; an attachment streams under its own counter and
    must still be taken up to ``PYEXCHANGE_WEB_MAX_BODY`` (here 8 MiB against a 1 MiB form cap)."""
    monkeypatch.setattr(bodyguard, "FORM_MAX_BYTES", 1024 * 1024)
    harness = await make_web(config=dev_config(web_max_body_bytes=8 * 1024 * 1024))
    assert harness.app._client_max_size == 1024 * 1024  # noqa: SLF001
    token = await harness.csrf_token(harness.client)
    header = {"Origin": ORIGIN, "X-CSRF-Token": token}
    saved = await harness.client.post(
        "/mail/compose/save",
        data=[("compose_id", "0123456789abcdef0123456789abcdef"), ("to", "a@example.invalid")],
        headers=header,
    )
    draft = await saved.json()
    form = FormData()
    form.add_field("compose_id", "0123456789abcdef0123456789abcdef")
    form.add_field("mid", str(draft["mid"]))
    form.add_field("cn", str(draft["cn"]))
    form.add_field("file", b"\1" * (3 * 1024 * 1024), filename="three.bin")
    uploaded = await harness.client.post("/mail/compose/attach", data=form, headers=header)
    done = await uploaded.json()
    assert uploaded.status == 200 and done["attachments"][0]["size"] == 3 * 1024 * 1024
    # a text field of an upload is read only as far as the page would send it
    form = FormData()
    form.add_field("compose_id", "x" * 100_000)
    form.add_field("mid", str(draft["mid"]))
    form.add_field("cn", str(done["cn"]))
    form.add_field("file", b"y", filename="y.bin")
    again = await harness.client.post("/mail/compose/attach", data=form, headers=header)
    assert again.status == 200


async def test_the_limits_follow_the_configured_body_size() -> None:
    small = BodyLimits.for_config(dev_config(web_max_body_bytes=5000))
    assert small.form_bytes == small.public_bytes == 5000
    assert small.upload_bytes == 5000 + bodyguard.UPLOAD_OVERHEAD_BYTES
    default = BodyLimits.for_config(dev_config())
    assert default.form_bytes == bodyguard.FORM_MAX_BYTES < dev_config().web_max_body_bytes
    assert default.public_bytes == PUBLIC_FORM_MAX_BYTES
