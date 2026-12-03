"""An attachment is served from the web origin with a type a browser runs as script or applies as
a stylesheet.

Attacker: a hostile external sender (mail on port 25; no credentials, no session). Victim: a
signed-in web user. The sender gives an attachment a ``Content-Type`` from the WHATWG MIME Sniffing
Standard's "JavaScript MIME type" list, or ``text/css``; the mail is delivered like any other.

``web/apps/mail/routes.py`` ``_safe_download_type`` is meant to guarantee that no stored attachment
is ever served from the webmail origin as script or as a stylesheet: the page policy is
``script-src 'self'; style-src 'self'``, so such a file on the origin is a same-origin script or
style gadget for any markup injection (inline script is what the policy keeps out). It refuses a
type that CONTAINS ``html``, ``xml``, ``javascript``, ``ecmascript``, ``svg`` or ``xsl``; a type
that merely MEANS JavaScript or CSS without those words (``text/jscript``, ``text/livescript``,
``text/css``) goes through unchanged. ``X-Content-Type-Options: nosniff`` does not help: with it the
browser demands exactly those types, and these are the right ones.

Secure behaviour asserted: for each of the sixteen JavaScript MIME type essences and for
``text/css`` the download route serves the stored attachment as ``application/octet-stream``.
Before the fix fourteen of the seventeen cases already passed (the word list covers them);
``text/jscript``, ``text/livescript`` and ``text/css`` fail.
"""

from __future__ import annotations

import pytest
from lxml import html as lxml_html

from pyexchangeserver.web.apps.mail import routes as mail_routes
from web.conftest import make_web  # noqa: F401  (the fixture, from tests/web/conftest.py)
from web.harness import WebFactory, WebHarness
from web.mail.helpers import PNG, Mail, build_message

#: The "JavaScript MIME type" essences of the WHATWG MIME Sniffing Standard (section "MIME type
#: groups"): the only types a browser accepts for ``<script src>`` under ``nosniff``.
JAVASCRIPT_MIME_TYPES = (
    "application/ecmascript",
    "application/javascript",
    "application/x-ecmascript",
    "application/x-javascript",
    "text/ecmascript",
    "text/javascript",
    "text/javascript1.0",
    "text/javascript1.1",
    "text/javascript1.2",
    "text/javascript1.3",
    "text/javascript1.4",
    "text/javascript1.5",
    "text/jscript",
    "text/livescript",
    "text/x-ecmascript",
    "text/x-javascript",
)

#: What a page that loads the download as a script would run (the stylesheet case: its rule).
PAYLOAD = b"/* sec1 web-1 */ document.title = 'same-origin script'; body { color: red }"


@pytest.mark.parametrize("ctype", [*JAVASCRIPT_MIME_TYPES, "text/css"])
async def test_web1_an_attachment_is_never_served_from_the_origin_as_script_or_stylesheet(
    make_web: WebFactory,  # noqa: F811
    ctype: str,
) -> None:
    """The sender's attachment typed ``ctype`` must come back as ``application/octet-stream``."""
    harness = await make_web(dev=False)  # production-like: no dev routes, __Host- cookies
    mail = Mail(harness)
    mid = mail.deliver(
        build_message(subject="sec1 web-1", attachments=[("payload.bin", ctype, PAYLOAD)])
    )

    # The link the reader pane shows for the attachment, followed the way a click does.
    fragment = await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    assert fragment.status == 200
    links = lxml_html.fromstring(f"<div>{await fragment.text()}</div>").xpath(
        '//a[contains(@class, "mail-file")]/@href'
    )
    assert len(links) == 1, links
    response = await harness.client.get(links[0])
    assert response.status == 200
    assert await response.read() == PAYLOAD  # it is the sender's attachment that came back

    served = response.headers["Content-Type"]
    assert served == "application/octet-stream", (
        f"the sender's attachment typed {ctype!r} is served from the web origin as "
        f"Content-Type {served!r} (X-Content-Type-Options: "
        f"{response.headers.get('X-Content-Type-Options')!r}; page policy script-src 'self', "
        f"style-src 'self'): a same-origin <script src> / <link rel=stylesheet> to {links[0]} "
        f"runs / applies it"
    )


