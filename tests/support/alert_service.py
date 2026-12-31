"""A stand-in for the alert service (ntfy) on loopback. It keeps what is posted to it, so a test
sees the whole request that would reach the phone's server.

    with alert_service() as service:
        ...                                # let something send to service.url
        assert service.texts == ["..."]
"""

from __future__ import annotations

import http.server
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

#: The secret part of the address: whoever has it reads the alerts, so it may turn up nowhere else.
TOPIC = "a-topic-nobody-can-guess"


@dataclass(frozen=True)
class Post:
    method: str
    #: the path with its query, as it was asked for
    path: str
    headers: dict[str, str]
    text: str


@dataclass
class AlertService:
    url: str = ""
    #: what it answers, and with a redirect: where to
    status: int = 200
    location: str = ""
    #: set it to let the held answers go (``hold=True``)
    release: threading.Event = field(default_factory=threading.Event)
    #: every request that came, whatever its method
    posts: list[Post] = field(default_factory=list)

    @property
    def texts(self) -> list[str]:
        return [post.text for post in self.posts]

    def wait_for(self, count: int, seconds: float = 10.0) -> list[str]:
        """The texts once ``count`` have come, or what there is after ``seconds``. For a sender that
        works in a thread of its own."""
        end = time.monotonic() + seconds
        while len(self.posts) < count and time.monotonic() < end:
            time.sleep(0.01)
        return self.texts


@contextmanager
def alert_service(
    *, status: int = 200, location: str = "", hold: bool = False
) -> Iterator[AlertService]:
    """``hold``: it takes the request and answers when the test sets ``release``."""
    service = AlertService(status=status, location=location)
    if not hold:
        service.release.set()

    class Handler(http.server.BaseHTTPRequestHandler):
        def _take(self) -> None:
            size = int(self.headers.get("Content-Length") or 0)
            text = self.rfile.read(size).decode("utf-8")
            service.posts.append(Post(self.command, self.path, dict(self.headers), text))
            service.release.wait(60)
            self.send_response(service.status)
            if service.location:
                self.send_header("Location", service.location)
            self.end_headers()

        do_GET = do_POST = do_PUT = _take  # noqa: N815 - the names http.server calls

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - its name there
            pass

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request: Any, client_address: Any) -> None:
            pass  # (a sender that gave up is no news)

    server = Server(("127.0.0.1", 0), Handler)
    service.url = f"http://127.0.0.1:{server.server_address[1]}/{TOPIC}"
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    try:
        yield service
    finally:
        service.release.set()
        server.shutdown()
        server.server_close()
