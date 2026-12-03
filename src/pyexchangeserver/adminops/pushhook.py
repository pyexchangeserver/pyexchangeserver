"""Pushing an admin notice to the phone through the helper's ntfy (the plug is
:data:`pyexchangeserver.adminops.notices.NTFY_HOOK`).

What leaves the machine is a fixed sentence per kind of notice: never an IP, a browser or free text
from outside (the ntfy topic is a secret shared with a public server, and the notice that matters
is in the admins' Inbox). A sending-rule change says only which of two fixed things happened (a rule
added or turned on, or one awaiting its owner's confirmation), never whose: the admin finds the
account on Admin > Forwarding. The push runs in
its own thread so the transaction that raised the notice never waits for the helper or the network,
and any failure - helper absent, ntfy not set up, ntfy down - is logged at debug and ignored.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable
from typing import Protocol

from .helperclient import HelperClient
from .notices import Notice

log = logging.getLogger(__name__)


class Pusher(Protocol):
    """What the hook needs of the helper client (a test passes a fake)."""

    async def alerts_send(
        self, *, title: str, message: str, priority: str = "default"
    ) -> object: ...


TITLE = "pyexchangeserver admin"
SENTENCES: dict[str, tuple[str, str]] = {
    "elevation-new-address": ("An admin opened the admin from a new address.", "high"),
    "admin-granted": ("An admin role was granted.", "high"),
    "admin-revoked": ("An admin role was taken away.", "high"),
    "password-reset": ("An admin reset a user's password.", "default"),
    "sending-cap": ("A mailbox's rules reached the hourly sending limit.", "default"),
}
FALLBACK = ("There is a new notice in the admin Inbox.", "default")


#: A sending-rule change: the sentence for each fixed ``detail`` (anything else gets the first).
SENDING_RULE = {
    "added or turned on": "A rule that sends mail was added or turned on; see Admin > Forwarding.",
    "awaiting confirmation": (
        "A rule that sends mail is awaiting its owner's confirmation; see Admin > Forwarding."
    ),
}


def sentence_for(notice: Notice) -> tuple[str, str]:
    """The text and priority pushed for ``notice``: fixed by its kind (and, for a sending-rule
    change, by which of two things happened), so no free text and no address of it leaves."""
    if notice.kind == "sending-rule":
        default = SENDING_RULE["added or turned on"]
        return (SENDING_RULE.get(notice.detail or "", default), "high")
    return SENTENCES.get(notice.kind, FALLBACK)


def make_hook(
    client_factory: Callable[[], Pusher] = HelperClient,
    *,
    run: Callable[[Callable[[], None]], None] | None = None,
) -> Callable[[Notice], None]:
    """The function to assign to ``NTFY_HOOK``. ``run`` starts the push (default: a daemon
    thread); a test passes one that calls it at once."""

    def push(message: str, priority: str) -> None:
        try:
            asyncio.run(
                client_factory().alerts_send(title=TITLE, message=message, priority=priority)
            )
        except Exception as error:  # noqa: BLE001 - a push must never cost anyone anything
            log.debug("the ntfy push was not made: %s", type(error).__name__)

    def start(work: Callable[[], None]) -> None:
        threading.Thread(target=work, name="ntfy-push", daemon=True).start()

    runner = run or start

    def hook(notice: Notice) -> None:
        message, priority = sentence_for(notice)
        runner(lambda: push(message, priority))

    return hook
