"""Live panes and the "changed elsewhere" notice.

A pane that shows mailbox data is wrapped in :func:`live_pane`. It carries the watermark it was
rendered at; when the page's ``/live`` stream says the mailbox changed, the pane asks its own URL
again, which carries that watermark as its ``since`` query parameter (:func:`refresh_url`). The
handler answers :func:`~pyexchangeserver.web.core.panes.unchanged_response`'s ``204`` when its
folder did not change (htmx then swaps nothing), else renders the pane again, which comes back
with the NEW watermark (the swap replaces the whole element: ``outerHTML``).

``live.js`` does the rest, with these attributes: a hidden tab defers the refresh to the next
focus; a pane that contains an element with ``data-live-editing`` (an open form, an editor with
unsaved text) is never re-rendered. Its :func:`changed_elsewhere_notice` is shown only when the
item that editor edits changed, which the editor says with ``data-live-check``:

* a URL (a read-only GET, ``cn`` = the change number the form holds): ``live.js`` asks it on every
  ``changed`` event; ``204`` = the item is as the form holds it, ``200`` with the body ``changed``
  or ``gone`` shows the notice, any other answer is "unknown" and shows nothing
  (:func:`~pyexchangeserver.web.core.panes.version_check_response`);
* :data:`NOTHING_TO_CHECK`: nothing the form edits can go stale (a new item): never the notice;
* no ``data-live-check``: the editor does not say, so any change shows the notice.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from htpy import Element, Node, button, div, span

from .icons import icon

#: The ``data-live-check`` of an editor with nothing that can go stale (the form of a NEW item).
NOTHING_TO_CHECK = "none"


def changed_elsewhere_notice(
    *, reload_url: str, target_id: str, message: str = "This changed somewhere else."
) -> Element:
    """The hidden bar ``live.js`` reveals over a pane that is being edited. Reload replaces the pane
    (``target_id``) with the newest version from ``reload_url`` (losing the edit, as asked)."""
    return div(".changed-elsewhere", hidden=True, role="status", data_changed_elsewhere=True)[
        icon("refresh-cw", class_="icon-small"),
        span[message],
        button(
            ".button",
            type="button",
            hx_get=reload_url,
            hx_target=f"#{target_id}",
            hx_swap="outerHTML",
        )["Reload"],
    ]


def refresh_url(url: str, watermark: int) -> str:
    """``url`` with ``since=<watermark>`` as its last query parameter (replacing any ``since``).

    A pane's refresh carries its watermark in its own URL, not in ``hx-vals``: htmx merges the
    ``hx-vals`` of EVERY ancestor into any request a descendant makes (``hx-disinherit`` does not
    stop that), so a link inside the pane would have pushed ``/x?since=183`` into the address
    bar."""
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != "since"]
    query.append(("since", str(watermark)))
    return urlunsplit(parts._replace(query=urlencode(query)))


def live_pane(
    pane_id: str,
    *,
    url: str,
    watermark: int,
    content: Node,
    class_: str = "",
) -> Element:
    """``content`` wrapped so it refreshes itself when the mailbox changes.

    ``url`` is what the pane re-fetches (the same URL that rendered it, its query included; the
    pane's ``hx-get`` is that URL plus ``since=<watermark>``, the Reload button's is ``url`` alone);
    ``watermark`` is the mailbox watermark read in the same snapshot as ``content`` (put it in the
    SAME ``dbwork.read`` as the pane's data, or a change between the two reads is lost).

    ``hx-disinherit="*"``: the pane's own ``hx-target="this"`` / ``hx-swap="outerHTML"``
    must not be inherited by the links and forms inside it -- htmx passes an ancestor's attributes
    down, so a row link with only ``hx-target`` set would replace its target's whole element
    (found in the browser on the Contacts list, 2026-10-18).
    """
    classes = f".live-pane {class_}".rstrip().replace(" ", ".")
    return div(
        f"#{pane_id}{classes}",
        data_live_pane=True,
        data_watermark=str(watermark),
        hx_get=refresh_url(url, watermark),
        hx_trigger="sse:changed",
        hx_target="this",
        hx_swap="outerHTML",
        hx_sync="this:replace",
        hx_disinherit="*",
    )[
        changed_elsewhere_notice(reload_url=url, target_id=pane_id),
        content,
    ]
