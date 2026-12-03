"""Observability: quiet aborted-handshake logging, auth/accept log lines, and the
PYEXCHANGE_LOG_LEVEL config field. The password must never reach any log record."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiosmtpd.smtp import SMTP, AuthResult, Envelope, LoginPassword, TLSSetupException
from aiosmtpd.smtp import Session as SmtpSession

from pyexchangeserver.__main__ import _configure_logging, _inbound_smtp_factory
from pyexchangeserver.config import Config
from pyexchangeserver.smtp import inbound as inbound_module
from pyexchangeserver.smtp.auth import SmtpAuthenticator
from pyexchangeserver.smtp.inbound import InboundHandler
from pyexchangeserver.smtp.msa import MsaHandler
from pyexchangeserver.store import (
    create_db_engine,
    create_session_factory,
    create_user,
    init_schema,
    session_scope,
)

SECRET = "s3cr3t-Passw0rd-XYZZY"
PEER = ("203.0.113.9", 4242)


@pytest.fixture
def factory(tmp_path: Path):  # noqa: ANN201
    engine = create_db_engine(f"sqlite+pysqlite:///{tmp_path / 'log.db'}")
    init_schema(engine)
    f = create_session_factory(engine)
    with session_scope(f) as db:
        create_user(db, "alice@example.com", SECRET)
    return f


def _handlers(factory):  # noqa: ANN001, ANN202
    return [InboundHandler(factory), MsaHandler(factory)]


def _auth(factory, login: str, password: str) -> AuthResult:  # noqa: ANN001
    loop = asyncio.new_event_loop()
    session = SmtpSession(loop)
    loop.close()
    setattr(session, "peer", PEER)  # noqa: B010 - real peers are tuples
    return SmtpAuthenticator(factory)(
        SMTP(InboundHandler(factory)),
        session,
        Envelope(),
        "LOGIN",
        LoginPassword(login.encode(), password.encode()),
    )


@pytest.mark.parametrize("idx", [0, 1])
async def test_tls_setup_exception_logs_one_info_line_no_traceback(
    factory,
    caplog: pytest.LogCaptureFixture,
    idx: int,  # noqa: ANN001
) -> None:
    handler = _handlers(factory)[idx]
    try:
        try:
            raise ConnectionResetError(104, "Connection reset by peer")
        except ConnectionResetError as exc:
            raise TLSSetupException() from exc
    except TLSSetupException as err:
        error = err
    with caplog.at_level(logging.DEBUG):
        await handler.handle_exception(error)
    records = [r for r in caplog.records if r.name.startswith("pyexchangeserver")]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert records[0].exc_info is None
    assert "ConnectionResetError" in records[0].getMessage()
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize("idx", [0, 1])
async def test_status_strings_pinned_per_abort_path(
    factory,  # noqa: ANN001
    caplog: pytest.LogCaptureFixture,
    idx: int,
) -> None:
    handler = _handlers(factory)[idx]
    assert await handler.handle_exception(TLSSetupException()) == "421 4.7.0 TLS handshake failed"
    try:
        try:
            raise asyncio.IncompleteReadError(b"", 10)
        except asyncio.IncompleteReadError as exc:
            raise OSError("x") from exc
    except OSError as err:
        error = err
    with caplog.at_level(logging.DEBUG):
        status = await handler.handle_exception(error)
    assert status == "421 4.4.2 Connection aborted"
    assert "TLS" not in status and "4.7." not in status
    infos = [r for r in caplog.records if r.name.startswith("pyexchangeserver")]
    assert len(infos) == 1 and infos[0].levelno == logging.INFO and infos[0].exc_info is None
    assert "IncompleteReadError" in infos[0].getMessage()


@pytest.mark.parametrize("idx", [0, 1])
async def test_other_exception_keeps_traceback_and_status(
    factory,
    caplog: pytest.LogCaptureFixture,
    idx: int,  # noqa: ANN001
) -> None:
    handler = _handlers(factory)[idx]
    with caplog.at_level(logging.DEBUG):
        status = await handler.handle_exception(ValueError("boom"))
    # Transient: what failed is this server, and a 5xx would make the sender bounce the message.
    assert status == "451 4.3.0 Internal server error, try again later"
    errs = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errs) == 1
    assert errs[0].exc_info is not None


class DistinctiveError(Exception):
    """An exception whose class name is easy to look for."""


#: What a database error's text looks like: the statement and its parameters, over several lines.
LEAKY_TEXT = (
    "(sqlite3.OperationalError) no such table: secret_accounts\n"
    "[SQL: SELECT hash FROM secret_accounts WHERE id = ?]\n"
    "[parameters: (7,)]"
)
NEUTRAL_REPLY = "451 4.3.0 Internal server error, try again later"


@pytest.mark.parametrize("idx", [0, 1])
async def test_the_reply_to_an_unexpected_exception_names_neither_its_class_nor_its_text(
    factory,
    caplog: pytest.LogCaptureFixture,
    idx: int,  # noqa: ANN001
) -> None:
    handler = _handlers(factory)[idx]
    try:
        raise DistinctiveError(LEAKY_TEXT)
    except DistinctiveError as err:
        error = err
    with caplog.at_level(logging.DEBUG):
        status = await handler.handle_exception(error)
    assert status == NEUTRAL_REPLY
    for leaked in ("DistinctiveError", "sqlite3", "secret_accounts", "SELECT", "parameters"):
        assert leaked not in status
    assert "\n" not in status and "\r" not in status
    # The operator still gets all of it, with the traceback, in the log.
    errs = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errs) == 1 and errs[0].exc_info is not None and errs[0].exc_info[1] is error
    assert "DistinctiveError" in caplog.text and "no such table: secret_accounts" in caplog.text


async def test_an_exception_that_cannot_describe_itself_gets_the_same_reply(
    factory,  # noqa: ANN001
) -> None:
    class WeirdError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no str for you")

    assert await InboundHandler(factory).handle_exception(WeirdError()) == NEUTRAL_REPLY


class _FailingNoopHandler(InboundHandler):
    """An inbound handler whose NOOP hook fails the way an unexpected internal error does."""

    async def handle_NOOP(  # noqa: N802 - aiosmtpd hook name
        self, server: SMTP, session: SmtpSession, envelope: Envelope, arg: str
    ) -> str:
        raise DistinctiveError(LEAKY_TEXT)


async def test_the_wire_reply_to_an_unexpected_exception_is_one_neutral_line(
    factory,  # noqa: ANN001
) -> None:
    """Through the real port-25 listener and aiosmtpd: exactly the neutral line (not the SQL lines
    the exception text would add), and the session goes on."""
    server = await asyncio.get_running_loop().create_server(
        _inbound_smtp_factory(_FailingNoopHandler(factory), None), host="127.0.0.1", port=0
    )
    try:
        reader, writer = await asyncio.open_connection(
            "127.0.0.1", server.sockets[0].getsockname()[1]
        )
        try:

            async def reply(command: bytes) -> str:
                writer.write(command + b"\r\n")
                await writer.drain()
                return (await asyncio.wait_for(reader.readline(), 10)).decode().rstrip("\r\n")

            await asyncio.wait_for(reader.readline(), 10)  # the greeting
            failed = await reply(b"NOOP")
            next_reply = await reply(b"RSET")
        finally:
            writer.close()
    finally:
        server.close()
        await server.wait_closed()
    assert failed == NEUTRAL_REPLY
    assert next_reply == "250 OK"


async def test_handle_exception_never_raises_without_peer(factory) -> None:  # noqa: ANN001
    handler = InboundHandler(factory)

    # No traceback, no session, a hostile __str__: still must not raise.
    class WeirdError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("no str for you")

    assert await handler.handle_exception(TLSSetupException())  # type: ignore[truthy-bool]
    try:
        await handler.handle_exception(WeirdError())
    except Exception as exc:  # pragma: no cover
        pytest.fail(f"raised {exc!r}")


def test_both_handlers_expose_hook(factory) -> None:  # noqa: ANN001
    for h in _handlers(factory):
        assert callable(getattr(h, "handle_exception", None))


def test_failed_auth_warns_with_username_never_password(
    factory,
    caplog: pytest.LogCaptureFixture,  # noqa: ANN001
) -> None:
    with caplog.at_level(logging.DEBUG):
        r1 = _auth(factory, "alice@example.com", SECRET + "-wrong")
        r2 = _auth(factory, "nobody@example.com", SECRET)
    assert not r1.success and not r2.success
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2
    assert "alice@example.com" in warnings[0].getMessage()
    assert "nobody@example.com" in warnings[1].getMessage()
    assert "203.0.113.9" in warnings[0].getMessage()
    for rec in caplog.records:
        text = rec.getMessage() + (rec.exc_text or "") + repr(rec.args)
        assert SECRET not in text
        assert "wrong" not in text.replace("failed", "")  # the bad-password variant
    assert SECRET not in caplog.text


def test_successful_auth_logs_info_identity(
    factory,
    caplog: pytest.LogCaptureFixture,  # noqa: ANN001
) -> None:
    with caplog.at_level(logging.DEBUG):
        r = _auth(factory, "alice@example.com", SECRET)
    assert r.success
    infos = [
        r
        for r in caplog.records
        if r.levelno == logging.INFO and r.name.startswith("pyexchangeserver")
    ]
    assert len(infos) == 1
    assert "alice@example.com" in infos[0].getMessage()
    assert SECRET not in caplog.text


async def test_accepted_message_logged_without_content(
    factory,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
) -> None:
    # (the submission is not what is tested: steps with nothing to take, as `run_steps` runs them;
    # the handler has called `submit_as_steps` and not `submit_as`)
    monkeypatch.setattr(inbound_module, "submit_as_steps", lambda *a, **k: iter(()))
    handler = InboundHandler(factory)
    env = Envelope()
    env.mail_from = "alice@example.com"
    env.rcpt_tos = ["a@x.test", "b@x.test"]
    env.content = b"Subject: TOPSECRET-SUBJECT\r\n\r\nbody"
    # (taken before the handler runs: it hands the message to the submission and clears the
    # envelope's content, so that nothing up the stack keeps it)
    size = len(env.content)
    session = SimpleNamespace(peer=PEER, auth_data="alice@example.com")
    with caplog.at_level(logging.INFO):
        status = await handler.handle_DATA(None, session, env)
    assert status.startswith("250")
    msg = " ".join(r.getMessage() for r in caplog.records)
    assert "alice@example.com" in msg and "rcpts=2" in msg and f"size={size}" in msg
    assert "TOPSECRET" not in msg


def test_log_level_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYEXCHANGE_LOG_LEVEL", raising=False)
    assert Config.from_env().log_level == "INFO"
    for raw, want in [("debug", "DEBUG"), ("Warning", "WARNING"), ("ERROR", "ERROR")]:
        monkeypatch.setenv("PYEXCHANGE_LOG_LEVEL", raw)
        c = Config.from_env()
        assert c.log_level == want and c.log_level_invalid is None
    monkeypatch.setenv("PYEXCHANGE_LOG_LEVEL", "verbose")
    c = Config.from_env()
    assert c.log_level == "INFO" and c.log_level_invalid == "verbose"


def test_configure_logging_levels_and_invalid_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    proj = logging.getLogger("pyexchangeserver")
    saved = proj.level
    monkeypatch.setenv("PYEXCHANGE_LOG_LEVEL", "bogus")
    try:
        with caplog.at_level(logging.WARNING):
            _configure_logging(Config.from_env())
        assert proj.level == logging.INFO
        assert any("bogus" in r.getMessage() for r in caplog.records)
    finally:
        proj.setLevel(saved)
