"""Pushing an admin notice to the phone (the plug is
:data:`pyexchangeserver.adminops.notices.NTFY_HOOK`).

What leaves the machine is a fixed sentence per kind of notice: never an IP, a browser or free text
from outside (the ntfy topic is a secret shared with a public server, and the notice that matters
is in the admins' Inbox). A sending-rule change says only which of two fixed things happened (a rule
added or turned on, or one awaiting its owner's confirmation), never whose: the admin finds the
account on Admin > Forwarding.

There are two ways out (:func:`hook_for`). On systemd the root helper posts the sentence: the
address is in a file only root reads. A container has no helper, so the server posts it itself to
``PYX_NTFY_URL``, where the monitor's alerts go; compose.yaml gives it the monitor's own file
(:class:`DirectPusher`).

The hook is called when the transaction that raised the notice has committed, and the push runs in
its own thread, so nothing waits for the helper or the network. A push that fails is one WARNING
that says why and never where to: the address is the secret. Where alerts were never set up there
is nothing to fail, and nothing is said.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, Protocol
from urllib.parse import urlsplit

from ..config import Config
from . import notices
from .helperclient import HelperClient, HelperMissing, HelperRefused, HelperUnavailable
from .notices import Notice

log = logging.getLogger(__name__)

#: How long a container's POST waits for the alert server, in seconds ...
POST_LIMIT = 8.0
#: ... and how long a command that is done waits for its pushes (longer, so that a POST that got no
#: answer says so itself).
COMMAND_LIMIT = 10.0
#: What tells a stopped helper from none: its socket unit takes the socket away when it stops.
HELPER_UNIT = Path("/etc/systemd/system/pyx-admin-helper.socket")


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
    # (the notice goes to the mailbox's owner alone: there is none in the admin Inbox)
    "access-granted": ("An admin changed who can reach a mailbox.", "default"),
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


def is_web_address(url: str) -> bool:
    """Whether a push can go to ``url`` at all: http or https, a host, and none of what the standard
    library refuses to send to (a blank, a name and password, a letter beyond ASCII in the path)."""
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - raises ValueError on a malformed port
    except ValueError:
        return False
    return (
        parts.scheme in ("http", "https")
        and bool(parts.hostname)
        and "@" not in parts.netloc
        and (parts.path + parts.query).isascii()
        and url.isprintable()
        and " " not in url
    )


NOT_AN_ADDRESS = "PYX_NTFY_URL is not a web address"


def container_problem(config: Config) -> str | None:
    """Why this container cannot send alerts; ``None`` when it can. (What it was given is a secret:
    the log and the admin panel say this and never show the address.)"""
    if not config.ntfy_url:
        return "PYX_NTFY_URL is not set"
    return None if is_web_address(config.ntfy_url) else NOT_AN_ADDRESS


class NotAnAddressError(Exception):
    """``PYX_NTFY_URL`` holds something that no push can go to."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is a failure. Followed, it would make the POST a GET of some page: a 200, and no
    alert."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


class DirectPusher:
    """A container's way out: one POST to the monitor's address, as the monitor makes it
    (``send_ntfy`` in deployment/ops/pyxops/common.py). So an access token can be part of the
    address (``?auth=...``), and a proxy named in the environment is used, there as here."""

    def __init__(self, url: str) -> None:
        self._url = url

    async def alerts_send(self, *, title: str, message: str, priority: str = "default") -> object:
        if not is_web_address(self._url):
            raise NotAnAddressError
        request = urllib.request.Request(
            self._url,
            data=message.encode(),
            headers={"Title": title, "Priority": priority, "User-Agent": "pyx-ops"},
            method="POST",
        )
        # (It blocks: the event loop and the thread are this push's own.)
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=POST_LIMIT):
            return None


def _why(error: Exception) -> str | None:
    """Why a push failed, in words of our own: the text of an exception can hold the address, or
    what a stranger's server wrote. ``None``: alerts were never set up here, so nothing failed."""
    if isinstance(error, HelperMissing):
        return "the helper is stopped" if HELPER_UNIT.exists() else None
    if isinstance(error, HelperUnavailable):
        return "the helper did not answer"
    if isinstance(error, HelperRefused):
        return None if error.code == "not_configured" else f'the helper answered "{error.code}"'
    if isinstance(error, NotAnAddressError):
        return NOT_AN_ADDRESS
    if isinstance(error, urllib.error.HTTPError):
        return f"the alert server answered {error.code}"
    if isinstance(error, urllib.error.URLError) and isinstance(error.reason, Exception):
        error = error.reason
    if isinstance(error, socket.gaierror):
        return "the name of the alert server was not found"
    if isinstance(error, TimeoutError):
        return "the alert server did not answer in time"
    return type(error).__name__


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
            why = _why(error)
            if why is None:
                log.debug("no alert was sent to the phone: none are set up")
            else:
                log.warning("an alert was not sent to the phone: %s", why)
        else:
            log.info("an alert was sent to the phone: %s", message)

    def start(work: Callable[[], None]) -> None:
        threading.Thread(target=work, name="ntfy-push", daemon=True).start()

    runner = run or start

    def hook(notice: Notice) -> None:
        message, priority = sentence_for(notice)
        runner(lambda: push(message, priority))

    return hook


def hook_for(
    config: Config, *, run: Callable[[Callable[[], None]], None] | None = None
) -> Callable[[Notice], None] | None:
    """What ``NTFY_HOOK`` is on this installation; ``None`` in a container that was given no
    address."""
    if not config.in_docker:
        return make_hook(HelperClient, run=run)
    url = config.ntfy_url
    return make_hook(lambda: DirectPusher(url), run=run) if url else None


def install(config: Config) -> None:
    """The hook of the server, for as long as it runs. A container that has an address says so in
    its log, for the administrator who has just entered one."""
    notices.NTFY_HOOK = hook_for(config)
    if config.in_docker and config.ntfy_url:
        problem = container_problem(config)
        if problem is None:
            log.info("alerts to the phone on: this server sends its own to PYX_NTFY_URL")
        else:
            log.warning("alerts to the phone OFF: %s (like https://ntfy.sh/a-topic)", problem)


@contextmanager
def during_a_command(config: Config) -> Iterator[None]:
    """The hook for one command of ``pyexchange-admin``. The process ends with the command and its
    pushes with it, so they get :data:`COMMAND_LIMIT` seconds at the end. By then the change they
    tell of is stored, and an alert that does not leave changes nothing about it."""
    pushes: list[threading.Thread] = []

    def start(work: Callable[[], None]) -> None:
        thread = threading.Thread(target=work, name="ntfy-push", daemon=True)
        thread.start()
        pushes.append(thread)

    before = notices.NTFY_HOOK
    notices.NTFY_HOOK = hook_for(config, run=start)
    try:
        yield
    finally:
        notices.NTFY_HOOK = before
        end = time.monotonic() + COMMAND_LIMIT
        for push in pushes:
            push.join(max(0.0, end - time.monotonic()))
        if any(push.is_alive() for push in pushes):
            log.warning("an alert may not have reached the phone: no answer in time")