# ---- the type guard reads a stored type as a browser does, and leaves ordinary types alone -------


@pytest.mark.parametrize(
    "stored",
    [
        "TEXT/JAVASCRIPT",
        "Text/JScript; charset=utf-8",
        "text/livescript ;x=y",
        " text/CSS ",
        "Text/Css; charset=UTF-8",
        "application/X-ECMAScript;version=1.8",
    ],
)
def test_web1_the_type_guard_ignores_case_spaces_and_parameters(stored: str) -> None:
    assert mail_routes._safe_download_type(stored) == "application/octet-stream"


@pytest.mark.parametrize("stored", ["text/javascript1.6", "text/javascript1.7"])
def test_web1_the_two_more_javascript_names_in_chromiums_build_are_refused(stored: str) -> None:
    """Chromium's binary names these besides the specification's sixteen (WebKit's does not): the
    word ``javascript`` refuses them, and this keeps whatever replaces the word list doing so."""
    assert mail_routes._safe_download_type(stored) == "application/octet-stream"


@pytest.mark.parametrize(
    "stored,served",
    [
        ("application/pdf", "application/pdf"),
        ("Application/PDF; name=x", "application/pdf"),
        ("text/plain; charset=utf-8", "text/plain"),
        ("text/csv", "text/csv"),  # not text/css
        ("text/calendar", "text/calendar"),
        ("application/zip", "application/zip"),
        ("application/msword", "application/msword"),
        ("application/vnd.ms-excel", "application/vnd.ms-excel"),
        (
            "application/vnd.ms-excel.sheet.macroEnabled.12",
            "application/vnd.ms-excel.sheet.macroenabled.12",
        ),
        ("image/png", "image/png"),
        ("audio/mpeg", "audio/mpeg"),
        ("application/octet-stream", "application/octet-stream"),
    ],
)
def test_web1_control_ordinary_types_are_still_sent_under_their_own_type(
    stored: str, served: str
) -> None:
    """Passes before and after the fix: the refusal is exactly the seventeen types, no more."""
    assert mail_routes._safe_download_type(stored) == served


# ---- the attachment route also refuses what the browser says is a script or stylesheet ----

#: The ``Sec-Fetch-Dest`` of a request that loads the response as code or as a stylesheet: the
#: Fetch Standard's script-like destinations (a script or module, a dedicated, shared or service
#: worker, an audio or paint worklet) and ``style``; the last two are ``script`` and ``style``
#: in other case.
CODE_DESTINATIONS = (
    "script",
    "style",
    "worker",
    "sharedworker",
    "serviceworker",
    "audioworklet",
    "paintworklet",
    "Script",
    "STYLE",
)

#: What a page, a browser or a tool really sends for an attachment URL, and a destination nobody
#: has invented yet: none of these loads the file as code, so none is refused.
NOT_CODE = {
    "a click on the download link": {
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-User": "?1",
    },
    "an img": {
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "no-cors",
        "Sec-Fetch-Dest": "image",
    },
    "a fetch()": {
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Dest": "empty",
    },
    "a frame": {
        "Sec-Fetch-Site": "same-origin",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Dest": "iframe",
    },
    "no fetch metadata (an older browser, a tool)": {},
    "the site only": {"Sec-Fetch-Site": "same-origin"},
    "a destination not yet invented": {"Sec-Fetch-Dest": "frobnicate"},
}


