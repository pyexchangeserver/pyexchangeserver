"""Request-body limits, applied before anything parses a body.

Why
    aiohttp parses a urlencoded form into a ``MultiDict`` ON THE EVENT LOOP, which the web
    listener shares with EAS, EWS and SMTP, and ``MultiDict`` insertion is quadratic in REPEATED
    keys (multidict 6.7.1: 10 000 repeated fields 0.1 s, 40 000 2.5 s, 100 000 12 s; a multipart
    body with many parts of one name is the same insert). A body of ``a&a&a&...`` therefore
    freezes the whole mail server for as long as it is long, and the first reader of a form is the
    CSRF check, which runs before anything knows who is asking: an anonymous ``POST /signin`` with
    the pre-session cookie any ``GET /signin`` hands out was enough.

    The other cost is the percent escape: the decoder pays a step for every ``%``, and the CSRF
    check reads the form before it compares the token, so a signed-in user needs no valid token to
    make the loop do it. With ``urllib``'s decoder (aiohttp 3.14.1) 5 000 000 of
    them held the loop for 1 to 4 s; with yarl's (3.14.5, the locked one) a form of the 24 MiB
    cap made of nothing else still does for about half a second.

What this does
    :func:`body_guard` is a middleware placed after the session gate and BEFORE the CSRF check. For
    every request that carries a body it checks, without parsing anything:

    * the body is not compressed (a browser never compresses a request body);
    * its declared ``Content-Length`` is within the route's byte cap (``413``), and a body with
      no ``Content-Length`` (chunked) is read only where the app-wide ``client_max_size`` bounds
      it, never on a public route or an upload (``411``);
    * a urlencoded body is read ONCE (aiohttp caches it, so the later ``request.post()`` reuses
      it), is UTF-8, and holds at most the route's number of field separators and at most
      :data:`FORM_MAX_PERCENT_SIGNS` percent signs (``400``);
    * a multipart body is only accepted where a handler streams it
      (:data:`UPLOAD_ROUTES`, ``request.multipart()`` with its own byte counter); every other
      route answers ``415``, because ``request.post()`` would buffer and insert every part;
    * a body of ``httpguard.HUGE_REQUEST_BYTES`` (16 MiB) or more, or of no declared length, is
      read, here or by the handler, only when fewer than ``httpguard.HUGE_REQUESTS_AT_ONCE`` (two)
      such requests are in progress -- on any protocol: the turns of the front door,
      held until the response is computed. A turn
      is taken after the session gate, so an anonymous visitor never waits for it or reads
      anything, and after the checks above, which refuse without reading a body. A form of no
      declared length (chunked) gives the turn back as soon as it has been read, if it is small;
      a streamed upload keeps it to the end.

    Three tiers of caps: a PUBLIC route (the sign-in forms; a visitor needs no session) takes
    :data:`PUBLIC_FORM_MAX_BYTES`; a signed-in form post :data:`FORM_MAX_BYTES` and
    :data:`FORM_MAX_FIELDS`; an upload the configured ``PYEXCHANGE_WEB_MAX_BODY`` plus the
    multipart framing. A request to a route that needs a session never gets here without one
    (the gate answers it first), so an anonymous visitor can only ever make the server read the
    small public cap.

Sizes
    The largest legitimate urlencoded body is a compose or notes autosave: the draft body is cut
    to ``MAX_BODY_CHARS`` (2 000 000) characters, and percent-encoding makes one character up to
    9 bytes (a three-byte UTF-8 character, each byte ``%XX``). The largest field count is a bulk
    action on :data:`FORM_MAX_FIELDS` / 4 = 500 ids (``MAX_TARGETS``) plus the form's few other
    fields; a compose has at most 200 recipients. The cost of a body at the field cap is
    asserted in ``tests/web/test_bodyguard.py``.

    The most percent signs, :data:`FORM_MAX_PERCENT_SIGNS`: a letter of three UTF-8 bytes is three
    of them, so 1 000 000 is a message of 330 000 Chinese characters (some 200 pages). English
    prose is one in ten characters; the densest compose body in the tests (a megabyte of markup)
    is 45%, which puts all 2 000 000 characters of ``MAX_BODY_CHARS`` at 900 000, still under.
    A calendar event's notes at their cap (100 000 characters) in Chinese are 300 000. At the
    limit the decoder costs the loop 20 to 40 ms (yarl's; with ``urllib``'s it was 0.3 to 1 s).
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from aiohttp import web

from ...config import Config
from ...httpguard import huge_request_turn
from .security import SAFE_METHODS

logger = logging.getLogger(__name__)

#: Content types ``request.post()`` parses as a urlencoded form (an absent type counts as one).
FORM_TYPES = frozenset({"", "application/x-www-form-urlencoded"})
MULTIPART_TYPE = "multipart/form-data"
#: Charsets whose bytes keep ``&`` and ``;`` as themselves, so counting them in the raw body
#: counts the fields (UTF-7, UTF-16 and EBCDIC code pages would hide them).
FORM_CHARSETS = frozenset({"utf-8", "utf8", "us-ascii", "ascii"})

#: A public route (a visitor without a session may post it): the sign-in and code forms.
PUBLIC_FORM_MAX_BYTES = 16 * 1024
PUBLIC_FORM_MAX_FIELDS = 32
#: A signed-in urlencoded post (see "Sizes" above).
FORM_MAX_BYTES = 24 * 1024 * 1024
FORM_MAX_FIELDS = 2000
#: The most ``%`` in any urlencoded post (the decoder pays a step for each; see "Sizes" above).
FORM_MAX_PERCENT_SIGNS = 1_000_000
#: Routes that stream a multipart body (``request.multipart()``) and bound it themselves.
UPLOAD_ROUTES = frozenset({"/mail/compose/attach"})
#: Room for the multipart framing around a file of the largest allowed size.
UPLOAD_OVERHEAD_BYTES = 1024 * 1024

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


@dataclass(frozen=True, slots=True)
class BodyLimits:
    """The byte, field and percent-sign caps of one web app."""

    public_bytes: int
    public_fields: int
    form_bytes: int
    form_fields: int
    upload_bytes: int
    percent_signs: int

    @classmethod
    def for_config(cls, config: Config) -> BodyLimits:
        """The caps for ``config``: never above ``PYEXCHANGE_WEB_MAX_BODY`` (a form cannot be
        bigger than the biggest thing the server takes)."""
        form = min(FORM_MAX_BYTES, config.web_max_body_bytes)
        return cls(
            public_bytes=min(PUBLIC_FORM_MAX_BYTES, form),
            public_fields=PUBLIC_FORM_MAX_FIELDS,
            form_bytes=form,
            form_fields=FORM_MAX_FIELDS,
            upload_bytes=config.web_max_body_bytes + UPLOAD_OVERHEAD_BYTES,
            percent_signs=FORM_MAX_PERCENT_SIGNS,
        )


def field_separators(body: bytes) -> int:
    """How many ``&`` and ``;`` the body holds: an upper bound of its field count minus one."""
    return body.count(b"&") + body.count(b";")


def percent_signs(body: bytes) -> int:
    """How many ``%`` the body holds: the most escapes the decoder can be made to resolve."""
    return body.count(b"%")


def body_guard(limits: BodyLimits, public: frozenset[str]) -> Callable[..., Awaitable]:
    """The middleware (see the module docstring). ``public`` is the set of route patterns a
    visitor without a session may reach (``sessions.PUBLIC_ROUTES``)."""

    def refuse(request: web.Request, error: web.HTTPException, why: str) -> web.HTTPException:
        logger.warning("web request body refused: %s (%s)", why, request.method)
        return error

    @web.middleware
    async def guard(request: web.Request, handler: Handler) -> web.StreamResponse:
        resource = request.match_info.route.resource
        if request.method in SAFE_METHODS or resource is None or not request.body_exists:
            return await handler(request)  # no body, or no handler that reads one
        canonical = resource.canonical
        is_public = canonical in public
        content_type = request.content_type
        declared = request.content_length
        encoding = request.headers.get("Content-Encoding", "identity").strip().lower()
        if encoding not in ("", "identity"):
            raise refuse(request, web.HTTPUnsupportedMediaType(), "compressed request body")

        if content_type == MULTIPART_TYPE:
            if canonical not in UPLOAD_ROUTES or is_public:
                raise refuse(request, web.HTTPUnsupportedMediaType(), "multipart not accepted")
            cap = limits.upload_bytes
        else:
            cap = limits.public_bytes if is_public else limits.form_bytes
        if declared is None:
            # Chunked. Only a signed-in urlencoded post is read here, and ``read()`` stops it at
            # ``client_max_size`` (= ``form_bytes``); nothing else may stream without a length.
            if is_public or content_type == MULTIPART_TYPE:
                raise refuse(request, web.HTTPLengthRequired(), "no Content-Length")
        elif declared > cap:
            raise refuse(request, web.HTTPRequestEntityTooLarge(cap, declared), "body too large")

        charset = (request.charset or "utf-8").lower()
        if content_type in FORM_TYPES and charset not in FORM_CHARSETS:
            raise refuse(request, web.HTTPUnsupportedMediaType(), "form charset")

        async with huge_request_turn(request) as turn:
            if content_type in FORM_TYPES:
                body = await request.read()  # cached: the CSRF check and the handler reuse it
                turn.body_read(len(body))  # a chunked form that is small goes on without the turn
                if len(body) > cap:
                    raise refuse(
                        request, web.HTTPRequestEntityTooLarge(cap, len(body)), "too large"
                    )
                fields = limits.public_fields if is_public else limits.form_fields
                if field_separators(body) > fields:
                    raise refuse(request, web.HTTPBadRequest(), "too many form fields")
                if percent_signs(body) > limits.percent_signs:
                    raise refuse(request, web.HTTPBadRequest(), "too many percent signs")
                try:
                    body.decode(charset)  # what ``post()`` will do: fail here as a 400, not a 500
                except UnicodeDecodeError:
                    raise refuse(request, web.HTTPBadRequest(), "form is not valid text") from None
            return await handler(request)

    return guard
