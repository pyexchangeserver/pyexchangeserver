"""Helpers for the web UI tests; later items reuse :func:`assert_clean_markup`."""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urlsplit

from lxml import html as lxml_html

#: Attributes that run script from the markup (``onclick=`` and friends) -- never allowed.
_EVENT_ATTRIBUTE = re.compile(r"^on[a-z]+$", re.IGNORECASE)


def parse(markup: str) -> lxml_html.HtmlElement:
    """The document or fragment ``markup`` as an lxml tree (a fragment gets a wrapper element)."""
    return lxml_html.fromstring(markup)


def problems_in_markup(markup: str) -> list[str]:
    """What breaks the page's CSP discipline in server-rendered ``markup``.

    * a ``style`` attribute on any element (the CSP allows them only for the rich-text editor's
      own DOM edits; server views style through classes);
    * a ``<style>`` element;
    * an inline ``<script>`` (one without ``src``);
    * an ``on*=`` event-handler attribute, or an ``hx-on`` attribute (htmx's inline script);
    * a ``javascript:`` URL.
    """
    root = lxml_html.fromstring(markup)
    found: list[str] = []
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue  # a comment
        tag = element.tag.lower()
        if tag == "style":
            found.append("a <style> element")
        if tag == "script" and element.get("src") is None:
            found.append("an inline <script>")
        for name, value in element.attrib.items():
            lowered = name.lower()
            if lowered == "style":
                found.append(f"a style= attribute on <{tag}>")
            elif _EVENT_ATTRIBUTE.match(lowered):
                found.append(f"an {lowered}= attribute on <{tag}>")
            elif lowered.startswith(("hx-on", "data-hx-on")):
                found.append(f"an {lowered} attribute on <{tag}>")
            if lowered in ("href", "src", "action", "formaction", "hx-get", "hx-post") and (
                value.strip().lower().startswith("javascript:")
            ):
                found.append(f"a javascript: URL in {lowered}")
    return found


def assert_live_panes_ask_with_since(markup_or_tree: str | lxml_html.HtmlElement) -> None:
    """Every live pane in the markup (at least one) refreshes through ``hx-get=...&since=<its
    watermark>``, and no element carries ``hx-vals`` with ``since`` (htmx would hand it to every
    link inside the pane and push ``?since=N`` into the address bar)."""
    root = parse(markup_or_tree) if isinstance(markup_or_tree, str) else markup_or_tree
    panes = root.xpath("//*[@data-live-pane][@hx-get]")
    assert panes, "no live pane in the markup"
    for pane in panes:
        query = parse_qs(urlsplit(pane.get("hx-get")).query, keep_blank_values=True)
        assert query.get("since") == [pane.get("data-watermark")], pane.get("hx-get")
    for element in root.xpath("//*[@hx-vals]"):
        assert "since" not in json.loads(element.get("hx-vals")), element.get("hx-vals")


def alerts_in_forms(markup: str) -> list[bool]:
    """For each alert in ``markup``, whether it sits in a form. components.js keeps a settings sheet
    open on Escape for an alert in a form, whose refused values the page shows as the form's
    defaults; an alert outside a form holds back nothing typed."""
    root = lxml_html.fromstring(markup)
    return [bool(alert.xpath("ancestor::form")) for alert in root.xpath('//*[@role="alert"]')]


def assert_clean_markup(markup: str) -> None:
    """Fail when ``markup`` has a ``style=`` attribute, inline script, ``on*=`` handler, ..."""
    problems = problems_in_markup(markup)
    assert not problems, "markup breaks the CSP rules: " + "; ".join(sorted(set(problems)))


async def assert_cross_mailbox_404(  # noqa: ANN201 - aiohttp's ClientResponse
    intruder,  # noqa: ANN001 - a signed-in aiohttp client of a DIFFERENT mailbox
    owners_path: str,
    missing_path: str,
    *,
    method: str = "GET",
    **request_arguments,  # noqa: ANN003 - headers=, data= ... for the request
) -> None:
    """Spec §3.8: another mailbox's item or folder id is a plain 404, and the page is the very
    same one an id that exists nowhere gets (no way to tell the two apart).

    Every app item uses it once per route that takes an ``mid``/``fid``: ``intruder`` is a
    client signed in as a user who does NOT own ``owners_path``; ``missing_path`` is the same
    route with an id nobody has. For a POST pass the intruder's CSRF token and ``Origin`` in
    ``headers``.
    """
    foreign = await intruder.request(method, owners_path, **request_arguments)
    missing = await intruder.request(method, missing_path, **request_arguments)
    assert foreign.status == 404, f"{method} {owners_path} answered {foreign.status}, not 404"
    assert missing.status == 404
    assert await foreign.text() == await missing.text(), "the 404 pages differ"


async def assert_cross_mailbox_gone(  # noqa: ANN201 - aiohttp's ClientResponse
    intruder,  # noqa: ANN001 - a signed-in aiohttp client of a DIFFERENT mailbox
    owners_path: str,
    missing_path: str,
) -> None:
    """An open editor's check (``version_check_response``) for another mailbox's item, with the
    owner's own right change number, is byte for byte the answer for an id nobody has: ``200``
    ``gone`` (a 2xx, so the browser logs no error), same headers that matter, same body."""
    foreign = await intruder.get(owners_path)
    missing = await intruder.get(missing_path)
    seen = []
    for response in (foreign, missing):
        seen.append(
            (
                response.status,
                await response.read(),
                response.headers.get("Content-Type"),
                response.headers.get("Cache-Control"),
            )
        )
    assert seen[0] == seen[1], "the answers differ"
    assert seen[0][:2] == (200, b"gone")
