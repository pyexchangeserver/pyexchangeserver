"""rspamd content spam filtering.

Inbound internet mail is scored by a local `rspamd <https://rspamd.com>`_ before it is delivered,
and the user's own Junk / Not-Junk moves teach it. This module is the whole integration surface:

* :class:`RspamdClient` -- the HTTP client. ``check`` posts a message to the normal worker's
  ``/checkv2`` and returns a :class:`SpamVerdict`; ``learn`` posts one to the controller's
  ``/learnspam`` / ``/learnham``. Protocol reference:
  https://rspamd.com/doc/architecture/protocol.html (request headers ``IP``, ``Helo``,
  ``Hostname``, ``From``, ``Rcpt``, ``Queue-Id``, ``MTA-Name``; JSON reply with ``action`` and
  ``score``) and https://rspamd.com/doc/workers/controller.html (``Password`` header).
* :func:`stamp_spam_headers` -- the ``X-Spam-Status`` / ``X-Spam-Score`` pair a verdict becomes.
* :func:`forward_confirmed_rdns` -- the connecting client's forward-confirmed reverse-DNS name,
  which rspamd wants in ``Hostname``.
* :class:`LearnQueue` -- the Junk moves a request made, collected inside its store transaction and
  taught to rspamd only after it committed, in the background (:meth:`RspamdClient.dispatch`).

Nothing here may ever make mail delivery or a client request fail. ``PYEXCHANGE_RSPAMD_URL`` empty
(the default) means no client is built at all, so every caller's ``is None`` test is the whole cost
of the feature being off. A configured-but-unreachable rspamd FAILS OPEN: :meth:`RspamdClient.check`
returns ``None`` (deliver as if there were no filter) after one rate-limited WARNING, and a failed
``learn`` is likewise only logged. Neither the message body nor the controller password is ever
logged.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import aiohttp
import dns.asyncresolver
import dns.exception
import dns.reversename
from multidict import CIMultiDict

from .config import Config
from .store import Item, SpecialFolder

log = logging.getLogger(__name__)

#: rspamd's controller listens on this port by default; the normal worker (``/checkv2``) on 11333.
CONTROLLER_PORT = 11334

#: ``action`` values the normal worker answers with (rspamd ``actions`` config). The SMTP path
#: refuses a message for ``reject`` (550) and defers it for :data:`DEFER_ACTIONS` (451); the others
#: only choose a folder.
ACTION_NO_ACTION = "no action"
ACTION_REJECT = "reject"
#: Deliver to Junk. ``add header`` / ``rewrite subject`` are the classic "it is spam, but not
#: certain enough to refuse" actions. ``quarantine`` / ``discard`` are not in rspamd's default
#: action set -- an operator has to configure them -- but they are strictly spam verdicts, and
#: dropping the mail silently is never right here, so they land in Junk too.
JUNK_ACTIONS = frozenset({"add header", "rewrite subject", "quarantine", "discard"})
#: rspamd asks the MTA to defer: its greylist module answers ``soft reject`` for a sender it has not
#: seen (or has seen less than ``timeout`` ago), and a plain score in the ``greylist`` band is
#: ``greylist``. The inbound handler answers these with ``451 4.7.1`` at the end of DATA
#: (:mod:`pyexchangeserver.smtp.greylist`); a retry rspamd has by then learned about is no longer
#: deferred, so it is delivered like any other message.
DEFER_ACTIONS = frozenset({"soft reject", "greylist"})
#: Used when the deferring reply carries no ``messages.smtp_message`` (rspamd's own default text).
DEFAULT_DEFER_MESSAGE = "Try again later"
#: The SMTP text of a deferral is a one-line, printable-ASCII excerpt of rspamd's message.
MAX_DEFER_MESSAGE = 120
KNOWN_ACTIONS = JUNK_ACTIONS | DEFER_ACTIONS | {ACTION_NO_ACTION, ACTION_REJECT}

#: Failure WARNINGs (rspamd down, slow, answering garbage) are written at most this often; the
#: ones in between are counted and reported on the next line. A dead rspamd would otherwise log
#: once per inbound message.
WARNING_INTERVAL = 60.0
#: A /checkv2 answer carries the symbol table, a few KB; anything near this is not rspamd.
MAX_RESPONSE_BYTES = 1024 * 1024

#: Budget for the whole forward-confirmed reverse lookup (PTR plus the confirming A/AAAA).
RDNS_TIMEOUT = 3.0
#: A PTR RRset can list many names; only the first few are confirmed.
MAX_PTR_NAMES = 3

#: Learning bounds. A request may move up to 1000 items (EAS MoveItems); the MIME of each is held
#: in memory until the post-commit background task has sent it, so both the count and the size
#: are capped. Spam is small, and Bayes learns nothing useful from the tail of a 30 MiB mail.
LEARN_MAX_EVENTS = 100
LEARN_MAX_BYTES = 4 * 1024 * 1024

LEARN_SPAM = "spam"
LEARN_HAM = "ham"
_LEARN_PATH = {LEARN_SPAM: "/learnspam", LEARN_HAM: "/learnham"}

_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_HOSTNAME_CHARS = re.compile(r"^[A-Za-z0-9._-]{1,253}$")


# --------------------------------------------------------------------------- #
# The verdict, and what it becomes in the stored message
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class SpamVerdict:
    """What rspamd said about one message: the ``action`` (one of :data:`KNOWN_ACTIONS`) and the
    score against the ``required_score`` of that action's threshold (``None`` if not reported)."""

    action: str
    score: float
    required_score: float | None = None
    #: rspamd's ``messages.smtp_message`` for the action (the text it wants the MTA to answer with:
    #: "Try again later" for the greylist module), reduced to one printable-ASCII line; ``None``
    #: when the reply carried none.
    message: str | None = None

    @property
    def reject(self) -> bool:
        return self.action == ACTION_REJECT

    @property
    def junk(self) -> bool:
        return self.action in JUNK_ACTIONS

    @property
    def deferred(self) -> bool:
        return self.action in DEFER_ACTIONS


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _smtp_message(payload: object) -> str | None:
    """rspamd's ``messages.smtp_message``, safe to put in an SMTP reply line, else ``None``.

    The text comes from rspamd's own configuration (never from the message), but it ends up in a
    reply to a stranger, so it is reduced to printable ASCII on one line and capped.
    """
    messages = payload.get("messages") if isinstance(payload, dict) else None
    text = messages.get("smtp_message") if isinstance(messages, dict) else None
    if not isinstance(text, str):
        return None
    text = " ".join(_CONTROL_CHARS.sub(" ", text).split())
    text = text.encode("ascii", "ignore").decode("ascii").strip()
    return text[:MAX_DEFER_MESSAGE] or None


