"""The 465 (implicit-TLS submission) listener has no short handshake timeout.

Attacker: an anonymous internet client. Port 465 faces the internet directly (unlike 8443/8444,
which sit behind BunkerWeb and whose TLS is terminated there).

``__main__.py`` binds 465 with ``loop.create_server(implicit_tls_smtp_factory(msa), host=host,
port=config.msa_smtps_port, ssl=ssl_ctx)`` and passes no ``ssl_handshake_timeout``. Because the
socket is wrapped in TLS by ``loop.create_server(ssl=...)`` itself, ``GuardedSMTP.connection_made``
(which calls ``SmtpGuard.admit``, the per-IP concurrent-connection cap) fires only AFTER the TLS
handshake completes -- so a client that opens a TCP connection and never completes (or slowly
dribbles) the handshake is not counted by the cap at all, and asyncio's own
``ssl_handshake_timeout`` is the only thing that ever closes it: 60 seconds
(``asyncio.constants.SSL_HANDSHAKE_TIMEOUT``) by default. One IP opening a new connection every
few seconds can hold hundreds of them past the cap, pushing the process (``LimitNOFILE`` soft
1024, shared with the database, rspamd and every other listener) toward file-descriptor
exhaustion. Plaintext 25 and STARTTLS 587 are unaffected: their ``connection_made`` fires at
connect, before any TLS.

What is verified, without waiting out any real handshake timeout: the handshake timeout asyncio
actually applies to the 465 listener, built the exact way ``__main__.py`` builds it (same
``implicit_tls_smtp_factory`` + ``loop.create_server(ssl=...)`` call, no extra keyword), read
directly off the ``asyncio.sslproto.SSLProtocol`` instance asyncio creates for the connection --
the real value a stalled handshake would need to wait out, not a guess -- and asserted to be
short. (The companion half of the finding -- that ``SmtpGuard``'s per-IP connection cap cannot
count a connection before its handshake finishes, because ``GuardedSMTP.connection_made`` only
fires then -- is a direct reading of ``smtp/limits.py``'s ``admit``/``connection_made`` and is not
itself fixable within asyncio's implicit-TLS server, per the reviewer; the narrowest fix below
only shortens the uncounted window, which this test pins.)
"""

from __future__ import annotations

import asyncio
import asyncio.sslproto
import ssl
from pathlib import Path
from typing import Any

import pytest
import trustme
from sqlalchemy.orm import Session, sessionmaker

from pyexchangeserver.smtp.limits import SmtpGuard
from pyexchangeserver.smtp.msa import ImplicitTLSListener, MsaHandler
from pyexchangeserver.store import create_db_engine, create_session_factory, init_schema

#: A sane upper bound for a TLS handshake: real clients finish in well under a second.
MAX_HANDSHAKE_TIMEOUT = 10.0


def _factory(tmp_path: Path) -> sessionmaker[Session]:
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'dos6.db'}")
    init_schema(engine)
    return create_session_factory(engine)


def _server_ctx() -> ssl.SSLContext:
    ca = trustme.CA()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ca.issue_cert("localhost", "127.0.0.1").configure_cert(ctx)
    return ctx


async def _bind_465_the_way_main_does(
    tmp_path: Path, *, guard: SmtpGuard | None
) -> tuple[asyncio.base_events.Server, int]:
    """Exactly ``__main__.py``'s 465 bind: ``implicit_tls_smtp_factory`` + ``create_server(ssl=)``,
    no ``ssl_handshake_timeout``."""
    handler = MsaHandler(_factory(tmp_path), guard=guard)
    loop = asyncio.get_running_loop()
    server = await loop.create_server(
        ImplicitTLSListener(handler, _server_ctx()), host="127.0.0.1", port=0
    )
    return server, server.sockets[0].getsockname()[1]


async def test_dos6_the_465_listener_has_no_short_handshake_timeout(tmp_path: Path) -> None:
    """The real ``ssl_handshake_timeout`` asyncio applies to a 465-shaped connection, read off the
    live ``SSLProtocol`` instance it creates -- not a guess from the source."""
    captured: list[float] = []
    real_init = asyncio.sslproto.SSLProtocol.__init__

    def recording_init(self: Any, *args: Any, **kwargs: Any) -> None:
        real_init(self, *args, **kwargs)
        captured.append(self._ssl_handshake_timeout)

    server, port = await _bind_465_the_way_main_does(tmp_path, guard=None)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(asyncio.sslproto.SSLProtocol, "__init__", recording_init)
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
            await asyncio.sleep(0.1)  # let the loop construct the connection's SSLProtocol
            writer.close()
    finally:
        server.close()
        await server.wait_closed()

    assert captured, "no SSLProtocol was constructed for the connection"
    assert captured[0] <= MAX_HANDSHAKE_TIMEOUT, (
        f"the 465 listener's TLS handshake timeout is {captured[0]:.0f} s (bound "
        f"{MAX_HANDSHAKE_TIMEOUT:.0f} s); a client that opens the connection and stalls or "
        f"dribbles the handshake holds it (and its file descriptor, uncounted by the per-IP cap) "
        f"for that long"
    )
