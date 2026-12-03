"""Log filters for library loggers whose defaults do not fit a server on the open internet.

aiohttp's server logs every request it cannot parse at ERROR with a full traceback ("Error handling
request from <peer>"): an HTTP/2 preface sent to an HTTP/1 port, a request line with a malformed
URL. On a public 443 that is scanner traffic several times a day. The server already answers it
correctly (400) and nothing is wrong with the server, so the error and its traceback only bury the
errors that matter. :class:`MalformedRequestFilter` turns each into one INFO line that names the
peer and the reason.
"""

from __future__ import annotations

import logging

from aiohttp.http_exceptions import HttpProcessingError

#: How much of the parser's message is kept (it can quote the bytes the client sent).
_REASON_CHARS = 120


class MalformedRequestFilter(logging.Filter):
    """For the ``aiohttp.server`` logger: a request the HTTP parser refused (an
    :class:`~aiohttp.http_exceptions.HttpProcessingError`, already answered 400) is logged as one
    INFO line without a traceback; every other record passes unchanged."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        if not isinstance(exc, HttpProcessingError):
            return True
        peer = record.args[0] if isinstance(record.args, tuple) and record.args else "?"
        reason = " ".join(str(exc.message or type(exc).__name__).split())[:_REASON_CHARS]
        record.levelno, record.levelname = logging.INFO, "INFO"
        record.msg = "malformed HTTP request from %s refused (%d): %s"
        record.args = (peer, exc.code, reason)
        record.exc_info = record.exc_text = None
        return True


def install() -> None:
    """Attach the filters to their loggers (once; installing again changes nothing)."""
    server = logging.getLogger("aiohttp.server")
    if not any(isinstance(f, MalformedRequestFilter) for f in server.filters):
        server.addFilter(MalformedRequestFilter())
