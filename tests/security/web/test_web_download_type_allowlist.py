"""The download route serves most stored attachment types under their own type.

Attacker: a hostile external sender (mail on port 25; no credentials, no session). Victim: a
signed-in web user who opens the attachment. The sender chooses the attachment's ``Content-Type``
and the server stores it as written.

``web/apps/mail/routes.py`` ``_safe_download_type`` is a DENY list: a stored type is served as
``application/octet-stream`` only when it is not a plain ``type/subtype`` or contains one of
``html``, ``xml``, ``javascript``, ``ecmascript``, ``svg``, ``xsl``. Every other type is sent as
the sender wrote it, so the route's safety rests on the words somebody thought of (three
types were missed and are now refused: ``text/jscript``, ``text/livescript``, ``text/css``).

What was worked out (by reading the Fetch Standard's nosniff rule, the page policy and the
route; no browser was run for this row): with ``X-Content-Type-Options: nosniff``, the page policy
(``script-src 'self'``, ``style-src 'self'``, no ``wasm-unsafe-eval``, ``object-src 'none'``),
``Content-Disposition: attachment`` and the response's own ``sandbox`` policy, none of the types
below can be loaded as script or style or rendered in a frame, and each would need a page that
already runs the sender's code (``EventSource``, ``WebAssembly.instantiateStreaming``, ``fetch``)
or injected markup to do anything with it. So this is hardening, not a hole: no path was found,
and with those three types refused and the fetch-metadata gate it adds little. The
browser check can take these four types as extra controls.

Secure behaviour asserted: an attachment typed with one of the three types below, which no
download ever needs and which a browser API keys on (``application/wasm`` for streaming
compilation, ``text/event-stream`` for ``EventSource`` (the page loads the htmx SSE extension),
``application/json`` for ``fetch`` consumers and JSON modules), comes back as
``application/octet-stream``: a type is served as itself only if a list of known download types
says so. The saved file name comes from ``Content-Disposition``, so a user sees no difference.

NOT asserted: ``multipart/x-mixed-replace`` (named by the finding) cannot be reached by mail at
all: ``content/mime.py`` ``_walk`` never makes a ``multipart/*`` entity an attachment (a container
is walked into, one without a boundary is read as body text), and TNEF types come from a tag or a
file-name guess. Only a signed-in user's own upload (web compose, EWS CreateAttachment, an EAS
draft) can store it, and it is then served to that user alone. ``application/pdf`` and
``text/plain`` (also named) stay as they are.
``tests/web/mail/test_downloads_and_frames.py`` pins ``application/pdf`` and the macro-enabled
Excel type as preserved, and the plan rejects "always octet-stream"; the second test keeps those
two as controls so an allowlist cannot be satisfied by throwing the types away. If the allowlist
the fix chooses keeps ``application/json``, drop that one case.
"""

from __future__ import annotations

import pytest
from lxml import html as lxml_html

from web.conftest import make_web  # noqa: F401  (the fixture, from tests/web/conftest.py)
from web.harness import WebFactory
from web.mail.helpers import Mail, build_message

PAYLOAD = b'{"sec1": "web-2"}'

#: Types with a browser API of their own that no mail attachment should be served as.
NOT_FOR_DOWNLOAD = (
    "application/json",
    "application/wasm",
    "text/event-stream",
)
#: Ordinary document types, pinned as preserved by the existing download-type test.
DOCUMENTS = (
    "application/pdf",
    "application/vnd.ms-excel.sheet.macroenabled.12",
)


async def _download(make_web: WebFactory, ctype: str):  # noqa: ANN202, F811
    """Deliver a message whose attachment is typed ``ctype``; follow the reader pane's link."""
    harness = await make_web(dev=False)  # production-like: no dev routes, __Host- cookies
    mail = Mail(harness)
    mid = mail.deliver(
        build_message(subject="sec1 web-2", attachments=[("payload.bin", ctype, PAYLOAD)])
    )
    fragment = await harness.client.get(f"/mail/message/{mid}", headers={"HX-Request": "true"})
    assert fragment.status == 200
    links = lxml_html.fromstring(f"<div>{await fragment.text()}</div>").xpath(
        '//a[contains(@class, "mail-file")]/@href'
    )
    assert len(links) == 1, links
    response = await harness.client.get(links[0])
    assert response.status == 200
    assert await response.read() == PAYLOAD  # it is the sender's attachment that came back
    return response


@pytest.mark.parametrize("ctype", NOT_FOR_DOWNLOAD)
async def test_web2_a_type_with_a_browser_api_is_not_served_under_its_own_type(
    make_web: WebFactory,  # noqa: F811
    ctype: str,
) -> None:
    """The sender's attachment typed ``ctype`` must come back as ``application/octet-stream``."""
    response = await _download(make_web, ctype)
    served = response.headers["Content-Type"]
    assert served == "application/octet-stream", (
        f"the sender's attachment typed {ctype!r} is served from the web origin as Content-Type "
        f"{served!r} (X-Content-Type-Options: {response.headers.get('X-Content-Type-Options')!r}, "
        f"Content-Disposition: {response.headers.get('Content-Disposition')!r}); the route's "
        "deny list passes any type it has no word for"
    )


@pytest.mark.parametrize("ctype", DOCUMENTS)
async def test_web2_control_ordinary_documents_keep_their_type(
    make_web: WebFactory,  # noqa: F811
    ctype: str,
) -> None:
    """Control (passes today, must stay green): the types an existing test pins as preserved."""
    response = await _download(make_web, ctype)
    assert response.headers["Content-Type"] == ctype
