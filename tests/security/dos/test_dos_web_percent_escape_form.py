"""One signed-in web user stalls the whole event loop with one urlencoded form.

Attacker: any signed-in web user (a session cookie for its OWN mailbox; in production behind the
two-step sign-in), through BunkerWeb. The same loop serves EAS, EWS, SMTP and every other user. An
anonymous visitor cannot do this: the session gate answers it before any body is read, and the
public sign-in forms are capped at 16 KiB.

Attack: ``POST`` a signed-in form route with ``Content-Type: application/x-www-form-urlencoded`` and
a body that is almost nothing but percent signs, carrying the session's own CSRF token in the form
(no ``X-CSRF-Token`` header, as a plain HTML form posts it). ``web/core/bodyguard.py`` lets it
through: it caps a signed-in form at 24 MiB and counts only ``&`` and ``;`` (2000), never ``%``.
Then ``web/core/security.py`` (``submitted_token``, BEFORE the token is compared) and the route
handler call ``await request.post()``, which runs ``urllib.parse.parse_qsl`` -> ``unquote`` over
every ``%`` ON THE EVENT LOOP. A well-formed escape (``%41``) costs ~0.3 us, so 24 MiB
of them is ~2 s; a bare ``%`` costs more (a KeyError each, one byte per iteration):
the same 24 MiB is ~7 s and ~0.5 GB, and 5 MB of it ~1 s.

Secure behaviour asserted: the longest gap between two ticks of a 5 ms timer on the loop stays
under ``MAX_LOOP_GAP`` while the server handles the request (it refuses the body before parsing it,
or parses it off the loop). The status the request gets is not asserted: either answer is fine.

The fix: the body guard also counts the ``%`` of a urlencoded body and answers 400 above
``FORM_MAX_PERCENT_SIGNS``, before the CSRF check or any handler reads the form (compose already
decodes its own form off the loop). With aiohttp 3.14.5 ``request.post()`` decodes with
yarl's ``query_to_pairs``, about 35 ns a ``%`` against 0.5 us for ``parse_qsl``: the test above no
longer fails without the guard on the locked libraries (the 5 MB form holds the loop ~0.2 s; on
aiohttp 3.14.1 it held it 1 to 4 s) and a form at the 24 MiB cap still does for ~0.5 s. The tests
after it fail without the guard on any version. They pin the refusal (a 400 whatever the token,
nothing parsed, exact at the limit, every route including compose) and the controls: the largest
compose body measured and a long non-ASCII message near the limit still send, and a form below the
limit with a wrong token is the CSRF check's 403 as before.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlencode

import pytest
from aiohttp import ClientResponse, web
from multidict import MultiDictProxy

from pyexchangeserver.web.core.bodyguard import (
    FORM_MAX_BYTES,
    FORM_MAX_PERCENT_SIGNS,
    percent_signs,
)
from web.conftest import make_web  # noqa: F401  (the fixture, from tests/web/conftest.py)
from web.harness import ORIGIN, WebFactory, WebHarness

#: A healthy loop shows a few dozen ms at the very worst while a worker thread is busy.
MAX_LOOP_GAP = 0.3

#: Percent signs in the flood: 5 MB, a fifth of the 24 MiB form cap, ~1 s or more of parse here.
FLOOD_PERCENT_SIGNS = 5_000_000


class _Ticker:
    """A 5 ms timer on the running loop that records the longest gap between two of its ticks."""

    def __init__(self) -> None:
        self.max_gap = 0.0
        self.ticks = 0
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def _run(self) -> None:
        last = time.perf_counter()
        while not self._stop.is_set():
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            self.max_gap = max(self.max_gap, now - last)
            self.ticks += 1
            last = now

    async def __aenter__(self) -> _Ticker:
        self._task = asyncio.create_task(self._run())
        await asyncio.sleep(0.05)  # let it get going
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await asyncio.sleep(0.02)
        self._stop.set()
        assert self._task is not None
        await self._task


async def test_dos2_one_signed_in_form_of_percent_signs_does_not_stall_the_event_loop(
    make_web: WebFactory,  # noqa: F811
) -> None:
    """A signed-in user posts a urlencoded form of millions of ``%``; the loop must keep ticking."""
    harness = await make_web()
    token = await harness.csrf_token(harness.client)  # also warms the app up
    body = b"csrf_token=" + token.encode() + b"&x=" + b"%" * FLOOD_PERCENT_SIGNS
    assert body.count(b"&") + body.count(b";") == 1  # one separator: far below the 2000 cap
    assert len(body) < FORM_MAX_BYTES

    async with _Ticker() as ticker:
        response = await harness.client.post(
            "/mail/prefs/threads",
            data=body,
            headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"},
            allow_redirects=False,
        )
        await response.read()

    assert ticker.max_gap < MAX_LOOP_GAP, (
        f"the event loop stalled for {ticker.max_gap:.2f} s (limit {MAX_LOOP_GAP} s) while the "
        f"web UI handled ONE {len(body) / 1024 / 1024:.1f} MiB form of {body.count(b'%'):,} "
        f"percent signs and a single '&' from a signed-in user (answered {response.status}); "
        f"the form cap allows {FORM_MAX_BYTES / len(body):.1f}x that"
    )


# --------------------------------------------------------------------------------------------
# The fix: the body guard refuses a urlencoded body of more than FORM_MAX_PERCENT_SIGNS ``%``
# --------------------------------------------------------------------------------------------

#: A write route of every app (compose has three), posted the way the page's scripts post them
#: (the token in ``X-CSRF-Token``): none of them may read a form past the limit.
EVERY_APP_ROUTE = [
    "/mail/compose/save",
    "/mail/compose/send",
    "/mail/compose/discard",
    "/mail/actions/mark-read",
    "/contacts/delete",
    "/notes/new",
    "/reminders/new",
    "/calendar/settings",
    "/settings/browsers/signout-others",
    "/prefs/timezone",
]

#: The largest compose body in the suite is ``test_bodyguard.py``'s "about a megabyte of markup";
#: the limit keeps at least this many times its escapes (the guard's "Sizes" has the reasons).
HEADROOM = 2


def _flood(token: str | None, escapes: int) -> bytes:
    """A form of ``escapes`` bare ``%`` in one field, as a plain HTML form posts it: the CSRF
    token in a field (``None``: no token), no header."""
    lead = b"" if token is None else b"csrf_token=" + token.encode() + b"&"
    return lead + b"x=" + b"%" * escapes


async def _post(
    harness: WebHarness, path: str, body: bytes | AsyncIterator[bytes], **headers: str
) -> ClientResponse:
    """POST ``body`` as a urlencoded form from the signed-in browser and read the answer."""
    response = await harness.client.post(
        path,
        data=body,
        headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded", **headers},
        allow_redirects=False,
    )
    await response.read()
    return response


def _compose_form(body: str, compose_id: str) -> bytes:
    """What ``compose.js`` posts for a message to one remote address, as ``URLSearchParams``
    makes it (every byte outside ``A-Za-z0-9_.-~`` is a ``%XX``, a space is ``+``)."""
    fields = [
        ("compose_id", compose_id),
        ("from", ""),
        ("subject", "Long"),
        ("to", "far@example.invalid"),
        ("body", body),
    ]
    return urlencode(fields).encode()


def test_dos2_the_percent_signs_are_counted_in_the_raw_body() -> None:
    assert percent_signs(b"") == 0
    assert percent_signs(b"a=b&c=d+e") == 0
    assert percent_signs(b"a=%41%%&b=%E4%B8%AD") == 6


@pytest.mark.parametrize("sent", ["right", "wrong", "none"])
async def test_dos2_a_form_past_the_percent_limit_is_a_400_whatever_its_csrf_token(
    make_web: WebFactory,  # noqa: F811
    sent: str,
) -> None:
    """The answer is the guard's 400 and not the CSRF check's 403: the guard runs first, so a
    form past the limit is never parsed to look for its token."""
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    field = {"right": token, "wrong": "0" * len(token), "none": None}[sent]
    response = await _post(
        harness, "/mail/prefs/threads", _flood(field, FORM_MAX_PERCENT_SIGNS + 1)
    )
    assert response.status == 400, await response.text()


async def test_dos2_nothing_parses_a_form_past_the_limit_and_one_at_it_is_parsed_as_before(
    make_web: WebFactory,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The limit is exact, and it is checked before aiohttp decodes anything: a spy on
    ``request.post()`` (the CSRF check's and the handler's reader) sees no call for a form one
    escape past the limit, and sees the parse of a form exactly at it, which is answered (303)."""
    parsed: list[str] = []
    original = web.BaseRequest.post

    async def spy(self: web.BaseRequest) -> MultiDictProxy[Any]:
        parsed.append(self.path)
        return await original(self)

    monkeypatch.setattr(web.BaseRequest, "post", spy)
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    over = await _post(harness, "/mail/prefs/threads", _flood(token, FORM_MAX_PERCENT_SIGNS + 1))
    assert over.status == 400
    assert parsed == [], "a form past the limit was parsed"
    at = await _post(harness, "/mail/prefs/threads", _flood(token, FORM_MAX_PERCENT_SIGNS))
    assert at.status == 303
    assert parsed and set(parsed) == {"/mail/prefs/threads"}