async def _attachment_link(factory: WebFactory, ctype: str, data: bytes) -> tuple[WebHarness, str]:
    """A signed-in user with one message that has one attachment; the reader pane's link to it."""
    harness = await factory(dev=False)  # production-like: no dev routes, __Host- cookies
    mid = Mail(harness).deliver(
        build_message(subject="sec1 web-3", attachments=[("payload.bin", ctype, data)])
    )
    fragment = await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    assert fragment.status == 200
    links = lxml_html.fromstring(f"<div>{await fragment.text()}</div>").xpath(
        '//a[contains(@class, "mail-file")]/@href'
    )
    assert len(links) == 1, links
    return harness, links[0]


@pytest.mark.parametrize("destination", CODE_DESTINATIONS)
async def test_web3_a_fetch_for_a_script_stylesheet_or_worker_is_refused(
    make_web: WebFactory,  # noqa: F811
    destination: str,
) -> None:
    """A second layer: it holds whatever the stored type is. The PDF is a type the type guard lets
    through, so only the destination can refuse it; the same link followed the way a click follows
    it is served."""
    harness, link = await _attachment_link(make_web, "application/pdf", PAYLOAD)
    clicked = await harness.client.get(link, headers=NOT_CODE["a click on the download link"])
    assert clicked.status == 200
    assert await clicked.read() == PAYLOAD

    response = await harness.client.get(
        link, headers={"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": destination}
    )
    assert response.status == 404, (
        f"a request for {link} with Sec-Fetch-Dest: {destination} was answered {response.status}: "
        f"the attachment route serves a file to a page that loads it as code"
    )
    assert PAYLOAD not in await response.read()


async def test_web3_a_refused_fetch_gets_the_answer_for_a_missing_attachment(
    make_web: WebFactory,  # noqa: F811
) -> None:
    """A refused fetch is answered as an attachment that is not there, as the body URL answers a
    frame that is not ours: nothing about the file."""
    harness, link = await _attachment_link(make_web, "application/pdf", PAYLOAD)
    missing = await harness.client.get(link.rsplit("/", 1)[0] + "/99")
    refused = await harness.client.get(link, headers={"Sec-Fetch-Dest": "script"})
    assert refused.status == missing.status == 404
    assert refused.headers["Content-Type"] == missing.headers["Content-Type"]
    assert await refused.read() == await missing.read()


@pytest.mark.parametrize("headers", NOT_CODE.values(), ids=list(NOT_CODE))
async def test_web3_a_download_is_served_as_before_unless_it_is_loaded_as_code(
    make_web: WebFactory,  # noqa: F811
    headers: dict[str, str],
) -> None:
    """The ways a download is really asked for (a click, an ``<img>``, ``fetch()``, a frame, a
    tool) get the file as before."""
    harness, link = await _attachment_link(make_web, "application/pdf", PAYLOAD)
    response = await harness.client.get(link, headers=headers)
    assert response.status == 200
    assert await response.read() == PAYLOAD
    assert response.headers["Content-Type"] == "application/pdf"
    assert response.headers["Content-Disposition"].startswith("attachment;")


async def test_web3_the_preview_picture_is_served_to_an_img_and_a_link_but_not_to_a_script(
    make_web: WebFactory,  # noqa: F811
) -> None:
    """The ``?inline=1`` preview keeps every answer an ``<img>``, its ``target=_blank`` link and a
    tool get. The refusal is made before the route decides between preview and download, so a
    script or stylesheet fetch of the preview URL is refused too (the page never makes one)."""
    harness, link = await _attachment_link(make_web, "image/png", PNG)
    preview = f"{link}?inline=1"
    for destination, status in (
        ("image", 200),
        ("document", 200),
        (None, 200),
        ("script", 404),
        ("style", 404),
    ):
        headers = {"Sec-Fetch-Dest": destination} if destination else {}
        response = await harness.client.get(preview, headers=headers)
        assert response.status == status, (destination, response.status)
        if status == 200:
            assert response.headers["Content-Type"] == "image/png"
            assert response.headers["Content-Disposition"].startswith("inline;")
            assert await response.read() == PNG