def parse_verdict(payload: object) -> SpamVerdict:
    """The :class:`SpamVerdict` of a decoded ``/checkv2`` reply; ``ValueError`` if it is unusable.

    Unusable includes an ``action`` this server does not know: a verdict it cannot act on is the
    same as no verdict (fail open), never a guess.
    """
    if not isinstance(payload, dict):
        raise ValueError("reply is not a JSON object")
    action = payload.get("action")
    if not isinstance(action, str) or action.strip().lower() not in KNOWN_ACTIONS:
        raise ValueError("reply has no recognised action")
    score = _finite_number(payload.get("score"))
    if score is None:
        raise ValueError("reply has no numeric score")
    return SpamVerdict(
        action=action.strip().lower(),
        score=score,
        required_score=_finite_number(payload.get("required_score")),
        message=_smtp_message(payload),
    )


def spam_headers(verdict: SpamVerdict) -> bytes:
    """The ``X-Spam-Status`` / ``X-Spam-Score`` lines (CRLF terminated) for ``verdict``.

    Everything written is either a number this function formats itself or an ``action`` from the
    closed :data:`KNOWN_ACTIONS` vocabulary, so nothing the wire supplied can reach the header
    block as text -- no value can carry a line break or open a second header.
    """
    score = f"{verdict.score:.2f}"
    required = (
        f" required={verdict.required_score:.2f}" if verdict.required_score is not None else ""
    )
    status = f'{"Yes" if verdict.junk else "No"}, score={score}{required} action="{verdict.action}"'
    return f"X-Spam-Status: {status}\r\nX-Spam-Score: {score}\r\n".encode("ascii")


def stamp_spam_headers(content: bytes, verdict: SpamVerdict) -> bytes:
    """``content`` with the verdict's headers prepended as a raw byte prefix (nothing re-folded,
    so the sender's own DKIM signature over the rest still verifies)."""
    return spam_headers(verdict) + content