@pytest.mark.parametrize("path", EVERY_APP_ROUTE)
async def test_dos2_every_route_refuses_a_form_past_the_limit_compose_included(
    make_web: WebFactory,  # noqa: F811
    path: str,
) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    response = await _post(
        harness, path, _flood(None, FORM_MAX_PERCENT_SIGNS + 1), **{"X-CSRF-Token": token}
    )
    assert response.status == 400, (path, await response.text())
    below = await _post(
        harness, path, _flood(None, FORM_MAX_PERCENT_SIGNS // 100), **{"X-CSRF-Token": token}
    )
    assert below.status != 400, f"{path}: a form far below the limit was refused as too big"


async def test_dos2_a_chunked_form_past_the_limit_is_counted_like_any_other(
    make_web: WebFactory,  # noqa: F811
) -> None:
    harness = await make_web()
    token = await harness.csrf_token(harness.client)

    async def pieces() -> AsyncIterator[bytes]:
        yield b"x="
        for _ in range(10):
            yield b"%" * (FORM_MAX_PERCENT_SIGNS // 10)
        yield b"%"  # one past

    response = await _post(harness, "/mail/prefs/threads", pieces(), **{"X-CSRF-Token": token})
    assert response.status == 400


async def test_dos2_a_form_below_the_limit_with_a_wrong_token_is_refused_as_before(
    make_web: WebFactory,  # noqa: F811
) -> None:
    """Below the limit nothing changed: a big form is read for its token like any other, and a
    wrong, a missing or a cross-origin one is the CSRF check's 403 as before."""
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    wrong = "0" * len(token)
    size = FORM_MAX_PERCENT_SIGNS // 2
    field = await _post(harness, "/mail/prefs/threads", _flood(wrong, size))
    header = await _post(
        harness, "/mail/prefs/threads", _flood(None, size), **{"X-CSRF-Token": wrong}
    )
    missing = await _post(harness, "/mail/prefs/threads", _flood(None, size))
    elsewhere = await _post(
        harness, "/mail/prefs/threads", _flood(token, size), Origin="https://evil.example"
    )
    assert [r.status for r in (field, header, missing, elsewhere)] == [403, 403, 403, 403]
    ok = await _post(harness, "/mail/prefs/threads", _flood(token, size))
    assert ok.status == 303


async def test_dos2_the_largest_compose_body_measured_still_saves_and_sends(
    make_web: WebFactory,  # noqa: F811
) -> None:
    """``test_bodyguard.py::test_a_compose_save_with_a_large_body_still_works`` posts about a
    megabyte of markup that is nearly half escapes (360 000 of them): the biggest body a test
    calls legitimate. It still saves and sends, with ``HEADROOM`` times room to the limit."""
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    body = "<p>" + "caf\u00e9 &amp; <b>x</b> " * 40_000 + "</p>"
    assert percent_signs(_compose_form(body, "a" * 32)) * HEADROOM <= FORM_MAX_PERCENT_SIGNS
    saved = await _post(
        harness, "/mail/compose/save", _compose_form(body, "a" * 32), **{"X-CSRF-Token": token}
    )
    assert saved.status == 200, await saved.text()
    sent = await _post(
        harness, "/mail/compose/send", _compose_form(body, "b" * 32), **{"X-CSRF-Token": token}
    )
    assert sent.status == 200 and (await sent.json())["sent"]


async def test_dos2_a_long_non_ascii_message_near_the_limit_still_sends(
    make_web: WebFactory,  # noqa: F811
) -> None:
    """A message in a script whose letters are three bytes long is three escapes a character.
    One of just under the limit (here a third of a million characters, some 200 pages) is the
    longest the guard lets through, and it still sends."""
    harness = await make_web()
    token = await harness.csrf_token(harness.client)
    letters = (FORM_MAX_PERCENT_SIGNS - 100) // 3
    form = _compose_form("<p>" + "\u6587" * letters + "</p>", "c" * 32)
    escapes = percent_signs(form)
    assert FORM_MAX_PERCENT_SIGNS - 200 <= escapes <= FORM_MAX_PERCENT_SIGNS, escapes
    sent = await _post(harness, "/mail/compose/send", form, **{"X-CSRF-Token": token})
    assert sent.status == 200 and (await sent.json())["sent"], await sent.text()
    over = await _post(
        harness,
        "/mail/compose/send",
        _compose_form("<p>" + "\u6587" * (letters + 100) + "</p>", "d" * 32),
        **{"X-CSRF-Token": token},
    )
    assert over.status == 400, "a few hundred letters more is past the limit"