# --------------------------------------------------------------------------- #
# Forward-confirmed reverse DNS of the connecting client (rspamd ``Hostname``)
# --------------------------------------------------------------------------- #


async def forward_confirmed_rdns(ip: str, *, lifetime: float = RDNS_TIMEOUT) -> str | None:
    """The forward-confirmed reverse-DNS name of ``ip`` (RFC 8601 ``iprev``), or ``None``.

    The PTR names of ``ip`` are looked up, and the first whose own A/AAAA records include ``ip``
    again is the answer, lower-cased without the root dot. A PTR nobody confirms is as good as no
    name: a spammer controls the reverse zone of an address of theirs. Loopback / private /
    otherwise non-global addresses have no public reverse name and are not queried. Bounded by
    ``lifetime`` for the whole exchange, and any DNS failure is simply ``None`` -- rspamd then
    scores the missing name itself (``RDNS_NONE``).
    """
    try:
        address = ipaddress.ip_address(ip)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if not address.is_global:
            return None
        record_type = "AAAA" if address.version == 6 else "A"
        async with asyncio.timeout(lifetime):
            resolver = dns.asyncresolver.Resolver()
            resolver.lifetime = lifetime
            pointers = await resolver.resolve(dns.reversename.from_address(str(address)), "PTR")
            for pointer in list(pointers)[:MAX_PTR_NAMES]:
                name = pointer.target.to_text().rstrip(".").lower()
                if not _HOSTNAME_CHARS.match(name):
                    continue
                try:
                    forward = await resolver.resolve(name, record_type)
                except dns.exception.DNSException:
                    continue
                if any(ipaddress.ip_address(record.address) == address for record in forward):
                    return name
    except Exception:  # noqa: BLE001 - a lookup failure is "no name", never an error
        return None
    return None


# --------------------------------------------------------------------------- #
# The client
# --------------------------------------------------------------------------- #


def controller_url_for(url: str) -> str:
    """The controller's base URL for the normal worker at ``url``: the same scheme and host, on
    port :data:`CONTROLLER_PORT`. (``PYEXCHANGE_RSPAMD_CONTROLLER_URL`` overrides this.)"""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:  # an IPv6 literal needs its brackets back
        host = f"[{host}]"
    return f"{parts.scheme}://{host}:{CONTROLLER_PORT}"


def _header_value(value: str, limit: int = 255) -> str:
    """``value`` made safe as an HTTP header value: control characters (CR/LF above all, which
    would split the header) removed, length capped. HELO and the envelope addresses are whatever
    the SMTP peer typed."""
    return _CONTROL_CHARS.sub("", value)[:limit]


async def _read_capped(response: aiohttp.ClientResponse) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.content.iter_chunked(64 * 1024):
        size += len(chunk)
        if size > MAX_RESPONSE_BYTES:
            raise ValueError("reply is too large")
        chunks.append(chunk)
    return b"".join(chunks)


@dataclass(frozen=True)
class RspamdStats:
    version: str
    scanned: int
    spam: int
    ham: int
    learned: int
    connections: int
    uptime_seconds: int
    #: action name (printable, short) -> messages
    actions: tuple[tuple[str, int], ...]


def _whole(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value) if math.isfinite(value) and 0 <= value < 1 << 53 else 0


def _short(value: object, limit: int = 40) -> str:
    return _CONTROL_CHARS.sub("", str(value))[:limit] if isinstance(value, (str, int)) else ""


def parse_stats(payload: object) -> RspamdStats:
    """``/stat`` -> :class:`RspamdStats`; anything unexpected is zero or empty (never raises)."""
    data = payload if isinstance(payload, dict) else {}
    actions = data.get("actions")
    pairs = (
        tuple(
            sorted(
                ((_short(name), _whole(count)) for name, count in actions.items()),
                key=lambda x: x[0],
            )[:20]
        )
        if isinstance(actions, dict)
        else ()
    )
    return RspamdStats(
        version=_short(data.get("version")),
        scanned=_whole(data.get("scanned")),
        spam=_whole(data.get("spam_count")),
        ham=_whole(data.get("ham_count")),
        learned=_whole(data.get("learned")),
        connections=_whole(data.get("connections")),
        uptime_seconds=_whole(data.get("uptime")),
        actions=pairs,
    )


class RspamdClient:
    """One rspamd instance: scoring on the normal worker, learning on the controller.

    Every method that talks to rspamd is total -- it logs and returns instead of raising -- except
    that :class:`asyncio.CancelledError` propagates as usual. A fresh ``aiohttp`` session is used
    per request: mail volume is low, the peer is on loopback, and no session is then bound to an
    event loop or left open at shutdown.
    """

    def __init__(
        self,
        url: str,
        *,
        timeout: float = 5.0,
        password: str | None = None,
        controller_url: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._check_url = url.rstrip("/") + "/checkv2"
        self._controller = (controller_url or controller_url_for(url)).rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._timeout_seconds = timeout
        self._password = password
        self._clock = clock
        self._last_warning: float | None = None
        self._suppressed = 0
        self._tasks: set[asyncio.Task[None]] = set()

    @classmethod
    def from_config(cls, config: Config | None) -> RspamdClient | None:
        """The client for ``config``, or ``None`` when ``PYEXCHANGE_RSPAMD_URL`` is empty."""
        if config is None or not config.rspamd_url:
            return None
        return cls(
            config.rspamd_url,
            timeout=config.rspamd_timeout,
            password=config.rspamd_password,
            controller_url=config.rspamd_controller_url,
        )

    @property
    def controller_url(self) -> str:
        return self._controller

    # -- failure reporting -----------------------------------------------------------------

    def _warn(self, message: str, *args: object) -> None:
        """A WARNING, at most one per :data:`WARNING_INTERVAL`; the rest are counted."""
        now = self._clock()
        if self._last_warning is not None and now - self._last_warning < WARNING_INTERVAL:
            self._suppressed += 1
            return
        if self._suppressed:
            message += " (%d similar warnings suppressed)"
            args = (*args, self._suppressed)
        self._last_warning = now
        self._suppressed = 0
        log.warning(message, *args)

    def _failure_reason(self, exc: BaseException) -> str:
        if isinstance(exc, TimeoutError):
            return f"timed out after {self._timeout_seconds:g}s"
        if isinstance(exc, aiohttp.ClientError):
            return f"connection error ({type(exc).__name__})"
        if isinstance(exc, ValueError):  # bad JSON, unusable reply, oversized reply
            return f"unusable reply ({exc})"
        return f"{type(exc).__name__}"

    # -- scoring ---------------------------------------------------------------------------

    async def check(
        self,
        content: bytes,
        *,
        ip: str | None,
        helo: str | None,
        mail_from: str | None,
        rcpts: Iterable[str],
        queue_id: str,
        mta_name: str | None,
        hostname: str | None,
    ) -> SpamVerdict | None:
        """Score ``content``; ``None`` (after a rate-limited WARNING) when rspamd gave no usable
        answer -- timeout, connection error, non-200, bad JSON -- and the mail must be delivered
        as if there were no filter.

        ``ip`` / ``helo`` / ``mail_from`` / ``rcpts`` are the SMTP transaction as the peer
        presented it; ``hostname`` is the peer's forward-confirmed rDNS name (omitted when it has
        none, which rspamd then scores itself); ``mta_name`` is this server's own HELO name.
        rspamd runs its own SPF / DKIM / DMARC from these -- independent of ours.
        """
        headers: CIMultiDict[str] = CIMultiDict()
        headers["Queue-Id"] = _header_value(queue_id)
        if ip:
            headers["IP"] = _header_value(ip)
        if helo:
            headers["Helo"] = _header_value(helo)
        if hostname:
            headers["Hostname"] = _header_value(hostname)
        if mta_name:
            headers["MTA-Name"] = _header_value(mta_name)
        headers["From"] = _header_value(mail_from) if mail_from else "<>"
        for rcpt in rcpts:
            headers.add("Rcpt", _header_value(rcpt))
        try:
            async with (
                aiohttp.ClientSession(timeout=self._timeout) as http,
                http.post(self._check_url, data=content, headers=headers) as response,
            ):
                body = await _read_capped(response)
                if response.status != 200:
                    raise ValueError(f"HTTP {response.status}")
            verdict = parse_verdict(json.loads(body))
        except Exception as exc:  # noqa: BLE001 - fail open on anything; CancelledError passes
            self._warn(
                "rspamd check failed: %s; delivering without a content verdict",
                self._failure_reason(exc),
            )
            return None
        queue_id_text = _header_value(queue_id)
        log.info(
            "rspamd verdict: queue_id=%s ip=%s action=%s score=%.2f",
            queue_id_text,
            ip,
            verdict.action,
            verdict.score,
        )
        if verdict.deferred:
            log.info("rspamd asks to defer: action=%s queue_id=%s", verdict.action, queue_id_text)
        return verdict

    # -- learning --------------------------------------------------------------------------

    async def learn(self, kind: str, mime: bytes) -> bool:
        """Teach the controller ``mime`` as ``LEARN_SPAM`` or ``LEARN_HAM``; ``True`` on success.

        Best effort: a failure is a rate-limited WARNING and ``False``. rspamd answers 2xx for a
        learn and for "already learned", which needs no action either way.
        """
        headers = {"Password": self._password} if self._password else {}
        try:
            async with (
                aiohttp.ClientSession(timeout=self._timeout) as http,
                http.post(
                    self._controller + _LEARN_PATH[kind], data=mime, headers=headers
                ) as response,
            ):
                await _read_capped(response)
                if not 200 <= response.status < 300:
                    raise ValueError(f"HTTP {response.status}")
        except Exception as exc:  # noqa: BLE001 - learning is best effort
            self._warn("rspamd learn failed: %s", self._failure_reason(exc))
            return False
        log.debug("rspamd learned a message as %s", kind)
        return True

    async def stats(self) -> RspamdStats | None:
        """The controller's ``/stat`` as numbers and one short version text, or ``None`` when it
        cannot be had. Only what the admin page shows is kept, and only as a number or a short
        printable string: the reply is another process's text and is never passed on as it came."""
        headers = {"Password": self._password} if self._password else {}
        try:
            async with (
                aiohttp.ClientSession(timeout=self._timeout) as http,
                http.get(self._controller + "/stat", headers=headers) as response,
            ):
                raw = await _read_capped(response)
                if response.status != 200:
                    raise ValueError(f"HTTP {response.status}")
            return parse_stats(json.loads(raw))
        except Exception as exc:  # noqa: BLE001 - statistics are a nicety
            self._warn("rspamd statistics failed: %s", self._failure_reason(exc))
            return None

    def dispatch(self, queue: LearnQueue) -> None:
        """Teach rspamd the moves collected in ``queue``, in the background, and return at once.

        Called from the event loop after the request's transaction committed and its answer is
        computed; the answer never waits on, or sees a failure of, the learning.
        """
        if not queue.events:
            return
        task = asyncio.get_running_loop().create_task(self._learn_all(list(queue.events)))
        self._tasks.add(task)  # the loop holds tasks weakly
        task.add_done_callback(self._tasks.discard)

    async def _learn_all(self, events: list[tuple[str, bytes]]) -> None:
        for kind, mime in events:
            await self.learn(kind, mime)

    async def drain(self) -> None:
        """Wait for the background learning dispatched so far (tests; orderly shutdown)."""
        while self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)


@dataclass(slots=True)
class LearnQueue:
    """The Junk / Not-Junk moves one client request made, filled by its (synchronous) handler.

    Handlers only ever see ``ctx.learn``, which is ``None`` when rspamd is not configured, so an
    unconfigured server does not even read the message bodies.
    """

    events: list[tuple[str, bytes]] = field(default_factory=list)

    def _add(self, kind: str, item: Item) -> None:
        # (a message in the blob store's form says how long it is without being read: one too long
        # to learn from is never loaded)
        if len(self.events) >= LEARN_MAX_EVENTS or (item.mime_len or 0) > LEARN_MAX_BYTES:
            return
        mime = item.mime_blob  # read here, inside the request's session
        if not mime or len(mime) > LEARN_MAX_BYTES:
            return
        self.events.append((kind, bytes(mime)))

    def moved(self, item: Item, source_role: str | None, destination_role: str | None) -> None:
        """A user move of ``item`` between folders with these ``Folder.special_role`` values:
        into Junk from anywhere else is spam; out of Junk into the Inbox is ham. Any other move
        says nothing about the message."""
        junk, inbox = SpecialFolder.JUNK.value, SpecialFolder.INBOX.value
        if destination_role == junk and source_role != junk:
            self._add(LEARN_SPAM, item)
        elif source_role == junk and destination_role == inbox:
            self._add(LEARN_HAM, item)

    def marked(self, item: Item, *, is_junk: bool) -> None:
        """An explicit EWS MarkAsJunk classification of ``item``, moved or not."""
        self._add(LEARN_SPAM if is_junk else LEARN_HAM, item)
